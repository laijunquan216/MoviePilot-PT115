"""隔离管理员挂载的双库快照。仅索引元数据，不产生云端授权。"""
from collections import defaultdict, deque
from hashlib import sha256
import json
import math
from pathlib import Path
import sqlite3
from time import time

from . import cloud_index as cloud
from . import package_compare as compare
from . import package_recognition as media
from .package_groups import Member, group_tree


def require(ok: bool) -> None:
    if not ok:
        raise PermissionError


def fresh(created: float, finished: float, expiry: float) -> None:
    require(all(type(v) in (float, int) and math.isfinite(v) for v in (created, finished, expiry)))
    now = time()
    require(now - 86400 <= created <= finished <= now < expiry)


def number(value: int) -> int:
    require(cloud.bounded_int(value) is not None)
    return value


def cid(value: str) -> str:
    require(type(value) is str and cloud.identifier(value) == value and value != "0")
    return value


def validate(db: sqlite3.Connection, job, claim: dict, data: dict) -> tuple:
    fresh(data["created"], data["finished"], claim["expires"])
    require(data["digest"] == claim["digest"] and data["complete"] is True
            and number(data["remaining"]) == 0 and type(data["pages"]) is list
            and number(data["calls"]) >= len(data["pages"]))
    for key, field in (("scope_id", "scope_id"), ("generation", "account_generation"),
                       ("auth_version", "auth_version")):
        require(number(data[key]) == job[field])
    account, = db.execute("SELECT account_fingerprint FROM pkg_scope WHERE id=? AND revoked_at IS NULL",
                          (job["grant_id"],)).fetchone()
    require(data["binding"] == sha256(account.encode()).hexdigest())
    configured = list(db.execute("SELECT provider_id,path,role FROM cloud_roots WHERE scope_id=? AND active=1",
                                 (job["scope_id"],)))
    package, = [(i, cloud.absolute_path(p)) for i, p, role in configured if role == "package"]
    expected = {(i, p) for i, p, role in configured if role == "library"}
    require(type(data["roots"]) is list and len(data["roots"]) == len(expected) == 2)
    roots, paths, ancestors = {}, {}, {}
    for root in data["roots"]:
        role, chain, name = root["role"], root["chain"], root["path"]
        path = cloud.absolute_path(name)
        require(role in ("movie", "tv") and role not in roots and str(path) == name
                and (cid(root["cid"]), name) in expected and type(chain) is list
                and len(chain) == len(path.parts)-1 and chain[-1] == root["cid"]
                and package[0] not in chain and not package[1].is_relative_to(path)
                and not path.is_relative_to(package[1]))
        for depth, node in enumerate(chain, 2):
            prefix = path.parts[:depth]
            require(ancestors.setdefault(cid(node), prefix) == prefix
                    and paths.setdefault(prefix, node) == node)
        roots[role] = root
    for role, root in roots.items():
        other = roots["movie" if role == "tv" else "tv"]
        require(root["cid"] not in other["chain"])
        label = Path(root["path"]).name.casefold()
        if label in ("movie", "movies", "电影", "电影库"):
            require(role == "movie")
        if label in ("tv", "shows", "电视剧", "剧集", "电视剧库"):
            require(role == "tv")
    boundary = json.dumps([data["digest"], data["binding"], data["scope_id"], data["generation"],
                           data["auth_version"], roots], sort_keys=True)
    return boundary, roots, set(ancestors) | {package[0], job["target_id"]}


def records(data: dict, roots: dict, reserved: set) -> list:
    pages, children, counters = {}, defaultdict(list), defaultdict(int)
    seen = set(reserved)
    rows = []
    for page in data["pages"]:
        role, parent, items = page["role"], cid(page["cid"]), page["items"]
        total = number(page["total"])
        require(role in roots and type(items) is list and (items or not total))
        offset = number(page["offset"])
        require(pages.get(parent, (role, 0, total, False)) == (role, offset, total, False))
        end = offset + len(items)
        require(end <= total and page["terminal"] is (end == total))
        pages[parent] = role, end, total, page["terminal"]
        for item in items:
            key, name, kind = cid(item["id"]), item["name"], item["kind"]
            require(key not in seen and item["parent"] == parent and type(name) is str
                    and name.strip() and "/" not in name and name not in (".", ".."))
            seen.add(key)
            digest = item["sha1"]
            require(digest is None or (cloud.SHA1.fullmatch(digest) and digest == digest.lower()))
            for field in ("size", "modified"):
                if item[field] is not None:
                    number(item[field])
            alias = None
            if kind == "file":
                counters[role] += 1
                alias = f"{role}-{counters[role]}"
            children[parent].append((len(rows), role, key, name, item, alias))
            rows.append(None)
    queue = deque((r, v["cid"], v["path"]) for r, v in roots.items())
    while queue:
        role, parent, directory = queue.popleft()
        owner, _, _, done = pages.pop(parent, (None, 0, 0, False))
        require(owner == role and done)
        for pos, owner, key, name, item, alias in children[parent]:
            require(owner == role)
            obj = cloud.Item(key, parent, item["kind"], directory + "/" + name, item["size"],
                             item["modified"], item["sha1"]).normalized(parent, directory)
            if obj.kind == "dir":
                queue.append((role, key, obj.path))
            rows[pos] = (key, role, parent, obj.path, obj.kind, obj.size, obj.modified, obj.sha1, alias)
    require(not pages and None not in rows)
    return rows


def publish(db: sqlite3.Connection, data: dict, token: str, boundary: str, rows: list, check) -> dict:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS seal(token PRIMARY KEY,boundary,created,finished,summary);
        CREATE TABLE IF NOT EXISTS library(id PRIMARY KEY,role,parent,path,kind,size,modified,sha1,alias);
        CREATE INDEX IF NOT EXISTS content ON library(sha1,size);
        CREATE TABLE IF NOT EXISTS progress(token PRIMARY KEY,position);
        CREATE TABLE IF NOT EXISTS staging(token,pos,payload,PRIMARY KEY(token,pos));
        CREATE TABLE IF NOT EXISTS resume(slot PRIMARY KEY,token,stamp,run,digest,report);
    """)
    previous = db.execute("SELECT * FROM seal").fetchone()
    if previous:
        require(previous[1] == boundary)
        if previous[0] == token:
            require(sorted(rows) == list(db.execute("SELECT * FROM library ORDER BY id")))
            return json.loads(previous[4])
        require(data["created"] >= previous[3] and data["finished"] > previous[3])
    pos, = db.execute("SELECT coalesce((SELECT position FROM progress WHERE token=?),0)", (token,)).fetchone()
    require(0 <= pos <= len(rows))
    while pos < len(rows):
        check()
        with db:
            batch = rows[pos:pos+1000]
            db.executemany("INSERT INTO staging VALUES(?,?,?)",
                           ((token, n, json.dumps(r)) for n, r in enumerate(batch, pos)))
            pos += len(batch)
            db.execute("INSERT OR REPLACE INTO progress VALUES(?,?)", (token, pos))
    with db:
        db.execute("BEGIN IMMEDIATE")
        require(previous == db.execute("SELECT * FROM seal").fetchone())
        staged = db.execute("SELECT payload FROM staging WHERE token=? ORDER BY pos", (token,))
        require(all(tuple(json.loads(payload)) == row for (payload,), row in zip(staged, rows, strict=True)))
        old = {r[0]: r for r in db.execute("SELECT * FROM library")}
        changes = dict(added=0, changed=0, removed=0)
        updates = []
        for row in rows:
            prior = old.pop(row[0], None)
            if prior != row:
                updates.append(row)
                if not prior or prior[:-1] != row[:-1]:
                    changes["changed" if prior else "added"] += 1
        changes["removed"] = len(old)
        db.executemany("DELETE FROM library WHERE id=?", ((i,) for i in old))
        db.executemany("INSERT OR REPLACE INTO library VALUES(?,?,?,?,?,?,?,?,?)", updates)
        counts = {role: sum(r[1] == role and r[4] == "file" for r in rows) for role in ("movie", "tv")}
        summary = dict(complete=True, files=sum(counts.values()), roles=counts, pages=len(data["pages"]),
                       changes=changes, created=data["created"], finished=data["finished"])
        db.execute("DELETE FROM seal")
        db.execute("INSERT INTO seal VALUES(?,?,?,?,?)",
                   (token, boundary, data["created"], data["finished"], json.dumps(summary)))
        db.execute("DELETE FROM staging WHERE token=?", (token,))
        db.execute("DELETE FROM progress WHERE token=?", (token,))
        check()
    return summary


def identify(db: sqlite3.Connection, roots: dict, lookup, sources: list, report: dict) -> None:
    """只对主视频复用白名单识别。同内容关联单列，不覆盖身份冲突。"""
    confirmed = {r["object_id"] for r in report["items"] if r["identity_confirmed"]}
    evidence = defaultdict(list)
    for row in sources:
        if row["object_id"] in confirmed and not compare._issue(row):
            evidence[row["sha1"].lower(), row["size"]].append(row["object_id"])
    db.execute("CREATE TABLE IF NOT EXISTS library_identity(alias PRIMARY KEY,automatic,content_peers)")
    for role, root in roots.items():
        rows = list(db.execute("SELECT * FROM library WHERE role=? ORDER BY id", (role,)))
        parent = Member(1, 0, "", Path(root["path"]).name, "dir", root["cid"])
        members = tuple(Member(1, i, r[2], Path(r[3]).name, r[4], r[0]) for i, r in enumerate(rows, 1))
        groups = group_tree(parent, members)
        videos = [(rows[g.assignment.member.object_id-1], g) for g in groups if g.role == "primary"]
        subtitles = defaultdict(list)
        for group in groups:
            assignment = group.assignment
            if group.role == "subtitle" and assignment.status == "matched":
                labels = media.quality.hints(" ".join(assignment.tags)).get("subtitles", [])
                subtitles[assignment.candidates[0]].append(dict(labels=labels))
        lookup.groups.clear()
        lookup.prepare(Path(r[3]) for r, _ in videos)
        for row, group in videos:
            path = Path(row[3]).relative_to(root["path"])
            allowed = lookup.file_title(media.clues(Path(path.name)))
            parsed = media.recognize(path, group, lookup=lookup if allowed else None, relative=path)
            auto = media.classify(media.enrich(parsed, {}, None, [], None))
            auto["quality"] = media.quality.analyze(
                group, row[5], subtitles[group.assignment.member.object_id], None,
                parsed.get("mp_quality", {}), directory=path.parent.name)
            if auto["media_type"] != role:
                auto.update(identity_confirmed=False, identity_status="pending", status="review")
                auto["identity_reasons"].append("library_role_conflict")
            peers = evidence[row[7], row[5]]
            db.execute("INSERT OR REPLACE INTO library_identity VALUES(?,?,?)",
                       (row[8], json.dumps(auto), json.dumps(peers)))
