"""PT 证据和本地 STRM 校验。每项校验分别保存结果。"""

from collections.abc import Callable
import os
from pathlib import PurePosixPath
import re
import sqlite3
import stat
from urllib.parse import parse_qs, urlsplit

from .cloud_index import Item, SHA1
from .store import Store
from .upload import _directory


MAX_STRM = 4096
REDIRECT_PATH = "/api/v1/plugin/P115StrmHelper/redirect_url"
MEDIA_TYPES = {".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".iso", ".m4v"}
CONTENT_RANGE = re.compile(r"bytes 0-0/([1-9][0-9]{0,18})")
Check = tuple[str, str]


def parse_origin(value: str) -> str:
    if not value:
        return ""
    try:
        split = urlsplit(value)
        port = split.port
    except ValueError as exc:
        raise ValueError("STRM 跳转地址需要 HTTP(S) 源站") from exc
    if (split.scheme not in {"https", "http"} or not split.hostname or split.username is not None
            or split.password is not None or split.path not in {"", "/"} or split.query or split.fragment):
        raise ValueError("STRM 跳转地址需要 HTTP(S) 源站")
    hostname = split.hostname.lower()
    if any(ord(c) < 33 for c in hostname) or "\\" in hostname:
        raise ValueError("无效 STRM 源站")
    host = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None and port != (443 if split.scheme == "https" else 80):
        host = f"{host}:{port}"
    return f"{split.scheme}://{host}"


def save_checks(db: sqlite3.Connection, revision: int, kind: str, reference: str,
                checks: dict[str, Check], now: int) -> None:
    outcomes = {value[0] for value in checks.values()}
    status = ("mismatch" if "fail" in outcomes else "verified" if outcomes == {"pass"}
              else "candidate" if "pass" in outcomes else "unknown")
    link = db.execute("""
        INSERT INTO cloud_links(revision_id,kind,reference,status,checked_at) VALUES (?,?,?,?,?)
        ON CONFLICT(revision_id,kind,reference) DO UPDATE SET status=excluded.status,checked_at=excluded.checked_at
        RETURNING id
    """, (revision, kind, reference, status, now)).fetchone()[0]
    if kind == "strm":
        db.execute("""
            INSERT OR IGNORE INTO cloud_verifications(link_id,check_kind,outcome,reason,checked_at)
            SELECT link_id,'last_range_success',outcome,reason,checked_at FROM cloud_verifications
            WHERE link_id=? AND check_kind='range' AND outcome='pass'
        """, (link,))
        if checks.get("range", (None,))[0] == "pass":
            checks = {**checks, "last_range_success": checks["range"]}
    db.execute("DELETE FROM cloud_verifications WHERE link_id=? AND check_kind<>'last_range_success'", (link,))
    db.executemany("""
        INSERT INTO cloud_verifications(link_id,check_kind,outcome,reason,checked_at) VALUES (?,?,?,?,?)
        ON CONFLICT(link_id,check_kind) DO UPDATE SET
          outcome=excluded.outcome,reason=excluded.reason,checked_at=excluded.checked_at
    """, [(link, key, outcome, reason, now) for key, (outcome, reason) in checks.items()])


def compare_upload(remote_size: int | None, remote_sha1: str | None,
                   expected_size: int | None, expected_sha1: str | None,
                   identity_confirmed: bool = False) -> dict[str, Check]:
    size = ("unknown", "size_unavailable")
    if remote_size is not None and expected_size is not None:
        size = ("pass", "same_size") if remote_size == expected_size else ("fail", "size_changed")
    digest = ("unknown", "sha1_unavailable")
    if remote_sha1 and expected_sha1 and SHA1.fullmatch(remote_sha1) and SHA1.fullmatch(expected_sha1):
        digest = (("pass", "same_sha1") if remote_sha1.lower() == expected_sha1.lower()
                  else ("fail", "sha1_changed"))
    return {"size": size, "sha1": digest, "upload_identity": (
        ("pass", "object_identity_confirmed") if identity_confirmed else ("unknown", "path_evidence_only")
    )}


def link_upload(db: sqlite3.Connection, root: sqlite3.Row, revision: int, item: Item, now: int) -> None:
    if root["role"] != "pt" or item.kind != "file":
        return
    matches = db.execute("""
        SELECT a.id,f.size FROM upload_attempts a
        LEFT JOIN task_files f ON (f.task_id,f.file_key,f.revision)=(a.task_id,a.file_key,a.revision)
        WHERE a.result='SUCCESS' AND a.dest=? AND a.ended_at IS NOT NULL AND a.ended_at<=?
        ORDER BY a.ended_at DESC,a.id DESC LIMIT 16
    """, (item.path, now)).fetchall()
    for attempt in matches:
        save_checks(db, revision, "pt_upload", str(attempt["id"]),
                    compare_upload(item.size, item.sha1, attempt["size"], None), now)
    identities = db.execute("""
        SELECT DISTINCT m.media_id FROM upload_attempts a
        JOIN torrent_tasks t ON t.id=a.task_id
        JOIN mp_observations m ON m.downloader=t.downloader AND m.info_hash=t.info_hash
        WHERE a.result='SUCCESS' AND a.dest=? AND a.ended_at<=? AND m.kind='download'
          AND m.media_source='themoviedb' AND m.media_id IS NOT NULL
        LIMIT 2
    """, (item.path, now)).fetchall()
    if len(identities) == 1 and re.fullmatch(r"[1-9][0-9]{0,15}", identities[0][0]):
        db.execute("""
            INSERT INTO cloud_media_facts(revision_id,field,value,source,observed_at)
            VALUES (?,'tmdb_id',?,'pt_upload_candidate',?)
            ON CONFLICT(revision_id,field) DO UPDATE SET value=excluded.value,observed_at=excluded.observed_at
            WHERE cloud_media_facts.source='pt_upload_candidate'
        """, (revision, identities[0][0], now))
    else:
        db.execute("DELETE FROM cloud_media_facts WHERE revision_id=? AND field='tmdb_id' AND source='pt_upload_candidate'",
                   (revision,))


def verify_locator(strm: str, origin: str, pickcode: str | None) -> Check:
    if not origin or not pickcode:
        return "unknown", "origin_or_pickcode_unavailable"
    if len(strm) > MAX_STRM or any(ord(char) < 32 for char in strm):
        return "fail", "invalid_strm_url"
    try:
        url = urlsplit(strm)
        if url.fragment or parse_origin(f"{url.scheme}://{url.netloc}") != origin:
            return "fail", "unexpected_origin"
        if url.path != REDIRECT_PATH:
            return "unknown", "unsupported_strm_format"
        values = parse_qs(url.query, keep_blank_values=True, max_num_fields=16)
    except ValueError:
        return "fail", "invalid_strm_url"
    has_pickcode = "pickcode" in values
    has_pick_code = "pick_code" in values
    if has_pickcode and has_pick_code:
        return "fail", "pickcode_ambiguous"
    param = values.get("pickcode") if has_pickcode else values.get("pick_code")
    if param != [pickcode]:
        return "fail", "pickcode_mismatch"
    return "pass", "pickcode_matches"


def inspect_strm_locator(strm: str, origin: str, pickcode: str | None) -> dict:
    """结构化检查 STRM 定位信息，不回显原始 URL 或敏感查询参数。"""
    outcome, reason = verify_locator(strm, origin, pickcode)
    return {
        "outcome": outcome,
        "reason": reason,
        "origin_matched": outcome == "pass" or reason not in {"unexpected_origin", "invalid_strm_url", "origin_or_pickcode_unavailable"},
        "redirect_path_matched": outcome == "pass" or reason not in {"unsupported_strm_format", "unexpected_origin", "invalid_strm_url", "origin_or_pickcode_unavailable"},
        "pickcode_matched": outcome == "pass",
    }


def pt_candidates_for_revision(db: sqlite3.Connection, revision_id: int) -> dict:
    """只读汇总指定云端修订的 PT 候选、PickCode 与 STRM 定位证据。"""
    rev = db.execute("""
        SELECT r.id AS revision_id, r.object_id, o.provider_id, p.path, r.size, r.sha1,
               r.pickcode IS NOT NULL AS has_pickcode
        FROM cloud_revisions r
        JOIN cloud_objects o ON o.id=r.object_id
        LEFT JOIN cloud_paths p ON p.revision_id=r.id AND p.until IS NULL
        WHERE r.id=?
    """, (revision_id,)).fetchone()
    if rev is None:
        return {"revision_id": revision_id, "found": False, "pt_candidates": [], "strm_links": [],
                "pickcode_status": "missing", "pickcode_changed": False, "media_facts": []}

    path = rev["path"]
    pt_candidates = []
    if path:
        rows = db.execute("""
            SELECT a.id AS attempt_id, a.task_id, a.result AS upload_result, a.mode AS upload_mode,
                   a.ended_at, f.size AS expected_size, t.downloader, t.info_hash,
                   (SELECT m.media_id FROM mp_observations m
                    WHERE m.downloader=t.downloader AND m.info_hash=t.info_hash
                      AND m.kind='download' AND m.media_source='themoviedb' AND m.media_id IS NOT NULL
                    ORDER BY m.first_observed DESC, m.record_key DESC LIMIT 1) AS media_id,
                   (SELECT l.status FROM cloud_links l
                    WHERE l.revision_id=? AND l.kind='pt_upload' AND l.reference=CAST(a.id AS TEXT)
                    LIMIT 1) AS link_status
            FROM upload_attempts a
            LEFT JOIN task_files f ON (f.task_id,f.file_key,f.revision)=(a.task_id,a.file_key,a.revision)
            LEFT JOIN torrent_tasks t ON t.id=a.task_id
            WHERE a.dest=?
            ORDER BY a.ended_at DESC, a.id DESC LIMIT 16
        """, (revision_id, path)).fetchall()
        for row in rows:
            checks = compare_upload(rev["size"], rev["sha1"], row["expected_size"], None)
            pt_candidates.append({
                "attempt_id": row["attempt_id"],
                "task_id": row["task_id"],
                "downloader": row["downloader"],
                "info_hash": row["info_hash"],
                "media_id": row["media_id"],
                "upload_result": row["upload_result"],
                "upload_mode": row["upload_mode"],
                "size_match": checks["size"][0],
                "sha1_match": checks["sha1"][0],
                "link_status": row["link_status"] or "unlinked",
                # 上传日志成功绝不单独构成可清理资格。
                "cleanup_eligible": False,
            })

    strm_links = []
    pickcode_changed = False
    for link in db.execute("""
        SELECT id, reference, status, checked_at FROM cloud_links
        WHERE revision_id=? AND kind='strm' ORDER BY id DESC
    """, (revision_id,)).fetchall():
        checks = {
            c["check_kind"]: {"outcome": c["outcome"], "reason": c["reason"], "checked_at": c["checked_at"]}
            for c in db.execute("""
                SELECT check_kind, outcome, reason, checked_at FROM cloud_verifications
                WHERE link_id=? ORDER BY check_kind
            """, (link["id"],)).fetchall()
        }
        changed = any(v["reason"] == "pickcode_changed" for v in checks.values())
        pickcode_changed = pickcode_changed or changed
        strm_links.append({
            "reference": link["reference"],
            "status": link["status"],
            "checked_at": link["checked_at"],
            "pickcode_changed": changed,
            "checks": checks,
        })

    facts = [
        dict(row) for row in db.execute("""
            SELECT field, value, source FROM cloud_media_facts WHERE revision_id=? ORDER BY field
        """, (revision_id,)).fetchall()
    ]
    pickcode_status = ("changed" if pickcode_changed else "present" if rev["has_pickcode"] else "missing")
    return {
        "revision_id": revision_id,
        "found": True,
        "object_id": rev["object_id"],
        "provider_id": rev["provider_id"],
        "has_pickcode": bool(rev["has_pickcode"]),
        "pickcode_status": pickcode_status,
        "pickcode_changed": pickcode_changed,
        "pt_candidates": pt_candidates,
        "strm_links": strm_links,
        "media_facts": facts,
    }


def verify_range(status: int, content_range: str, body: bytes, expected_size: int | None) -> Check:
    """适配器使用 bytes=0-0，完整响应和超长样本均拒绝。"""
    match = CONTENT_RANGE.fullmatch(content_range)
    if status != 206 or match is None or len(body) != 1:
        return "fail", "invalid_range_response"
    if expected_size is None:
        return "unknown", "size_unavailable"
    return ("pass", "range_matches_size") if int(match[1]) == expected_size else ("fail", "range_size_mismatch")


def _read_local(reference: PurePosixPath) -> str:
    with _directory(reference.parent) as folder:
        fd = os.open(reference.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("invalid_file")
            raw = stream.read(MAX_STRM + 1)
    if len(raw) > MAX_STRM:
        raise ValueError("invalid_file")
    return raw.decode("utf-8").rstrip("\r\n")


def validate_strm(reference: PurePosixPath, item: Item, origin: str,
                  probe: Callable[[str], tuple[int, str, bytes]] | None = None,
                  identity_confirmed: bool = False) -> dict[str, Check]:
    checks = {
        "locator": ("unknown", "strm_unavailable"),
        "storage_identity": ("pass", "storage_identity_confirmed") if identity_confirmed
        else ("unknown", "helper_storage_identity_unconfirmed"),
        "range": ("unknown", "remote_probe_not_enabled"),
    }
    try:
        url = _read_local(reference)
    except FileNotFoundError:
        checks["locator"] = ("unknown", "strm_not_found")
        return checks
    except (OSError, ValueError):
        checks["locator"] = ("fail", "strm_unreadable_or_invalid")
        return checks
    checks["locator"] = verify_locator(url, origin, item.pickcode)
    if probe is not None and checks["locator"][0] == "pass" and identity_confirmed:
        try:
            checks["range"] = verify_range(*probe(url), item.size)
        except (OSError, RuntimeError):
            checks["range"] = ("unknown", "range_unavailable")
    return checks


def review_strms(store: Store, job: sqlite3.Row, items: tuple[Item, ...], now: int,
                 origin: str, interrupted: Callable[[], bool]) -> None:
    if not job["strm_root"] or not origin:
        return
    for raw in items:
        if interrupted():
            return
        try:
            item = raw.normalized(job["provider_id"], job["path"])
        except (ValueError, TypeError):
            continue
        path = PurePosixPath(item.path)
        if item.kind != "file" or path.suffix.lower() not in MEDIA_TYPES:
            continue
        local = PurePosixPath(job["strm_root"]) / path.relative_to(job["root_path"])
        local = local.with_name(f"{local.name}.strm") if local.suffix.lower() == ".iso" else local.with_suffix(".strm")
        checks = validate_strm(local, item, origin)
        with store.write() as db:
            row = db.execute("""
                SELECT p.revision_id FROM cloud_paths p JOIN cloud_objects o ON o.id=p.object_id
                JOIN cloud_revisions r ON r.id=p.revision_id
                WHERE p.until IS NULL AND p.path=? AND o.scope_id=? AND o.provider_id=?
                  AND r.size IS ? AND r.modified IS ? AND r.pickcode IS ?
            """, (item.path, job["scope_id"], item.provider_id, item.size, item.modified, item.pickcode)).fetchone()
            if row is not None:
                previous = db.execute("""
                    SELECT 1 FROM cloud_links l JOIN cloud_verifications c ON c.link_id=l.id
                    WHERE l.revision_id=? AND l.kind='strm' AND l.reference=? AND c.check_kind='redirect'
                """, (row[0], str(local))).fetchone()
                if previous and checks["locator"][0] == "pass":
                    continue
                save_checks(db, row[0], "strm", str(local), checks, now)
