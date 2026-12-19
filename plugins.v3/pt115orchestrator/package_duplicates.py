"""只读全局查重。命中是文件或作品证据，不代表可清理。"""
from collections import defaultdict
import json
import sqlite3

from . import package_simulation as sim
from . import package_screen as screen
from . import package_compare as cmp
from . import package_recognition as media
from .package_claims import claim_fingerprint
from .package_groups import Member, simulation_members
from .package_snapshot import _scan_version, check_final_scan_version, _package_read_guard, _review_snapshot


def identity(row: dict) -> tuple | None:
    if not row["identity_confirmed"] or not row["tmdb_id"]:
        return None
    key = row["media_type"], row["tmdb_id"]
    return key + (row["season"], row["episode"]) if key[0] == "tv" else key


def traits(report: dict) -> dict:
    values = defaultdict(set)
    for source in report["sources"].values():
        for field, options in source.items():
            if field not in report["conflicts"] and field != "size_bytes":
                values[field].update(options)
    for sub in report["external_subtitles"]:
        values["external_subtitles"].update(sub["labels"])
    return {field: sorted(options) for field, options in values.items() if options}


def _value_equal(left, right) -> bool:
    """比较特征值时忽略无序集合/列表的排列差异。"""
    if isinstance(left, (list, tuple, set, frozenset)) or isinstance(right, (list, tuple, set, frozenset)):
        def normalize(value):
            if isinstance(value, (list, tuple, set, frozenset)):
                return tuple(sorted(repr(item) for item in value))
            return (repr(value),)
        return normalize(left) == normalize(right)
    return left == right


def differences(left: dict, right: dict) -> dict:
    # 缺少标记不证明没有某种音轨或剪辑，仅提示单侧线索。
    return {field: [left.get(field), right.get(field)] for field in sorted(left.keys() | right.keys())
            if not _value_equal(left.get(field), right.get(field))}


def pending_key(row: dict) -> tuple | None:
    """只用路径中的同名同年非剧集线索做提示，不向身份或正式命中写回。"""
    clues = row.get("path_clues") or {}
    years = clues.get("years", [])
    name = media.title_key(clues.get("cn_name") or clues.get("original_title"))
    if (row["media_type"] not in (None, "movie") or row.get("season") is not None
            or row.get("episode") is not None or len(years) != 1 or row["year"] != years[0]
            or len(name) < 2 or name.isdecimal() or clues.get("seasons") or clues.get("episodes")):
        return None
    return name, years[0]


def keeper(task: int, oid: int, hits: list[dict]) -> dict | None:
    """仅作保留参考。正式库优先，其余按快照、对象稳定排序。"""
    peers = [(h["scope"] != "library", h["task"], h["object_id"])
             for h in hits if h["kind"] == "exact"]
    if not peers:
        return None
    package, sid, other = min([*peers, (True, task, oid)])
    scope = "library" if not package else "internal" if sid == task else "package"
    return dict(scope=scope, task=sid, object_id=other, current=(task, oid) == (sid, other))


def _activity(db: sqlite3.Connection) -> dict:
    """按下载器和任务关联最近一代。观测未保存季集，只作为作品级线索。"""
    found = defaultdict(set)
    for kind, mid, downloading, uploading in db.execute("""
        SELECT DISTINCT m.media_type,m.media_id,t.status='DOWNLOADING' AND t.missing_count=0,
            EXISTS(SELECT 1 FROM upload_attempts a WHERE a.task_id=t.id
                   AND a.result='UPLOADING' AND a.ended_at IS NULL)
        FROM mp_observations m JOIN torrent_tasks t
          ON t.downloader=m.downloader AND t.info_hash=m.info_hash
        WHERE m.kind='download' AND m.media_source='themoviedb' AND m.media_id IS NOT NULL
          AND m.media_type IN ('电影','电视剧')
          AND NOT EXISTS(SELECT 1 FROM torrent_tasks n WHERE n.downloader=t.downloader
                         AND n.info_hash=t.info_hash AND n.generation>t.generation)
    """):
        key = ("movie" if kind == "电影" else "tv", mid)
        if downloading:
            found[key].add("download")
        if uploading:
            found[key].add("upload")
    return found


def _plans(db: sqlite3.Connection, space: tuple, now: int) -> dict:
    plans = defaultdict(set)
    for pid, digest, candidates in db.execute("""
        SELECT p.id,c.fingerprint,NULL FROM pkg_plan p JOIN pkg_claim c ON c.plan_id=p.id
        WHERE p.scope_id=? AND p.account_generation=? AND p.released_at IS NULL
          AND p.created_at<=? AND p.expires_at>? AND c.kind='content' AND c.released_at IS NULL
        UNION ALL
        SELECT p.id,NULL,m.candidates FROM pkg_plan p JOIN pkg_movie_evidence m ON m.plan_id=p.id
        WHERE p.scope_id=? AND p.account_generation=? AND p.released_at IS NULL
          AND p.created_at<=? AND p.expires_at>? AND m.expires_at>?
    """, (*space, now, now, *space, now, now, now)):
        if digest:
            plans[digest].add(pid)
        else:
            for source, kind, mid, _, year in json.loads(candidates):
                if source == "tmdb":
                    plans[kind, mid, year].add(pid)
    return plans


def _library_tree(db, proof, sid: int) -> tuple:
    root = Member(sid, 0, "", proof.path.rsplit("/", 1)[-1], "dir", proof.chain[-1])
    rows = db.execute("""
        SELECT m.object_id,m.parent_provider_id,m.name,m.kind,o.provider_id
        FROM pkg_member m JOIN cloud_objects o ON o.id=m.object_id WHERE m.snapshot_id=?
    """, (sid,))
    return root, tuple(Member(sid, *row) for row in rows)


def _collect(db, proofs, ref: cmp.PackageRef, now: int) -> tuple:
    space = db.execute("""
        SELECT g.scope_id,g.account_generation,s.package_id FROM pkg_scope g
        JOIN pkg_snapshot s ON s.grant_id=g.id WHERE s.id=? AND g.root_id=?
    """, (ref.snapshot_id, ref.root_id)).fetchone()
    if not space:
        raise PermissionError
    refs = [ref]
    for row in db.execute("""
        SELECT g.root_id,g.auth_version,max(s.id) FROM pkg_snapshot s JOIN pkg_scope g ON g.id=s.grant_id
        WHERE g.scope_id=? AND g.account_generation=? AND g.revoked_at IS NULL
          AND g.role='package' AND s.package_id<>? AND s.sealed_at IS NOT NULL
        GROUP BY s.package_id ORDER BY s.package_id LIMIT 65
    """, tuple(space)):
        refs.append(cmp.PackageRef(*row))
    if len(refs) > 64:
        raise cmp.CoverageError("package_group_limit")
    trees, sources = {}, []
    files, space = cmp._read_packages(db, tuple(refs), proofs, True, True, 10000, trees, sources)
    for sid in trees:
        cmp._check_directory_times(db, sid, now)
    libraries = tuple(cmp.LibraryRef(*r) for r in db.execute("""
        SELECT root_id,auth_version FROM pkg_scope WHERE scope_id=? AND account_generation=?
          AND role='library' AND revoked_at IS NULL ORDER BY root_id
    """, space))
    coverage, matches = (), ()
    if libraries:
        coverage, matches = cmp._library_files(
            db, space, (r for r in sources if r["snapshot_id"] == ref.snapshot_id),
            proofs, libraries, now, True, True, 10000, require_all=True)
    roots = {p.root_id: p for p in proofs if p.scope_id == space[0] and p.role == "library"}
    gaps = {rid: ["unauthorized"] for rid in roots}
    for item in coverage:
        gaps[item.root_id] = list(item.gaps)
        if not item.gaps and item.snapshot_id is not None:
            trees[item.snapshot_id] = _library_tree(db, roots[item.root_id], item.snapshot_id)
    return (space, trees, files, sources, {m.object_id: m for m in matches},
            {c.snapshot_id for c in coverage if not c.gaps}, gaps)


def summarize(hits: list[dict], issues: set[str], uncertain: bool) -> dict:
    # 大组先为每种来源及证据保留一条，避免其他来源被包内命中淹没。
    counts = defaultdict(int)
    examples, rest = [], []
    for hit in hits:
        key = hit["scope"], hit["kind"]
        if not counts[key]:
            examples.append(hit)
        elif len(rest) < 30:
            rest.append(hit)
        counts[key] += 1
    return dict(kinds=sorted({kind for _, kind in counts}), count=len(hits),
                counts=[dict(scope=s, kind=k, count=n) for (s, k), n in counts.items()],
                hits=(examples + rest)[:30], issues=sorted(issues),
                review=bool(issues or hits or uncertain))


def compare(db: sqlite3.Connection, proofs: tuple, ref: cmp.PackageRef, page: int, now: int, rules: dict | None = None,
            routes: dict | None = None, *, attachments=()) -> dict:
    collected = _collect(db, proofs, ref, now)
    space = collected[0]
    return _compare_rows(db, ref.snapshot_id, page, rules, routes, collected, proofs,
                         _plans(db, space, now), _activity(db), sim.active(db, space, ref.snapshot_id, now),
                         attachments=attachments)


def _compare_rows(db, task, page, rules, routes, collected, proofs, plans, activity, active, *,
                  sealed_docs=None, attachments=()):
    space, trees, files, sources, library, frozen, gaps = collected
    exact, works = defaultdict(list), defaultdict(list)
    evidence, ratings = {}, {}
    tentative = defaultdict(list)
    for file in files:
        for sid in file.snapshot_ids:
            evidence[sid, file.object_id] = file
            if file.status == "exact":
                exact[file.group_id].append((sid, file.object_id))
    digests = {r["object_id"]: r["sha1"] for r in sources if r["snapshot_id"] == task}
    occupied = set()
    for pid, payload in active:
        for path, kind, mid, year, season, episode, digest in json.loads(payload):
            occupied.add(path)
            key = (kind, mid, season, episode) if kind == "tv" else (kind, mid)
            plans[(*key, year)].add(f"模拟-{pid}")
            if digest:
                plans[digest].add(f"模拟-{pid}")
    selected = []
    for sid, tree in trees.items():
        grouped = media.snapshot.group_tree(*tree)
        if sid == task and routes is not None:
            members = simulation_members(grouped, attachments)
        data = media.inventory(db, sid, *tree, grouped=grouped)
        rows, _ = media.analyze_rows(db, sid, data, sorted(data[1]), {},
                                     sealed_docs=sealed_docs if sid == task else None)
        if sid == task:
            total = len(rows)
            selected = rows if routes is not None else rows[(page-1)*media.PAGE:page*media.PAGE]
        if routes is not None and sid in frozen:
            prefix = next(p.path for p in proofs if p.role == "library" and p.chain[-1] == tree[0].provider_id)
            for name in data[2].values():
                occupied.add(sim.normalized("影视资源/" + name))
                occupied.add(sim.normalized("影视资源/" + prefix.split("/影视资源/")[-1].strip("/") + "/" + name))
        for row in rows:
            key = identity(row)
            oid = row["object_id"]
            if rules is not None:
                ratings[sid, oid] = screen.evaluate((sid, oid), row["quality"], traits(row["quality"]), rules)
            hint = pending_key(row)
            if hint and (sid in frozen or evidence[sid, oid].status != "stale_member"):
                tentative[hint].append((sid, oid, key, row["tmdb_id"], traits(row["quality"])))
            if key and (sid in frozen or evidence[sid, oid].status != "stale_member"):
                works[key].append((sid, oid, row["year"], traits(row["quality"]), row["status"]))

    for row in selected:
        oid = row["object_id"]
        file = evidence[task, oid]
        key = identity(row)
        lib = library.get(oid)
        issues = set(row["reasons"])
        if file.status not in ("exact", "no_package_match"):
            issues.add(file.status)
        if lib and lib.status == "size_conflict":
            issues.add("size_conflict")
        hits = []

        def scope(sid):
            return "library" if sid in frozen else "internal" if sid == task else "package"

        if "size_conflict" not in issues:
            for sid, other in exact[file.group_id]:
                if other != oid:
                    hits.append(dict(scope=scope(sid), task=sid, object_id=other, kind="exact"))
            if lib:
                for hit in lib.hits:
                    hits.append(dict(scope="library", task=hit.snapshot_id, object_id=hit.object_id,
                                     kind="exact" if hit.snapshot_id else "index_hit"))
            if file.verified_size is not None:
                claim = claim_fingerprint("content", digests[oid].lower(), file.verified_size)
                hits.extend(dict(scope="plan", plan=pid, kind="content_claim")
                            for pid in sorted(plans[claim], key=str))
        if key and file.status != "stale_member":
            current = traits(row["quality"])
            for sid, other, year, peer, status in works[key]:
                if other == oid:
                    continue
                if year != row["year"]:
                    issues.add("year_conflict")
                    continue
                if status == "review":
                    issues.add("对方整理保护待核")
                hits.append(dict(scope=scope(sid), task=sid, object_id=other,
                                 kind="episode" if len(key) == 4 else "work",
                                 differences=differences(current, peer), traits=peer))
            for pid in sorted(plans[(*key, row["year"])] | plans[(*key, 0)], key=str):
                hits.append(dict(scope="plan", plan=pid, kind="work"))
            hits.extend(dict(scope=stage, kind="work_hint") for stage in sorted(activity[key[:2]]))
        pending = []
        keep = keeper(task, oid, hits)
        if file.status != "stale_member" and "size_conflict" not in issues:
            identical = {h["object_id"] for h in hits if h["kind"] == "exact"}
            for sid, other, confirmed, mid, peer in tentative.get(pending_key(row), ()):
                if other == oid or other in identical or (key and confirmed):
                    continue
                if mid and row["tmdb_id"] and mid != row["tmdb_id"]:
                    continue
                delta = differences(traits(row["quality"]), peer)
                if delta:
                    pending.append(dict(scope=scope(sid), task=sid, object_id=other, differences=delta))
                    if len(pending) >= 30:
                        break
        if pending:
            issues.add("同名同年版本待核")
        if rules is not None:
            row["suggestion"] = screen.suggest(ratings[task, oid], hits, ratings, rules, issues,
                                               bool(key), bool(gaps) and not any(gaps.values()))
        row["duplicates"] = summarize(hits, issues, not key)
        row["duplicates"].update(pending=pending, keeper=keep)
        if routes is not None:
            row["cross_library"] = "未完成跨库核验"
            if gaps and not any(gaps.values()) and lib:
                if any(h["scope"] == "library" for h in hits):
                    row["cross_library"] = "正式库有命中，待核"
                elif lib.status == "needs_review":
                    row["cross_library"] = "覆盖范围未命中，唯一性待核"
            identical = {h["object_id"] for h in hits if h["kind"] == "exact"}
            # 全局比较不签发人工选择版本，避免临时版本号使同一份审核证据反复失效。
            row.pop("revision", None)
            row["has_variant"] = any(h.get("differences") and h["object_id"] not in identical
                                     for h in hits)
            row["source_path"] = trees[task][0].name + "/" + row["relative_path"]
            row["traits"] = traits(row["quality"])
            row["_digest"] = digests.get(oid)
    report = dict(task=task, page=page if routes is None else 1, page_size=media.PAGE, total=total, items=selected,
                packages=len(trees)-len(frozen), library_gaps=gaps,
                library_covered=bool(gaps) and not any(gaps.values()))

    if routes is not None:
        sim.build(report, routes, occupied)
        report["simulation"]["members"] = members
    return report


def simulate(host, task: int, page: int, rules: dict, routes: dict,
             filters: dict | None = None, batch: dict | None = None, attachments=None) -> dict:
    if task <= 0 or page < 1:
        raise ValueError
    if attachments is not None and (type(attachments) is not list or len(attachments) > 10000):
        raise ValueError
    with host.store.guard_session() as check, host.store.watch_changes() as observer:
        stamp = (_scan_version(observer),)
        with host.store.read() as db, _review_snapshot(db):
            proofs, version = host.scope(db)
            now = cmp.now_ms()
            report = compare(db, proofs, cmp.PackageRef(host.root_id, version, task), page, now, rules, routes,
                             attachments=tuple(attachments or ()))
        report["policy"] = rules
        report["simulation"]["revision"] = sim.revision(report)
        with host.store.write() as db:
            check_final_scan_version(observer, stamp)
            if host.scope(db) != (proofs, version):
                raise PermissionError
            # 筛选不改变整包意向。save 会移除内部摘要。
            full = dict(report)
            sim.review_page(db, report, {} if filters is None else filters, batch)
            sim.save(db, full, now)
            host.session.check()
            host.session.check_expiry()
            check()
        report["items"] = report["items"][(page-1)*media.PAGE:page*media.PAGE]
        report["page"] = page
        return report


def run(host, task: int, page: int, rules: dict | None = None) -> dict:
    if task <= 0 or page < 1:
        raise ValueError
    with _package_read_guard(host.store), host.store.read() as db, _review_snapshot(db):
        proofs, version = host.scope(db)
        report = compare(db, proofs, cmp.PackageRef(host.root_id, version, task), page, cmp.now_ms(), rules)
        if rules is not None:
            report["policy"] = rules
        host.session.check()
        host.session.check_expiry()
        if host.scope(db) != (proofs, version):
            raise PermissionError
        return report
