"""仅供隔离挂载的单包副本。没有实时根证明或云端操作能力。"""
from collections import defaultdict
from contextlib import closing
from hashlib import sha256
import json
import math
import os
from xml.etree import ElementTree as ET
from pathlib import Path
import re
import sqlite3
from time import time
from uuid import uuid4

from . import package_duplicates as dup
from . import package_versions
from . import package_cross
from . import package_library_index as library
from . import package_preflight

media = dup.media
snap = media.snapshot
CASE = Path("/case")
CONFIG = Path("/config")


def require(ok: bool) -> None:
    if not ok:
        raise PermissionError


def configured_routes(config: dict | None) -> dict:
    raw = (config or {}).get("package_routes", {})
    try:
        if isinstance(raw, str):
            if len(raw) > 16000:
                raise ValueError
            raw = json.loads(raw, object_pairs_hook=unique_object) if raw.strip() else {}
        return dup.sim.routes(raw)
    except (ValueError, PermissionError, RecursionError):
        raise ValueError("模拟分类配置无效") from None


def permit(host) -> dict:
    require(host.get_state() and host._settings.enabled and not host._cloud.enabled
            and not host._cloud.strm_probe)
    claim = mounted_claim(host._public_settings)
    return dict(claim, routes=dup.sim.routes(getattr(host, "_sealed_routes", {})))


def unique_object(pairs: list) -> dict:
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def nfo_bytes(claim: dict) -> bytes | None:
    path = CASE / "nfo.json"
    require(not path.is_symlink())
    if not path.exists():
        require("nfo_sha256" not in claim)
        return None
    require(path.is_file() and os.statvfs(path).f_flag & os.ST_RDONLY)
    require(path.stat().st_size <= 16 * 1024 * 1024)
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == claim.get("nfo_sha256"))
    return raw


def local_document(record: dict) -> str:
    require(record.keys() == {"object_id", "scope", "fields", "quality"})
    require(record["scope"] in media.nfo.TAGS)
    root = ET.Element(record["scope"])
    fields = record["fields"]
    require(type(fields) is dict and not fields.keys() - {
        "title", "originaltitle", "tmdbid", "imdbid", "year", "country", "language",
        "genre", "season", "episode", "edition"})
    for key, values in fields.items():
        require(type(values) is list and len(values) <= 64)
        for value in values:
            require(type(value) is str and 0 < len(value.strip()) <= 512)
            ET.SubElement(root, key).text = value
    clean = ET.fromstring(media.nfo.fields(ET.tostring(root, encoding="unicode")))
    quality = record["quality"]
    require(type(quality) is dict and quality.keys() <= set(media.quality.FIELDS) - {"size_bytes", "source"})
    for key, values in quality.items():
        require(type(values) is list and len(values) <= 128)
        for v in values:
            if key in {"height", "video_bps", "bit_depth", "audio_tracks"}:
                require(type(v) is int and media.quality.integer(v) is not None)
            else:
                require(type(v) is str and bool(re.fullmatch(r"[\w .+一-鿿-]{1,64}", v)))
    clean.find("quality").text = json.dumps(quality)
    return ET.tostring(clean, encoding="unicode")


def local_evidence(claim: dict, files: dict) -> tuple[dict, dict]:
    expected = {i for i, name in files.items() if Path(name).suffix.casefold() == ".nfo"}
    raw = nfo_bytes(claim)
    docs = {}
    if raw is not None:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        require(payload.keys() == {"digest", "records", "invalid_ids", "invalid_reasons"})
        require(payload["digest"] == claim["digest"])
        invalid, reasons = payload["invalid_ids"], payload["invalid_reasons"]
        require(type(invalid) is list and type(reasons) is dict and type(payload["records"]) is list)
        require(reasons.keys() == {str(i) for i in invalid})
        for i in invalid:
            require(type(i) is int and i in expected and i not in docs)
            reason = reasons[str(i)]
            require(type(reason) is str and bool(re.fullmatch("[a-z_0-9]{1,64}", reason)))
            docs[i] = media.nfo.ReleaseText if reason == "non_xml_text" else None
        for record in payload["records"]:
            i = record["object_id"]
            require(type(i) is int and i in expected and i not in docs)
            docs[i] = local_document(record)
        require(docs.keys() == expected)
    return docs, dict(total=len(expected), read=len(docs), unread=len(expected)-len(docs),
                      parsed=sum(isinstance(d, str) for d in docs.values()),
                      non_xml_text=sum(d is media.nfo.ReleaseText for d in docs.values()),
                      invalid=sum(d is None for d in docs.values()))


def mounted_claim(public_settings: tuple[bool, str]) -> dict:
    for name in ("permit.json", "sealed.sqlite3", "names.txt"):
        item = CASE / name
        require(item.is_file() and not item.is_symlink() and not CASE.is_symlink())
    claim = json.loads((CASE / "permit.json").read_text("utf-8"), object_pairs_hook=unique_object)
    require(type(claim["task"]) is int and claim["task"] == 1)
    for key in ("sha256", "digest"):
        require(bool(re.fullmatch("[0-9a-f]{64}", claim[key])))
    titles = (CASE / "names.txt").read_text("utf-8").strip()
    enabled, names = public_settings
    require(enabled and titles and names.strip() == titles)
    expiry = claim["expires"]
    require(type(expiry) in (float, int) and math.isfinite(expiry) and time() < expiry)
    if any(k in claim or (CASE / name).exists() or (CASE / name).is_symlink()
           for k, name in MOUNTS):
        for k, name in MOUNTS:
            path = CASE / name
            require(path.is_file() and not path.is_symlink() and re.fullmatch("[a-f0-9]{64}", claim[k]))
    return dict(claim, titles=titles)


def manifest(db: sqlite3.Connection, digest: str) -> tuple:
    db.row_factory = sqlite3.Row
    (grant,), = db.execute("SELECT grant_id FROM pkg_snapshot WHERE id=1")
    job = db.execute(f"""
        SELECT s.*,c.requested_at,c.root_id,c.state,c.target_path,c.coverage_level,r.scope_id,
               g.auth_version,g.account_generation,p.object_id target_object_id,
               p.parent_provider_id target_parent,p.name target_name
        {snap._BOUND_TARGET}
        JOIN cloud_scope_accounts a ON a.scope_id=r.scope_id
        JOIN cloud_native_scopes n ON n.scope_id=r.scope_id
        JOIN cloud_scopes cs ON cs.id=r.scope_id AND cs.storage='native:'||n.storage
        JOIN pkg_package k ON k.id=s.package_id AND k.scope_id=g.scope_id
          AND k.account_generation=g.account_generation AND k.directory_id=s.target_id
        WHERE {snap._VALID_TARGET} AND c.paused=0 AND c.failure_count=0 AND c.problem IS NULL
          AND s.digest_version=1 AND s.digest=? AND r.active=1 AND g.role=r.role AND g.role='package'
          AND g.scope_id=r.scope_id AND g.revoked_at IS NULL AND a.invalidated=0
          AND length(a.account_fingerprint)=64 AND a.account_fingerprint NOT GLOB '*[^0-9a-f]*'
          AND a.account_fingerprint=g.account_fingerprint AND g.account_generation>0
          AND g.account_generation=(SELECT max(account_generation) FROM pkg_scope WHERE scope_id=g.scope_id)
          AND g.auth_version=(SELECT max(auth_version) FROM pkg_scope WHERE root_id=g.root_id)
    """, (1, grant, digest)).fetchone()
    require(job is not None)
    count = snap._checked_seal(db, job, 10000)
    dup.cmp._check_directory_times(db, 1, dup.cmp.now_ms())
    require(not db.execute("SELECT 1 FROM pkg_recognition WHERE manual IS NOT NULL OR nfo IS NOT NULL").fetchone())
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='pkg_nfo'").fetchone():
        require(not db.execute("SELECT 1 FROM pkg_nfo").fetchone())
    data = media.inventory(db, 1, *snap._tree_members(db, job, 1, count))
    require(len(data[1]) == 51)
    return job, count, data


def simulate(db, job, count, routes: dict, docs: dict) -> dict:
    space = job["scope_id"], job["account_generation"]
    trees, sources = {}, []
    files, _ = dup.cmp._compare_members(db, {1: (job, count)}, space, trees, sources)
    collected = space, trees, files, sources, {}, set(), {}
    return dup._compare_rows(db, 1, 1, dup.screen.policy({}), dup.sim.routes(routes), collected, (),
                             defaultdict(set), defaultdict(set), [], sealed_docs=docs)


def public_row(row: dict, lookup: media.PublicLookup) -> dict:
    clue = media.clues(Path(row["relative_path"]))
    best = row.get("recommendation") or {}
    confirmed = row["identity_status"] == "automatic" and row["identity_confirmed"]
    duplicates, suggestion, target = row["duplicates"], row["suggestion"], row["target"]
    title = best.get("title", "")
    if not re.fullmatch(r"[\w一-鿿 '’·:：!?！？（）()，、。-]{1,120}", title) or re.search(
            r"(?i)https?:|[a-f0-9]{32}|token|password|passkey", title):
        title = ""
    classification = dict(row["classification"])
    classification["basis"] = [s for s in classification["basis"] if not s.startswith("NFO 类型编号")]
    final = (best.get("media_type"), best.get("tmdb_id")) if confirmed else ("", "")
    direct = row.get("mp_type", ""), row.get("mp_tmdb_id", "")
    difference = ""
    if direct != final:
        difference = ("原生结果待核 " + "、".join(row["identity_reasons"]) if not confirmed
                      else "原生未确认，候选补证" if not direct[1] else "可信证据与原生身份不一致")
    if row.get("fallback_status", "").startswith("year_"):
        difference = "同名电影与公开年份冲突，" + ("按年补证并通过详情核验" if confirmed else "补证不足待核")
    return dict(**row.get("cross", {}), object_id=row["object_id"], mp_status=row.get("mp_status", "unmatched"),
                mp_tmdb_id=direct[1], mp_type=direct[0], mp_cache_hit=row.get("mp_cache_hit", 0),
                mp_page_hit=row.get("mp_page_hit", 0), mp_host_cache_hit=row.get("mp_host_cache_hit"), mp_error=row.get("mp_error", ""),
                mp_year=row.get("mp_year"), difference=difference,
                quality_conflict=bool(row["quality"].get("conflicts")),
                height_known=bool(row["traits"].get("height")),
                fallback_status=row.get("fallback_status", ""), fallback_error=row.get("fallback_error", ""),
                category_source=row.get("category_source", ""), naming_source=row.get("naming", ""),
                category_error=row.get("category_error", best.get("category_error", "")),
                naming_error=row.get("naming_error") or best.get("naming_error", ""),
                manual_review=suggestion.get("manual_review", suggestion.get("review", False)),
                version_review=int(row.get("version_review", False)), nfo_status=row.get("nfo_status", "absent"),
                nfo_matched=len(row.get("nfo_ids", [])), nfo_parsed=row.get("nfo_parsed", 0),
                nfo_usable=row.get("nfo_usable", 0), nfo_non_xml_text=row.get("nfo_text", 0),
                nfo_invalid=row.get("nfo_invalid", 0), nfo_other_work=row.get("nfo_other_work", False),
                clue=lookup.file_title(clue) or "",
                years=clue["years"], version_years=clue["version_years"], editions=clue["editions"],
                seasons=clue["seasons"], episodes=clue["episodes"], id_hints=len(clue["tmdb_ids"]),
                candidates=len(row["candidates"]), standard_title=title if confirmed else "",
                candidate_year=best.get("year") if best.get("verified") and not best.get("conflicts") else None,
                year=best["year"] if confirmed else "", media_type=best["media_type"] if confirmed else "",
                tmdb_id=best["tmdb_id"] if confirmed else "", season=row["season"], episode=row["episode"],
                basis=best.get("basis", []), episode_checked=best.get("episode_match") is True,
                identity=row["identity_status"], reasons=sorted(set(row["identity_reasons"] + duplicates["issues"])),
                duplicates=duplicates["kinds"], exact=[h["object_id"] for h in duplicates["hits"]
                                                       if h["kind"] == "exact"],
                variant=row["has_variant"], pending_versions=len(duplicates["pending"]),
                protected=suggestion["protected"] and not suggestion.get("separate_add", False),
                overwrite_forbidden=True, version_tags=suggestion.get("version_tags", []),
                suggestion=suggestion["label"],
                review=suggestion.get("review", False), decision_reasons=suggestion["reasons"],
                classification=classification, preview=target["preview"],
                target_folder=row["classification"]["folder"], conflicts=target["conflicts"],
                actual_eligible=False, cross_library=target["cross_library"],
                included=target["included"], excluded=[] if target["included"] else
                suggestion["reasons"] + target["conflicts"])


def attachment_counts(rows: list[dict]) -> dict:
    linked, usable = set(), set()
    for row in rows:
        if row["nfo_status"] not in ("ambiguous", "unread"):
            linked.update(row["nfo_ids"])
        if row["nfo_status"] == "consistent":
            usable.update(row["nfo_ids"])
    return dict(linked=len(linked), usable_objects=len(usable))


def masked_locations(rows: list[dict]) -> list[dict]:
    """按相对路径前缀分配本次报告内的序号，保留目录关系及目标碰撞。"""
    labels = {}

    def mask(path: str, root: str) -> str:
        parts = Path(path).parts
        result = [root]
        for i in range(len(parts)):
            key = root, parts[:i+1]
            kind = "文件" if i+1 == len(parts) else "目录"
            result.append(kind + str(labels.setdefault(key, len(labels)+1)))
        return "/".join(result) if parts else ""

    return [dict(object_id=r["object_id"], original=mask(r["relative_path"], "包内"),
                 target=r["target"]["location"] if "mp_status" in r else mask(r["target"]["path"], "模拟库")) for r in rows]


def checksum(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def invalidate_recognition(db: sqlite3.Connection) -> None:
    # 仅副本修改规则标记，analyze_rows 仍能核对上次结果中的可信冲突。
    db.execute("UPDATE pkg_recognition SET rules=0 WHERE snapshot_id=1")


MOUNTS = (("library_sha256", "library.json"), ("v322_sha256", "v322.csv"))


def verify_mounts(claim: dict) -> None:
    for key, name in MOUNTS:
        require(checksum(CASE / name) == claim[key])


def index_connection(*, create: bool = False) -> sqlite3.Connection:
    path = CONFIG / "pt115-library.sqlite3"
    if create and not path.exists():
        path.touch(mode=0o600, exist_ok=False)
    require(path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1)
    return sqlite3.connect(path.as_uri() + ("?mode=rw" if create else "?mode=ro"), uri=True)


def restore(host, claim: dict, stamp: str) -> None:
    verify_mounts(claim)
    require(stamp == sha256(json.dumps(claim, sort_keys=True).encode()).hexdigest())
    with closing(index_connection()) as index:
        key, digest, summary = index.execute("""
            SELECT run,digest,summary FROM resume JOIN seal USING(token)
            WHERE slot=1 AND stamp=? AND token=?""", (stamp, claim["library_sha256"])).fetchone()
    info = json.loads(summary)
    library.fresh(info["created"], info["finished"], claim["expires"])
    require(re.fullmatch("[a-f0-9]{32}", key))
    path = CONFIG / f"pt115-case-{key}.sqlite3"
    require(path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1 and checksum(path) == digest)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        payload, stored = db.execute("SELECT payload,summary FROM case_result WHERE stamp=?", (stamp,)).fetchone()
        require(json.loads(stored) == info)
        counts = dict(db.execute("SELECT role,count(*) FROM library WHERE kind='file' GROUP BY role"))
        require(({"movie": 0, "tv": 0} | counts) == info["roles"])
        result = json.loads(payload) if payload else None
        if result:
            require(result["library"] == info and len(result["items"]) == 51)
            # 冷启动时核对当前发布的两库与运行副本，不能只信同样的文件计数。
            with closing(index_connection()) as index:
                index.execute("BEGIN")
                binding = index.execute("""
                    SELECT run,digest,summary,boundary FROM resume JOIN seal USING(token)
                    WHERE slot=1 AND stamp=? AND token=?""", (stamp, claim["library_sha256"])).fetchone()
                boundary, = db.execute("SELECT boundary FROM case_result WHERE stamp=?", (stamp,)).fetchone()
                require(binding == (key, digest, summary, boundary))
                query = "SELECT * FROM library ORDER BY id"
                require(all(a == b for a, b in zip(index.execute(query), db.execute(query), strict=True)))
    report = admin_report(result, result["nfo"]) if result else None
    require(checksum(CASE / "sealed.sqlite3") == claim["sha256"] and permit(host) == claim)
    host._sealed_report = report
    host._sealed_copy = key, stamp, digest
    if getattr(host, "_sealed_native", None) is None:
        host._sealed_native = ({}, {})


def import_library(original, job, claim, verify_source) -> dict:
    token = claim["library_sha256"]
    raw = (CASE / "library.json").read_bytes()
    require(sha256(raw).hexdigest() == token)
    verify_mounts(claim)
    data = json.loads(raw, object_pairs_hook=unique_object)
    boundary, roots, reserved = library.validate(original, job, claim, data)
    reserved.update(r[0] for r in original.execute("""
        SELECT o.provider_id FROM pkg_member m JOIN cloud_objects o ON m.object_id=o.id
        WHERE m.snapshot_id=1"""))
    rows = library.records(data, roots, reserved)

    def guard():
        library.fresh(data["created"], data["finished"], claim["expires"])
        verify_source()
        verify_mounts(claim)

    with closing(index_connection(create=True)) as index:
        return library.publish(index, data, token, boundary, rows, guard)


def run(host, body: dict) -> dict:
    claim = permit(host)
    source = CASE / "sealed.sqlite3"
    stamp = sha256(json.dumps(claim, sort_keys=True).encode()).hexdigest()

    def check() -> None:
        require(permit(host) == claim)

    def verify_source() -> None:
        require(checksum(source) == claim["sha256"])
        check()

    start = body == {"action": "start"}
    require(start or (body.keys() == {"action", "run"} and body["action"] == "next"
                      and re.fullmatch("[a-f0-9]{32}", body["run"])))
    key = uuid4().hex if start else body["run"]
    dest = CONFIG / f"pt115-case-{key}.sqlite3"
    indexed = "library_sha256" in claim
    verify_source()
    with closing(sqlite3.connect(source.as_uri() + "?immutable=1&mode=ro", uri=True)) as original:
        original.execute("PRAGMA query_only=ON")
        source_job, _, source_data = manifest(original, claim["digest"])
        total = sum(Path(name).suffix.casefold() == ".nfo" for name in source_data[2].values())
        docs, stats = {}, dict(total=total, read=0, unread=total, parsed=0, non_xml_text=0, invalid=0)
        if indexed:
            if start:
                info = import_library(original, source_job, claim, verify_source)
            else:
                restore(host, claim, stamp)
        if start:
            dest.touch(mode=0o600, exist_ok=False)
        require(dest.is_file() and not dest.is_symlink() and dest.stat().st_nlink == 1)
        if not start:
            require(host._sealed_copy == (key, stamp, checksum(dest)))
        with closing(sqlite3.connect(dest.as_uri() + "?mode=rw", uri=True)) as db, db:
            if start:
                original.backup(db)
                require(db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete")
            db.execute("BEGIN IMMEDIATE")
            job, count, data = manifest(db, claim["digest"])
            require(tuple(job) == tuple(source_job) and data[2] == source_data[2])
            if start:
                db.execute("CREATE TABLE case_progress(binding TEXT PRIMARY KEY, offset INTEGER)")
                db.execute("INSERT INTO case_progress VALUES(?,0)", (stamp,))
                # 旧规则不可复用。仅保留明确冲突，供刷新和最终离线模拟复核。
                invalidate_recognition(db)
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='pkg_series_evidence'").fetchone():
                    db.execute("DELETE FROM pkg_series_evidence WHERE snapshot_id=1")
            if indexed:
                if start:
                    db.execute("CREATE TABLE case_result(stamp PRIMARY KEY,summary,boundary,payload)")
                    db.execute("CREATE TABLE library(id PRIMARY KEY,role,parent,path,kind,size,modified,sha1,alias)")
                    db.execute("CREATE INDEX library_content ON library(sha1,size)")
                    with closing(index_connection()) as index:
                        index.execute("BEGIN")
                        boundary, = index.execute("SELECT boundary FROM seal WHERE token=?",
                                                  (claim["library_sha256"],)).fetchone()
                        db.executemany("INSERT INTO library VALUES(?,?,?,?,?,?,?,?,?)",
                                       index.execute("SELECT * FROM library"))
                    db.execute("INSERT INTO case_result VALUES(?,?,?,NULL)", (stamp, json.dumps(info), boundary))
                summary_text, boundary, payload = db.execute(
                    "SELECT summary,boundary,payload FROM case_result WHERE stamp=?", (stamp,)).fetchone()
                info = json.loads(summary_text)
                library.fresh(info["created"], info["finished"], claim["expires"])
                if payload:
                    return json.loads(payload)
            (offset,), = db.execute("SELECT offset FROM case_progress WHERE binding=?", (stamp,))
            ids = sorted(data[1])
            require(0 <= offset <= len(ids))
            lookup = media.PublicLookup(claim["titles"], check, retry_without_year=True)
            # 仅提交成功后发布本轮缓存，运行、许可和副本校验值必须一致。
            works, seasons = ({}, {}) if start else host._sealed_native
            lookup.resume_native(works)
            if not start and offset < len(ids):
                lookup.restore(db, 1, job["auth_version"])
                lookup.seasons.update(seasons)
                batch = ids[offset:offset+2]
                _, updates = media.analyze_rows(db, 1, data, batch, {"refresh": True}, lookup)
                require(len(updates) == len(batch))
                db.executemany("""INSERT INTO pkg_recognition VALUES(?,?,?,?,?,?)
                    ON CONFLICT(snapshot_id,object_id) DO UPDATE SET
                    rules=excluded.rules,automatic=excluded.automatic""", updates)
                lookup.save(db, 1)
                offset += len(batch)
                db.execute("UPDATE case_progress SET offset=?", (offset,))
            result = dict(run=key, processed=offset, total=len(ids), stats=lookup.stats)
            if offset == len(ids):
                report = simulate(db, job, count, claim["routes"], docs)
                rows = report["items"]
                stats.update(absent=sum(not r["nfo_ids"] for r in rows),
                             associated_parsed=sum(bool(r["nfo_parsed"]) and r["nfo_status"] != "ambiguous"
                                                   for r in rows),
                             conflict=sum(r["nfo_status"] == "conflict" for r in rows),
                             other_work=sum(r["nfo_other_work"] for r in rows),
                             incomplete=sum(r["nfo_status"] == "unverified" for r in rows),
                             matched=sum(bool(r["nfo_ids"]) for r in rows),
                             usable=sum(bool(r["nfo_usable"]) for r in rows),
                             ambiguous=sum(r["nfo_status"] == "ambiguous" for r in rows),
                             review=sum(r["nfo_status"] == "conflict" for r in rows))
                stats.update(attachment_counts(rows))
                result["nfo"] = stats
                if indexed:
                    roots = json.loads(boundary)[-1]
                    sources = list(dup.cmp._file_rows(db, job, 1, count))
                    library.identify(db, roots, lookup, sources, report)
                    works, gaps = package_cross.apply(db, report, sources, roots)
                else:
                    works, gaps = {}, set()
                advice = package_versions.compare(report, works, gaps)
                result["locations"] = masked_locations(rows)
                report["simulation"]["revision"] = dup.sim.revision(report)
                dup.sim.save(db, report, dup.cmp.now_ms())
                simulation = report["simulation"]
                simulation["members"] = {role: len(ids_) for role, ids_ in simulation["members"].items()}
                result["simulation"] = simulation
                result["items"] = [public_row(row, lookup) for row in report["items"]]
                for item in result["items"]:
                    item["version_advice"] = advice[item["object_id"]]
            if indexed:
                result["library"] = info
                if "items" in result:
                    db.execute("UPDATE case_result SET payload=?", (json.dumps(result),))
                verify_mounts(claim)
                library.fresh(info["created"], info["finished"], claim["expires"])
            verify_source()
    binding = key, stamp, checksum(dest)
    check()
    if indexed:
        with closing(index_connection(create=True)) as index, index:
            index.execute("BEGIN IMMEDIATE")
            require(index.execute("SELECT token FROM seal").fetchone() == (claim["library_sha256"],))
            index.execute("INSERT OR REPLACE INTO resume VALUES(1,?,?,?,?,NULL)",
                          (claim["library_sha256"], stamp, key, binding[2]))
    host._sealed_report = admin_report(result, stats) if "items" in result else None
    host._sealed_native = (lookup.native_cache, lookup.seasons) if offset < len(ids) else ({}, {})
    host._sealed_copy = binding
    return result


def admin_report(result: dict, stats: dict) -> dict:
    """只投影管理员需要的公开身份、脱敏位置和模拟决定。"""
    fields = ("standard_title year media_type tmdb_id season episode mp_status mp_type mp_tmdb_id "
              "mp_year mp_cache_hit mp_page_hit difference category_source naming_source naming_error "
              "version_review protected duplicates cross_library included excluded manual_review "
              "suggestion quality_conflict actual_eligible reasons").split()
    # 以整批报告判断版本建议是否存在，避免首项缺字段时丢失逐项预检。
    if any("version_advice" in row for row in result["items"]):
        fields.append("version_advice")
    if result["items"] and "action" in result["items"][0]:
        fields.extend(("object_id", "action", "decision", "reason", "exact_keys",
                       "work_keys", "suspect_keys", "version_keys", "version_match", "episode_match", "size", "quality_evidence",
                       "versions", "identity", "preview", "overwrite_forbidden"))
    items = []
    for row, loc in zip(result["items"], result["locations"], strict=True):
        require(row["object_id"] == loc["object_id"])
        items.append(dict({k: row[k] for k in fields}, original=loc["original"], target=loc["target"],
                          basis=row["classification"]["basis"]))
    report = dict(simulation_summary(result["items"]), nfo=stats, items=items,
                  preflight_write_count=0,
                  dry_run=result.get("simulation", {}).get("dry_run"),
                  **({"library": result["library"]} if "library" in result else {}),
                  manual_review=sum(bool(r["manual_review"]) for r in items))
    # 预检只随版本建议一起公开，避免无版本证据的旧报告产生伪计划。
    if any("version_advice" in row for row in items):
        preflight = package_preflight.build(items)
        report["preflight"] = preflight
        report["preflight_summary"] = package_preflight.summarize(preflight)
    return report


def summary(rows: list[dict]) -> dict:
    confirmed = [r for r in rows if r["identity"] == "automatic" and r["tmdb_id"]]
    return dict(available=True, total=len(rows), candidates=sum(bool(r["candidates"]) for r in rows),
                confirmed=len(confirmed), review=len(rows) - len(confirmed),
                movies=sum(r["media_type"] == "movie" for r in confirmed),
                episodes=sum(r["media_type"] == "tv" and r["episode_checked"] for r in confirmed),
                protected=sum(bool(r["protected"]) for r in rows),
                variants=sum(bool(r["variant"]) for r in rows),
                exact=sum(bool(r["exact"]) for r in rows),
                included=sum(bool(r["included"]) for r in rows))


def simulation_summary(rows: list[dict]) -> dict:
    counts = summary(rows)
    version_actions = {action: sum((r.get("version_advice") or {}).get("action") == action
                                   for r in rows)
                      for action in ("add", "episode", "skip", "review", "upgrade", "keep", "coexist")}
    counts.update(mp_matched=sum(r.get("mp_status") == "matched" for r in rows),
                  version_actions=version_actions,
                  version_advice_count=sum(bool(r.get("version_advice")) for r in rows),
                  mp_cache_hits=sum(r.get("mp_cache_hit", 0) for r in rows),
                  mp_page_hits=sum(r.get("mp_page_hit", 0) for r in rows),
                  version_review=sum(r.get("version_review", 0) for r in rows),
                  identity_review=counts["review"], review=sum(r["review"] for r in rows),
                  recommended=sum(r["suggestion"] == "建议入库" for r in rows),
                  classified=sum(bool(r["classification"]["rule"] and r["classification"]["folder"]
                                      and not r["classification"]["conflicts"]) for r in rows),
                  targets=sum(r["preview"] for r in rows),
                  conflicts=sum(bool(r["conflicts"]) for r in rows),
                  eligible=sum(r["actual_eligible"] for r in rows),
                  uncovered=sum(r["cross_library"] == "未完成跨库核验" for r in rows))
    return counts


def read_report(host) -> dict:
    claim = permit(host)
    if "library_sha256" in claim:
        restore(host, claim, sha256(json.dumps(claim, sort_keys=True).encode()).hexdigest())
    key, stamp, digest = host._sealed_copy
    require(stamp == sha256(json.dumps(claim, sort_keys=True).encode()).hexdigest())
    dest = CONFIG / f"pt115-case-{key}.sqlite3"
    require(dest.is_file() and not dest.is_symlink() and dest.stat().st_nlink == 1)
    require(checksum(dest) == digest and checksum(CASE / "sealed.sqlite3") == claim["sha256"])
    require(permit(host) == claim)
    return dict(host._sealed_report)
