"""PT 自动化 Phase P2：后台分块本地 SHA1、115 云端一致性、STRM 核验、限速 ffprobe 抽检与账本回写。"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path, PurePosixPath
import re
from time import sleep, time
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from . import core_config, core_executor, core_ledger, core_mp_adapter, core_probe, pt_cleanup
from .cloud_provider import configured_storages
from .presentation import VIDEO

logger = logging.getLogger(__name__)

SHA1_CHUNK_BYTES = 4 * 1024 * 1024
DEFAULT_VERIFY_THROTTLE_SECONDS = 0.8
EVIDENCE_SCHEMA_VERSION = 2


def _stat_path_info(path_str: str) -> dict[str, int] | None:
    p = str(path_str or "").strip()
    if not p:
        return None
    try:
        st = Path(p).stat()
        return {
            "dev": int(st.st_dev),
            "ino": int(st.st_ino),
            "size": int(st.st_size),
            "mtime_ns": int(st.st_mtime_ns),
        }
    except OSError:
        return None
_SUB_EXTS = frozenset({".srt", ".ass", ".ssa", ".sup", ".vtt", ".sub", ".idx"})
_IMG_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
_ARTWORK_KEYS = ("poster", "fanart", "backdrop", "folder")
_TITLE_NOISE_RE = re.compile(
    r"(?:S\d{1,2}E\d{1,3}|(?:19|20)\d{2}|2160p|1080p|720p|4K|UHD|BluRay|WEB[- .]?DL|WEBRip|REMUX|H\.?26[45]|HEVC|x26[45]|HDR\d*|DV|DoVi|AAC|DDP|DTS|Atmos).*$",
    re.IGNORECASE,
)


def _normalize_title_key(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    cleaned = _TITLE_NOISE_RE.sub("", raw)
    cleaned = re.sub(r"[\[\]()（）【】._\-]+", " ", cleaned).strip()
    return re.sub(r"\s+", " ", cleaned).lower()


def _extract_years(text: str) -> set[str]:
    return set(re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", str(text or "")))


def _build_strm_index(strm_root: str) -> list[dict[str, Any]]:
    """一次性遍历本地 STRM 根目录构建轻量内存索引，避免 30 集剧集重复扫盘。"""
    sroot = Path(strm_root) if str(strm_root or "").strip() else None
    if not sroot or not sroot.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    try:
        for cand in sroot.rglob("*.strm"):
            if not _is_valid_strm(cand):
                continue
            parent = cand.parent
            grand = parent.parent if parent.parent != sroot else parent
            entries.append({
                "path": str(cand),
                "stem_low": cand.stem.lower(),
                "stem_norm": _normalize_title_key(cand.stem),
                "name_low": cand.name.lower(),
                "parent_low": str(parent).lower(),
                "parent_name_norm": _normalize_title_key(parent.name),
                "grand_low": str(grand).lower(),
                "grand_name_norm": _normalize_title_key(grand.name),
                "years": _extract_years(f"{grand.name} {parent.name} {cand.stem}"),
                "se": extract_season_episode(cand.name),
            })
    except OSError:
        pass
    return entries
_RATE_LIMIT_MARKERS = ("403", "429", "forbidden", "限流", "风控", "too many requests", "频繁", "access denied")
_YEAR_DIR_RE = re.compile(r"\(\d{4}\)|（\d{4}）|\b(?:19|20)\d{2}\b")
_SE_RE = re.compile(r"(?<![a-z0-9])S(\d{1,2})[ ._-]?E(\d{1,3})(?![0-9])", re.IGNORECASE)


def extract_season_episode(name: str) -> tuple[int, int] | None:
    m = _SE_RE.search(str(name or ""))
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _extract_file_se(file_row: dict[str, Any]) -> tuple[int, int] | None:
    """优先从本地源文件名与 file_key 提取本集 SxxExx，避免被污染的 cloud_path/strm_path 误导。"""
    for field in ("local_src_path", "file_key", "transfer_dest_path", "cloud_path"):
        val = str(file_row.get(field) or "").strip()
        if not val:
            continue
        se = extract_season_episode(PurePosixPath(val).name or val)
        if se is not None:
            return se
    return None


def _se_matches(candidate_path: str, expected_se: tuple[int, int] | None) -> bool:
    """当本文件带有 SxxExx 时，候选路径必须严格匹配同一季同一集，严禁跨集复用。"""
    if expected_se is None:
        return True
    cand = str(candidate_path or "").strip()
    if not cand:
        return False
    cand_se = extract_season_episode(PurePosixPath(cand).name or cand)
    return cand_se == expected_se


def _derive_cloud_path_from_strm(
    strm_path: str,
    library_roots: list[str],
    strm_root: str,
    *,
    suffix: str = ".mkv",
) -> str:
    sp = str(strm_path or "").strip()
    sroot = str(strm_root or "").strip().rstrip("/")
    if not sp or not sroot:
        return ""
    try:
        rel = Path(sp).relative_to(Path(sroot)).with_suffix(suffix or ".mkv").as_posix()
    except Exception:
        return ""
    lroot = str(library_roots[0]).strip().rstrip("/") if library_roots else ""
    return f"{lroot}/{rel}" if lroot else f"/{rel}"


def _is_valid_strm(path_str: str | Path) -> bool:
    p = Path(str(path_str or ""))
    if not str(path_str or "").strip() or not p.is_file():
        return False
    try:
        return p.stat().st_size > 0
    except OSError:
        return False


def _find_local_strm_for_file(
    store,
    task: dict[str, Any],
    file_row: dict[str, Any],
    *,
    library_roots: list[str],
    strm_root: str,
    strm_index: list[dict[str, Any]] | None = None,
    transfer_index: dict[str, Any] | None = None,
) -> str:
    """
    纯本地毫秒级匹配对应 .strm（零 115 API、兼容二级分类目录与洗版重命名差异）：
    1. 直接检查已有 strm_path / cloud_path 推导 / MP TransferHistory 整理目标；
    2. 查 core_library_ledger（按 tmdb_id+SxxExx、片名+SxxExx、原始文件名多路匹配）；
    3. 查本地 /网盘/STRM 目录内存索引（兼容电影片名目录任意有效 .strm 与剧集 SxxExx 匹配）。
    """
    local_src = str(file_row.get("local_src_path") or "").strip()
    tr_dest = str(file_row.get("transfer_dest_path") or "").strip()
    src_name = PurePosixPath(local_src).name if local_src else ""
    dest_name = PurePosixPath(tr_dest).name if tr_dest else ""
    cloud_path = str(file_row.get("cloud_path") or "").strip()
    se = _extract_file_se(file_row)
    is_tv = str(task.get("media_type") or "").lower() == "tv" or se is not None
    media_type = "tv" if is_tv else str(task.get("media_type") or "movie").lower()
    fname = (
        (dest_name if _se_matches(dest_name, se) else "")
        or src_name
        or (PurePosixPath(cloud_path).name if cloud_path and _se_matches(cloud_path, se) else "")
    )
    tmdb_id = str(task.get("tmdb_id") or "").strip()
    title = str(task.get("title") or "").strip()

    existing_strm = str(file_row.get("strm_path") or "").strip()
    if existing_strm and _is_valid_strm(existing_strm) and _se_matches(existing_strm, se):
        return existing_strm
    if cloud_path and strm_root and _se_matches(cloud_path, se):
        derived = derive_strm_path(cloud_path, library_roots, strm_root)
        if derived and _is_valid_strm(derived) and _se_matches(derived, se):
            return derived

    # 1. 尝试从本地 mp_observations 或 MP TransferHistory 补全整理后目标路径、中文片名与 TMDB ID
    candidate_titles: list[str] = []
    if title:
        candidate_titles.append(title)
    if tr_dest and strm_root and _se_matches(tr_dest, se):
        d_derived = derive_strm_path(tr_dest, library_roots, strm_root)
        if d_derived and _is_valid_strm(d_derived) and _se_matches(d_derived, se):
            return d_derived

    try:
        with store.read() as db:
            tr_row = None
            matched_by_src = False
            if local_src:
                tr_row = db.execute(
                    "SELECT dest, title, media_id, media_type FROM mp_observations WHERE kind='transfer' AND src=? ORDER BY first_observed DESC LIMIT 1",
                    (local_src,),
                ).fetchone()
                matched_by_src = tr_row is not None
            if tr_row is None and task.get("info_hash"):
                tr_row = db.execute(
                    "SELECT dest, title, media_id, media_type FROM mp_observations WHERE kind='transfer' AND info_hash=? ORDER BY first_observed DESC LIMIT 1",
                    (str(task.get("info_hash") or ""),),
                ).fetchone()
            if tr_row is not None:
                if tr_row["title"]:
                    candidate_titles.append(str(tr_row["title"]))
                if not tmdb_id and tr_row["media_id"]:
                    tmdb_id = str(tr_row["media_id"])
                # 多集剧集按 info_hash 回退时严禁跨集复用其他集的整理目标路径
                obs_dest = str(tr_row["dest"] or "")
                if obs_dest and strm_root and (matched_by_src or (not is_tv) or (se is not None and _se_matches(obs_dest, se))):
                    obs_strm = derive_strm_path(obs_dest, library_roots, strm_root)
                    if obs_strm and _is_valid_strm(obs_strm) and _se_matches(obs_strm, se):
                        return obs_strm
    except Exception:
        pass

    # 若注入或可加载 MP TransferHistory 索引，按源文件名反查中文片名与 tmdb_id
    if transfer_index is not None:
        by_src = transfer_index.get("by_src_name") or {}
        hit = by_src.get(src_name.lower()) or (by_src.get(dest_name.lower()) if _se_matches(dest_name, se) else None)
        if isinstance(hit, dict):
            if hit.get("title"):
                candidate_titles.append(str(hit["title"]))
            if not tmdb_id and hit.get("tmdbid"):
                tmdb_id = str(hit["tmdbid"])
            h_dest = str(hit.get("dest") or "")
            if h_dest and strm_root and _se_matches(h_dest, se):
                h_strm = derive_strm_path(h_dest, library_roots, strm_root)
                if h_strm and _is_valid_strm(h_strm) and _se_matches(h_strm, se):
                    return h_strm

    # 从文件名本身提取候选片名（如《逐玉》S01E07 / 支离破碎.2022）
    for raw_n in (src_name, dest_name, title):
        nk = _normalize_title_key(PurePosixPath(raw_n).stem if "." in raw_n else raw_n)
        if nk and nk not in [c.lower() for c in candidate_titles]:
            candidate_titles.append(nk)

    # 2. 查本地 core_library_ledger（按 tmdb_id / 片名 / 原始文件名多路匹配，剧集严格按季集隔离）
    try:
        with store.read() as db:
            has_ledger = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
            ).fetchone()
            if has_ledger:
                row = None
                if tmdb_id:
                    if is_tv:
                        if se is not None:
                            row = db.execute(
                                "SELECT strm_path, cloud_path FROM core_library_ledger WHERE media_type='tv' AND tmdb_id=? AND season=? AND episode=? ORDER BY updated_at DESC LIMIT 1",
                                (tmdb_id, se[0], se[1]),
                            ).fetchone()
                    else:
                        row = db.execute(
                            "SELECT strm_path, cloud_path FROM core_library_ledger WHERE media_type=? AND tmdb_id=? ORDER BY updated_at DESC LIMIT 1",
                            (media_type, tmdb_id),
                        ).fetchone()
                if row is None and src_name:
                    cand_row = db.execute(
                        "SELECT strm_path, cloud_path FROM core_library_ledger WHERE LOWER(original_name)=LOWER(?) ORDER BY updated_at DESC LIMIT 1",
                        (src_name,),
                    ).fetchone()
                    if cand_row is not None:
                        cand_sp = str(cand_row["strm_path"] or "") or derive_strm_path(str(cand_row["cloud_path"] or ""), library_roots, strm_root)
                        if _se_matches(cand_sp or str(cand_row["cloud_path"] or ""), se):
                            row = cand_row
                if row is None:
                    for ct in candidate_titles:
                        if not ct or len(ct) < 2:
                            continue
                        if is_tv:
                            if se is not None:
                                row = db.execute(
                                    "SELECT strm_path, cloud_path FROM core_library_ledger WHERE LOWER(title)=LOWER(?) AND season=? AND episode=? ORDER BY updated_at DESC LIMIT 1",
                                    (ct, se[0], se[1]),
                                ).fetchone()
                        else:
                            row = db.execute(
                                "SELECT strm_path, cloud_path FROM core_library_ledger WHERE LOWER(title)=LOWER(?) ORDER BY updated_at DESC LIMIT 1",
                                (ct,),
                            ).fetchone()
                        if row is not None:
                            break
                if row is not None:
                    sp = str(row["strm_path"] or "") or derive_strm_path(str(row["cloud_path"] or ""), library_roots, strm_root)
                    if sp and _is_valid_strm(sp) and _se_matches(sp, se):
                        return sp
    except Exception:
        pass

    # 3. 查本地 STRM 根目录内存索引（完整片名 + 年份 + 季集精确唯一匹配，杜绝短片名子串误匹配）
    entries = strm_index if strm_index is not None else _build_strm_index(strm_root)
    if not entries:
        return ""

    stem_low = PurePosixPath(fname).stem.lower() if fname else ""
    if stem_low:
        stem_hits = [e["path"] for e in entries if e["stem_low"] == stem_low and _se_matches(e["path"], se)]
        if len(stem_hits) == 1:
            return stem_hits[0]

    task_year = str(task.get("year") or "").strip()
    if not task_year:
        y_set = _extract_years(f"{title} {src_name} {dest_name}")
        if len(y_set) == 1:
            task_year = next(iter(y_set))

    norm_keys = list(dict.fromkeys(k for k in (_normalize_title_key(c) for c in candidate_titles) if len(k) >= 2))
    for nk in norm_keys:
        matched_paths: list[str] = []
        for e in entries:
            name_exact = (
                nk == e.get("parent_name_norm")
                or nk == e.get("grand_name_norm")
                or nk == e.get("stem_norm")
            )
            if not name_exact:
                continue
            cand_years = e.get("years") or set()
            if task_year and cand_years and task_year not in cand_years:
                continue
            if is_tv:
                if se is not None and e["se"] == se:
                    matched_paths.append(e["path"])
            else:
                matched_paths.append(e["path"])
        if len(matched_paths) == 1:
            return matched_paths[0]
    return ""


def verify_pipeline_file_local_fast(
    store,
    task: dict[str, Any],
    file_row: dict[str, Any],
    *,
    library_roots: list[str] | None = None,
    strm_root: str = "",
    strm_index: list[dict[str, Any]] | None = None,
    transfer_index: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    纯本地毫秒级核对（0 次 115 API 请求、不算 SHA1、不跑 ffprobe、兼容洗版换文件大小）：
    只要满足「P115StrmHelper 日志记录上传/秒传成功」或「本地 STRM 对应作品目录存在有效 .strm」即计为已就绪。
    """
    se = _extract_file_se(file_row)
    existing_cloud = str(file_row.get("cloud_path") or "").strip()
    existing_strm = str(file_row.get("strm_path") or "").strip()
    cloud_mismatched = bool(existing_cloud and not _se_matches(existing_cloud, se))
    strm_mismatched = bool(existing_strm and not _se_matches(existing_strm, se))

    upload_ok = str(file_row.get("upload_status") or "").upper() == "SUCCESS" and not cloud_mismatched
    matched_strm = _find_local_strm_for_file(
        store,
        task,
        file_row,
        library_roots=library_roots or [],
        strm_root=strm_root,
        strm_index=strm_index,
        transfer_index=transfer_index,
    )
    strm_ok = bool(matched_strm)
    ready = upload_ok or strm_ok
    reasons: list[str] = []
    if not ready:
        reasons.append("尚未检测到 115 上传成功记录或本地对应 .strm")

    src_suffix = PurePosixPath(str(file_row.get("local_src_path") or file_row.get("file_key") or "video.mkv")).suffix or ".mkv"
    resolved_cloud_path = "" if cloud_mismatched else existing_cloud
    if not resolved_cloud_path and matched_strm:
        resolved_cloud_path = _derive_cloud_path_from_strm(
            matched_strm, library_roots or [], strm_root, suffix=src_suffix,
        )
    resolved_strm = matched_strm or ("" if strm_mismatched else existing_strm)

    # P0-A：快检绝不可解除已有 identity_unconfirmed 拦截，也不可覆盖已保存的 confirmed_cloud_identity
    prev_det: dict[str, Any] = {}
    try:
        parsed_prev = json.loads(file_row.get("verify_detail_json") or "{}")
        if isinstance(parsed_prev, dict):
            prev_det = parsed_prev
    except Exception:
        prev_det = {}
    keep_unconfirmed = bool(
        prev_det.get("identity_unconfirmed")
        or prev_det.get("sha1_mode") == "identity_changed_unconfirmed"
    )
    keep_content_conflict = bool(
        prev_det.get("content_conflict")
        or prev_det.get("sha1_mode") == "content_conflict_unconfirmed"
    )
    keep_local_unconfirmed = bool(
        prev_det.get("local_identity_unconfirmed")
        or prev_det.get("sha1_mode") == "local_identity_changed_unconfirmed"
    )
    if keep_unconfirmed or keep_content_conflict or keep_local_unconfirmed:
        ready = False
        reasons = ["存在未解决的云端/本地身份或内容哈希冲突，本地快检不得解除拦截"]

    fast_detail: dict[str, Any] = {
        "mode": "local_fast",
        "upload_ok": upload_ok,
        "local_fast_ready": ready,
        # 纯本地快检未访问 115 API，严禁伪造云端存在/大小/SHA1 为 True；
        # 自动清理门禁必须要求真实云端核验证据或同季集洗版证据。
        "cloud_exists": False,
        "size_ok": False,
        "sha1_ok": False,
        "sha1_mode": (
            "content_conflict_unconfirmed" if keep_content_conflict
            else ("local_identity_changed_unconfirmed" if keep_local_unconfirmed
                  else ("identity_changed_unconfirmed" if keep_unconfirmed else "local_fast_unverified"))
        ),
        "sha1_note": (
            "存在未解决的身份或内容冲突，快检保持拦截"
            if (keep_unconfirmed or keep_content_conflict or keep_local_unconfirmed)
            else "纯本地毫秒级快检（零 115 请求，未核验云端大小与 SHA1；清理前需云端核验）"
        ),
        "identity_unconfirmed": keep_unconfirmed,
        "identity_changed": keep_unconfirmed,
        "content_conflict": keep_content_conflict,
        "content_conflict_reason": str(prev_det.get("content_conflict_reason") or ""),
        "local_identity_unconfirmed": keep_local_unconfirmed,
        "confirmed_cloud_identity": prev_det.get("confirmed_cloud_identity"),
        "confirmed_local_stat": prev_det.get("confirmed_local_stat") or prev_det.get("local_stat"),
        "strm": {
            "exists": strm_ok,
            "readable": strm_ok,
            "matches_cloud": strm_ok or upload_ok,
            "url": "",
            "reason": "ok" if strm_ok else ("已由上传日志确认就绪" if upload_ok else "未找到本地 .strm"),
        },
        "ffprobe": {"checked": False, "ok": True, "reason": "默认关闭画质抽检"},
        "metadata": check_companion_metadata(matched_strm) if matched_strm else {"nfo": False, "poster": False, "subtitles": [], "ok": True},
        "reasons": reasons,
    }

    return {
        "verify_status": "VERIFIED" if ready else "PENDING",
        "local_sha1": str(file_row.get("local_sha1") or ""),
        "cloud_path": resolved_cloud_path,
        "cloud_file_id": "" if cloud_mismatched else str(file_row.get("cloud_fileid") or ""),
        "cloud_pickcode": "" if cloud_mismatched else str(file_row.get("cloud_pickcode") or ""),
        "cloud_size": int(file_row.get("size") or 0) if cloud_mismatched else int(file_row.get("cloud_size") or file_row.get("size") or 0),
        "cloud_sha1": "" if cloud_mismatched else str(file_row.get("cloud_sha1") or ""),
        "strm_path": resolved_strm,
        "reasons": reasons,
        "detail": fast_detail,
    }


def _is_rate_limit_text(msg: str) -> bool:
    low = str(msg or "").lower()
    return any(m in low for m in _RATE_LIMIT_MARKERS)


def _derive_categories_from_cloud_path(cloud_path: str, library_roots: list[str], title: str = "") -> tuple[str, str]:
    """严格按真实目录层级推导 (top_category, category)，绝不把带年份的作品目录误当二级分类。"""
    cpath = str(cloud_path or "").strip()
    if not cpath:
        return "", ""
    rel = ""
    for lr in library_roots or []:
        root = str(lr or "").strip().rstrip("/")
        if root and (cpath == root or cpath.startswith(root + "/")):
            rel = cpath[len(root):].lstrip("/")
            break
    if not rel:
        rel = cpath.lstrip("/")
    parts = [p for p in PurePosixPath(rel).parts[:-1] if p and p != "/"]
    if not parts:
        return "", ""
    top_cat = parts[0]
    sub_cat = ""
    if len(parts) >= 3:
        candidate = parts[1]
        clean_title = str(title or "").strip().lower()
        if not _YEAR_DIR_RE.search(candidate) and (not clean_title or candidate.lower() != clean_title):
            sub_cat = candidate
    return top_cat, sub_cat


def compute_file_sha1(path: str | Path, *, chunk_size: int = SHA1_CHUNK_BYTES) -> str | None:
    """分块计算本地文件 SHA1（小写 40 位十六进制），避免大文件占用过多内存。"""
    p = Path(str(path or ""))
    if not str(path or "").strip() or not p.is_file():
        return None
    digest = hashlib.sha1()
    try:
        with p.open("rb") as fh:
            while True:
                buf = fh.read(chunk_size)
                if not buf:
                    break
                digest.update(buf)
        return digest.hexdigest().lower()
    except OSError:
        return None


def derive_strm_path(cloud_path: str, library_roots: list[str], strm_root: str) -> str:
    """按 115 资源库根目录与本地 STRM 输出目录映射推导出对应的 .strm 路径。"""
    cpath = str(cloud_path or "").strip()
    sroot = str(strm_root or "").strip().rstrip("/")
    if not cpath or not sroot:
        return ""
    for lroot in library_roots or []:
        lr = str(lroot or "").strip().rstrip("/")
        if lr and (cpath == lr or cpath.startswith(lr + "/")):
            rel = cpath[len(lr):].lstrip("/")
            rel_posix = PurePosixPath(rel).with_suffix(".strm")
            return f"{sroot}/{rel_posix.as_posix()}"
    return ""


def verify_strm_file(
    strm_path: str | Path,
    *,
    expected_pickcode: str = "",
    expected_cloud_path: str = "",
    cloud_unavailable: bool = False,
) -> dict[str, Any]:
    """核验本地 .strm 文件存在、非空且指向预期 115 云端对象。"""
    sp = Path(str(strm_path or ""))
    if not str(strm_path or "").strip() or not sp.is_file():
        return {"exists": False, "readable": False, "matches_cloud": False, "url": "", "reason": "STRM 文件不存在"}
    try:
        raw = sp.read_bytes()[:4096]
        text = raw.decode("utf-8", errors="replace").strip()
    except OSError as exc:
        return {"exists": True, "readable": False, "matches_cloud": False, "url": "", "reason": f"STRM 不可读: {exc}"}
    if not text:
        return {"exists": True, "readable": False, "matches_cloud": False, "url": "", "reason": "STRM 内容为空"}

    first_line = text.splitlines()[0].strip()
    has_pickcode_url = False
    try:
        qs_check = parse_qs(urlsplit(first_line).query)
        has_pickcode_url = bool(qs_check.get("pickcode") or qs_check.get("pick_code"))
    except Exception:
        has_pickcode_url = False

    matches = False
    pending_cloud = False
    reason = "ok"
    if expected_pickcode:
        exp_pc = str(expected_pickcode).strip().lower()
        try:
            parsed_u = urlsplit(first_line)
            qs = parse_qs(parsed_u.query)
            pc_vals = [v.strip().lower() for v in (qs.get("pickcode") or qs.get("pick_code") or []) if v.strip()]
            if pc_vals:
                matches = any(v == exp_pc for v in pc_vals)
            else:
                # 非 query pickcode 格式（如路径段），仅允许整段精确匹配，严禁 pc88 子串误配 pc888
                segs = [seg.strip().lower() for seg in parsed_u.path.split("/") if seg.strip()]
                matches = exp_pc in segs
            if not matches:
                reason = f"STRM pickcode 与云端不一致 (预期 {expected_pickcode})"
        except Exception:
            reason = "STRM URL 解析失败且未匹配 pickcode"
    elif cloud_unavailable and (has_pickcode_url or first_line.startswith(("http://", "https://", "/"))):
        # 云端查询暂时不可用导致缺少预期 pickcode：不误报「STRM 路径与预期云端文件不匹配」，标为待云端恢复重试
        pending_cloud = True
        reason = "115 云端暂不可用，待云端恢复后核对 STRM pickcode"
    elif expected_cloud_path:
        fname = PurePosixPath(expected_cloud_path).name
        if expected_cloud_path in first_line or (fname and fname in first_line):
            matches = True
        elif has_pickcode_url:
            reason = "缺少预期云端 pickcode，无法确认 STRM 跳转链接指向预期云端文件"
        else:
            reason = "STRM 路径与预期云端文件不匹配"
    else:
        matches = first_line.startswith(("http://", "https://", "/"))
        if not matches:
            reason = "STRM 内容不是有效路径或链接"

    return {
        "exists": True,
        "readable": True,
        "matches_cloud": matches,
        "pending_cloud": pending_cloud,
        "url": first_line,
        "reason": reason if not matches else "ok",
    }


def check_companion_metadata(strm_path: str | Path) -> dict[str, Any]:
    """核查 .strm 所在目录是否存在任意 .nfo 及 poster/fanart/backdrop 海报（兼容洗版后新文件名）。"""
    sp = Path(str(strm_path or ""))
    if not str(strm_path or "").strip() or not sp.parent.is_dir():
        return {"nfo": False, "poster": False, "subtitles": [], "ok": False}
    parent = sp.parent
    dirs_to_check = [parent]
    # 剧集 Season X 子目录允许向上查一层剧集根目录的 tvshow.nfo / poster.jpg
    if re.match(r"^(?:season|第)\s*\d+", parent.name, re.IGNORECASE) and parent.parent.is_dir():
        dirs_to_check.append(parent.parent)

    nfo = False
    poster = False
    subs: list[str] = []
    for d in dirs_to_check:
        try:
            for child in d.iterdir():
                if not child.is_file():
                    continue
                suf = child.suffix.lower()
                low_name = child.name.lower()
                if suf == ".nfo":
                    nfo = True
                elif suf in _IMG_EXTS and any(k in low_name for k in _ARTWORK_KEYS):
                    poster = True
                elif suf in _SUB_EXTS and len(subs) < 10:
                    subs.append(child.name)
        except OSError:
            continue
    return {
        "nfo": nfo,
        "poster": poster,
        "subtitles": subs[:10],
        "ok": bool(nfo and poster),
    }


def _default_cloud_lookup(
    store,
    cloud_path: str,
    *,
    storage_id: str = "",
    cloud_cache: dict[str, dict[str, Any]] | None = None,
    allow_local_index: bool = False,
) -> dict[str, Any] | None:
    """strict 云端核验优先查同批次远端缓存，再直接调 MP StorageChain 实时只读查询（受全局 115 限流器保护）；
    严禁把本地历史账本（core_library_ledger）或旧索引当成远端实锤确认，彻底杜绝本地快检污染 strict 核验。
    """
    cpath = str(cloud_path or "").strip()
    if not cpath:
        return None
    if cloud_cache is not None and cpath in cloud_cache:
        cached = dict(cloud_cache[cpath])
        cached["_from_cache"] = True
        return cached
    if allow_local_index:
        try:
            with store.read() as db:
                lrow = db.execute(
                    """
                    SELECT object_id, cloud_path, size, sha1, pickcode
                    FROM core_library_ledger
                    WHERE cloud_path=?
                    ORDER BY updated_at DESC LIMIT 1
                    """,
                    (cpath,),
                ).fetchone()
                if lrow and int(lrow["size"] or 0) > 0:
                    info = {
                        "exists": True,
                        "file_id": str(lrow["object_id"] or ""),
                        "pickcode": str(lrow["pickcode"] or ""),
                        "size": int(lrow["size"] or 0),
                        "sha1": str(lrow["sha1"] or "").lower(),
                        "path": str(lrow["cloud_path"] or cpath),
                        "_from_cache": True,
                    }
                    if cloud_cache is not None:
                        cloud_cache[cpath] = info
                    return info
        except Exception:
            pass

    # 2. 回退 MP StorageChain 实时只读查询（受全局 115 限流器保护；严格对齐 core_ledger：get_file_item_strict 异常时回退 get_file_item，再回退父目录 list_files 缓存）
    try:
        sid = core_ledger._resolve_u115_storage_id(storage_id) if storage_id else ""
        if not sid:
            storages = configured_storages()
            sid = str(storages[0]["id"]) if storages else "u115"
        from app.chain.storage import StorageChain  # type: ignore

        sc = StorageChain()
        item = None
        last_exc: Exception | None = None
        # 2a. 先查进程内父目录列举缓存（同季多集 0 额外 115 请求）
        parent_str = str(PurePosixPath(cpath).parent)
        dir_cache_key = f"__dir__:{sid}:{parent_str}"
        if cloud_cache is not None and dir_cache_key in cloud_cache:
            dir_entries = cloud_cache[dir_cache_key]
            if isinstance(dir_entries, dict):
                hit = dir_entries.get(PurePosixPath(cpath).name)
                if hit is not None:
                    out = dict(hit)
                    out["_from_cache"] = True
                    return out

        core_executor.GLOBAL_115_RATE_LIMITER.pace()
        if hasattr(sc, "get_file_item_strict"):
            try:
                item = sc.get_file_item_strict(sid, Path(cpath))
            except Exception as exc:
                if _is_rate_limit_text(str(exc)):
                    raise RuntimeError(f"115 触发风控/限流已熔断: {exc}") from exc
                last_exc = exc
                item = None
        if item is None and hasattr(sc, "get_file_item"):
            try:
                item = sc.get_file_item(sid, Path(cpath))
            except Exception as exc:
                if _is_rate_limit_text(str(exc)):
                    raise RuntimeError(f"115 触发风控/限流已熔断: {exc}") from exc
                last_exc = exc
                item = None

        # 2b. 若单路径直查失败或返回 None，尝试列举父目录（同季多集顺带缓存全部剧集）
        if item is None and hasattr(sc, "list_files") and parent_str not in ("", "."):
            try:
                parent_item = None
                if hasattr(sc, "get_file_item"):
                    parent_item = sc.get_file_item(sid, Path(parent_str))
                if parent_item is not None:
                    core_executor.GLOBAL_115_RATE_LIMITER.pace()
                    children = sc.list_files(parent_item, recursion=False) or []
                    dir_map: dict[str, dict[str, Any]] = {}
                    target_name = PurePosixPath(cpath).name
                    for ch in children:
                        ch_name = str(getattr(ch, "name", "") or PurePosixPath(str(getattr(ch, "path", "") or "")).name)
                        if not ch_name:
                            continue
                        ch_info = {
                            "exists": True,
                            "file_id": str(getattr(ch, "fileid", "") or ""),
                            "pickcode": str(getattr(ch, "pickcode", "") or ""),
                            "size": int(getattr(ch, "size", 0) or 0),
                            "sha1": str(getattr(ch, "sha1", "") or "").lower(),
                            "path": str(getattr(ch, "path", f"{parent_str.rstrip('/')}/{ch_name}") or cpath),
                            "_from_cache": False,
                        }
                        dir_map[ch_name] = ch_info
                        if cloud_cache is not None:
                            cloud_cache[ch_info["path"]] = ch_info
                    if cloud_cache is not None:
                        cloud_cache[dir_cache_key] = dir_map
                    if target_name in dir_map:
                        return dict(dir_map[target_name])
                    info = {"exists": False, "file_id": "", "pickcode": "", "size": 0, "sha1": "", "path": cpath, "_from_cache": False}
                    if cloud_cache is not None:
                        cloud_cache[cpath] = info
                    return info
            except Exception as exc:
                if _is_rate_limit_text(str(exc)):
                    raise RuntimeError(f"115 触发风控/限流已熔断: {exc}") from exc
                last_exc = exc

        if item is None:
            if last_exc is not None:
                logger.warning("PT115 _default_cloud_lookup(%s) 暂不可用: %s: %s", cpath, type(last_exc).__name__, last_exc)
                return None
            info = {"exists": False, "file_id": "", "pickcode": "", "size": 0, "sha1": "", "path": cpath, "_from_cache": False}
            if cloud_cache is not None:
                cloud_cache[cpath] = info
            return info
        info = {
            "exists": True,
            "file_id": str(getattr(item, "fileid", "") or ""),
            "pickcode": str(getattr(item, "pickcode", "") or ""),
            "size": int(getattr(item, "size", 0) or 0),
            "sha1": str(getattr(item, "sha1", "") or "").lower(),
            "path": str(getattr(item, "path", cpath) or cpath),
            "_from_cache": False,
        }
        if cloud_cache is not None:
            cloud_cache[cpath] = info
        return info
    except RuntimeError:
        raise
    except Exception as exc:
        if _is_rate_limit_text(str(exc)):
            raise RuntimeError(f"115 触发风控/限流已熔断: {exc}") from exc
        logger.warning("PT115 _default_cloud_lookup(%s) 异常: %s: %s", cpath, type(exc).__name__, exc)
        return None


def _default_ffprobe_runner(url: str, *, fallback_302_url: str = "") -> dict[str, Any]:
    headers = {"User-Agent": core_probe.DEFAULT_PROBE_USER_AGENT}
    candidates = [u for u in (url, fallback_302_url) if u]
    last_err = ""
    for target in candidates:
        try:
            raw = core_probe.run_ffprobe_on_url(target, headers=headers)
            parsed = core_probe.parse_ffprobe_json(raw)
            if parsed.get("resolution") or parsed.get("video_codec"):
                return {"ok": True, "parsed": parsed}
            last_err = "ffprobe 未解析出视频流"
        except Exception as exc:
            last_err = str(exc)
            if _is_rate_limit_text(last_err):
                raise RuntimeError(f"115 直链探测触发风控/限流已熔断: {last_err}") from exc
    return {"ok": False, "parsed": {}, "reason": last_err or "ffprobe 探测失败"}


def verify_pipeline_file(
    store,
    file_row: dict[str, Any],
    *,
    library_roots: list[str] | None = None,
    strm_root: str = "",
    storage_id: str = "",
    p115_helper_url: str = "",
    strm_url_format: str = "pickcode",
    cloud_lookup: Callable[[str], dict[str, Any] | None] | None = None,
    cloud_cache: dict[str, dict[str, Any]] | None = None,
    ffprobe_runner: Callable[[str], dict[str, Any]] | None = None,
    enable_ffprobe: bool = True,
    force_reverify: bool = False,
    confirm_identity: bool = False,
) -> dict[str, Any]:
    """对单个视频文件执行完整校验：先查 115 云端存在/大小/SHA1，仅当云端返回 SHA1 且本地未缓存时才算本地 SHA1，再验 STRM / ffprobe / 元数据。"""
    local_dest = str(file_row.get("transfer_dest_path") or "").strip()
    local_src = str(file_row.get("local_src_path") or "").strip()
    src_stat = _stat_path_info(local_src)
    dest_stat = _stat_path_info(local_dest) if (local_dest and local_dest != local_src) else None
    local_stat = src_stat or dest_stat
    local_path = local_src if src_stat is not None else (local_dest if dest_stat is not None else (local_dest or local_src))

    stored_size = int(file_row.get("size") or 0)
    actual_local_size = int(local_stat["size"]) if local_stat is not None else 0
    expected_size = stored_size if stored_size > 0 else actual_local_size
    local_size_conflict = bool(actual_local_size > 0 and stored_size > 0 and actual_local_size != stored_size)

    cloud_path = str(file_row.get("cloud_path") or "").strip()
    cloud_info: dict[str, Any] | None = None
    remote_io_used = False
    if cloud_path:
        if cloud_lookup is not None:
            if cloud_cache is not None and cloud_path in cloud_cache:
                cloud_info = cloud_cache[cloud_path]
            else:
                cloud_info = cloud_lookup(cloud_path)
                remote_io_used = True
                if cloud_cache is not None and isinstance(cloud_info, dict):
                    cloud_cache[cloud_path] = cloud_info
        else:
            cloud_info = _default_cloud_lookup(store, cloud_path, storage_id=storage_id, cloud_cache=cloud_cache)
            remote_io_used = bool(cloud_info is not None and not cloud_info.get("_from_cache"))

    # 严禁使用历史 core_library_ledger 或旧行字段覆盖本次远端查询结果（R02/R03/R16/T03/T25 止血）
    cloud_exists = bool(cloud_info and cloud_info.get("exists"))
    cloud_file_id = str((cloud_info or {}).get("file_id") or "").strip()
    cloud_pickcode = str((cloud_info or {}).get("pickcode") or "").strip()
    cloud_size = int((cloud_info or {}).get("size") or 0)
    cloud_sha1 = str((cloud_info or {}).get("sha1") or "").strip().lower()

    prev_detail: dict[str, Any] = {}
    try:
        parsed_prev = json.loads(file_row.get("verify_detail_json") or "{}")
        if isinstance(parsed_prev, dict):
            prev_detail = parsed_prev
    except Exception:
        prev_detail = {}

    # P0-A：把「上次确认的对象基准」与「本次观测到的对象」严格分离，防止重复核验自动解除拦截
    prev_confirmed = prev_detail.get("confirmed_cloud_identity") if isinstance(prev_detail.get("confirmed_cloud_identity"), dict) else None
    base_fid = str((prev_confirmed or {}).get("file_id") or file_row.get("cloud_fileid") or file_row.get("cloud_file_id") or "").strip()
    base_pc = str((prev_confirmed or {}).get("pickcode") or file_row.get("cloud_pickcode") or "").strip()
    base_csize = int((prev_confirmed or {}).get("size") or file_row.get("cloud_size") or 0)
    prev_unconfirmed = bool(
        prev_detail.get("identity_unconfirmed")
        or prev_detail.get("sha1_mode") == "identity_changed_unconfirmed"
    )
    observed_identity = {
        "file_id": cloud_file_id,
        "pickcode": cloud_pickcode,
        "size": cloud_size,
    }
    raw_identity_changed = bool(
        cloud_exists and (
            (base_fid and cloud_file_id and base_fid != cloud_file_id)
            or (base_pc and cloud_pickcode and base_pc != cloud_pickcode)
            or (base_csize > 0 and cloud_size > 0 and base_csize != cloud_size)
        )
    )
    cloud_identity_changed = (not confirm_identity) and (prev_unconfirmed or raw_identity_changed)

    prev_confirmed_local = (
        prev_detail.get("confirmed_local_stat")
        if isinstance(prev_detail.get("confirmed_local_stat"), dict)
        else (prev_detail.get("local_stat") if isinstance(prev_detail.get("local_stat"), dict) else None)
    )
    prev_confirmed_dest = (
        prev_detail.get("confirmed_dest_stat")
        if isinstance(prev_detail.get("confirmed_dest_stat"), dict)
        else (prev_detail.get("dest_stat") if isinstance(prev_detail.get("dest_stat"), dict) else None)
    )
    prev_content_conflict = bool(
        prev_detail.get("content_conflict")
        or prev_detail.get("sha1_mode") == "content_conflict_unconfirmed"
    )
    prev_content_conflict_reason = str(prev_detail.get("content_conflict_reason") or "").strip()
    prev_local_unconfirmed = bool(
        prev_detail.get("local_identity_unconfirmed")
        or prev_detail.get("sha1_mode") == "local_identity_changed_unconfirmed"
    )

    # B (F05/F06/F16)：区分「上次确认的本地文件」与「本次观察到的本地文件」；
    # 源路径消失但整理路径仍指向同一 (dev, ino) 原硬链时不误拦；新 inode 等长文件不得自动建立新基准
    raw_local_identity_changed = False
    if prev_confirmed_local is not None:
        if src_stat is not None:
            raw_local_identity_changed = (src_stat != prev_confirmed_local)
        elif dest_stat is not None:
            same_hardlink_inode = (
                int(dest_stat["dev"]) == int(prev_confirmed_local.get("dev", -1))
                and int(dest_stat["ino"]) == int(prev_confirmed_local.get("ino", -1))
                and int(dest_stat["size"]) == int(prev_confirmed_local.get("size", -1))
            )
            same_dest_stat = (prev_confirmed_dest is not None and dest_stat == prev_confirmed_dest)
            raw_local_identity_changed = not (same_hardlink_inode or same_dest_stat)

    local_identity_changed = bool(
        (local_stat is not None and prev_confirmed_local is None)
        or raw_local_identity_changed
    )
    local_identity_suspicious = (not confirm_identity) and (prev_local_unconfirmed or raw_local_identity_changed)

    local_sha1 = "" if (force_reverify or local_identity_changed or cloud_identity_changed or prev_content_conflict) else str(file_row.get("local_sha1") or "").strip().lower()
    if not local_sha1 and local_path and cloud_exists and cloud_sha1:
        local_sha1 = compute_file_sha1(local_path) or ""

    # P0-B：大小比对必须同时与本地实际文件大小及数据库记录大小一致
    size_ok = bool(
        cloud_exists
        and not local_size_conflict
        and expected_size > 0
        and cloud_size == expected_size
        and (actual_local_size <= 0 or cloud_size == actual_local_size)
    )

    strm_path = str(file_row.get("strm_path") or "").strip()
    strm_healed = False
    # 三级 STRM 路径自愈：解决 upload_status=SUCCESS 但 strm_path 为空或 P115StrmHelper 漏生 .strm 导致核验卡死
    if (not strm_path or not Path(strm_path).is_file()) and cloud_exists:
        # 一级：按 cloud_path / pickcode 反查 core_library_ledger 已记录的本地 .strm
        try:
            with store.read() as db:
                has_ledger = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
                ).fetchone()
                if has_ledger:
                    lrow = None
                    if cloud_path:
                        lrow = db.execute(
                            "SELECT strm_path FROM core_library_ledger WHERE cloud_path=? AND strm_path<>'' ORDER BY updated_at DESC LIMIT 1",
                            (cloud_path,),
                        ).fetchone()
                    if lrow is None and cloud_pickcode:
                        lrow = db.execute(
                            "SELECT strm_path FROM core_library_ledger WHERE pickcode=? AND strm_path<>'' ORDER BY updated_at DESC LIMIT 1",
                            (cloud_pickcode,),
                        ).fetchone()
                    if lrow is not None and str(lrow["strm_path"] or "").strip():
                        cand = str(lrow["strm_path"]).strip()
                        if Path(cand).is_file():
                            strm_path = cand
        except Exception:
            pass
    # 二级：根据 cloud_path + library_roots + strm_root 推导规范本地 .strm 路径
    if not strm_path and cloud_path and strm_root:
        strm_path = derive_strm_path(cloud_path, library_roots or [], strm_root)
    # 三级：若 115 云端对象与大小均已实锤确认、具备有效 pickcode 与 STRM 源站配置，但本地 .strm 仍不存在，
    # 自动补生兼容 P115StrmHelper 格式的 .strm 文件，避免因 P115StrmHelper 漏生导致任务永久停滞。
    if (
        cloud_exists
        and size_ok
        and cloud_pickcode
        and strm_path
        and strm_root
        and p115_helper_url
        and not Path(strm_path).is_file()
    ):
        try:
            strm_url = core_executor.build_p115_strm_url(
                p115_helper_url,
                cloud_pickcode,
                PurePosixPath(cloud_path or strm_path).name,
                url_format=strm_url_format or "pickcode",
            )
            core_executor.write_local_strm(strm_path, strm_root, strm_url)
            strm_healed = True
        except Exception as exc:
            logger.warning("PT115 自动补生本地 STRM 失败(%s): %s", strm_path, exc)

    strm_res = verify_strm_file(
        strm_path,
        expected_pickcode=cloud_pickcode,
        expected_cloud_path=cloud_path,
        cloud_unavailable=(cloud_info is None),
    ) if strm_path else {"exists": False, "readable": False, "matches_cloud": False, "url": "", "reason": "未配置或未定位到 STRM 路径"}
    if strm_healed and isinstance(strm_res, dict):
        strm_res = {**strm_res, "healed": True}

    # 务实强证据标准（R13 + R02/R03/R16）：
    # 1) 有云端 SHA1 时必须与本地 SHA1 严格一致（strict_sha1）；
    # 2) MP FileItem 不返回 SHA1 时，若云端存在 + 精确大小一致 + 具备非空 pickcode 且本地 STRM 精确匹配该 pickcode
    #    且云端对象身份未发生替换，则作为 pickcode_size 强证据放行；
    # 3) 若云端对象身份发生变化（file_id/pickcode 变了）且无新 SHA1，作废旧证据并单列 identity_changed_unconfirmed（待确认）不放行；
    # 4) 缺 pickcode 或 STRM 未匹配且无 SHA1 时单列 size_only_unconfirmed（待确认）。
    strm_pickcode_verified = bool(
        cloud_pickcode and strm_res.get("exists") and strm_res.get("readable") and strm_res.get("matches_cloud")
    )
    sha1_compared = bool(cloud_exists and cloud_sha1 and local_sha1)
    identity_unconfirmed = False
    content_conflict = False
    content_conflict_reason = prev_content_conflict_reason
    local_identity_unconfirmed = False
    confirmed_identity: dict[str, Any] | None = prev_confirmed or (
        {"file_id": base_fid, "pickcode": base_pc, "size": base_csize}
        if (base_fid or base_pc or base_csize > 0)
        else None
    )
    confirmed_local_stat: dict[str, int] | None = prev_confirmed_local
    confirmed_dest_stat: dict[str, int] | None = prev_confirmed_dest
    if cloud_exists and cloud_sha1:
        sha1_ok = bool(sha1_compared and local_sha1 == cloud_sha1)
        evidence_ok = sha1_ok
        sha1_mode = "strict_sha1"
        evidence_type = "strict_sha1" if sha1_ok else "unconfirmed"
        sha1_note = "云端与本地 SHA1 一致" if sha1_ok else ("本地 SHA1 不可用" if not local_sha1 else "SHA1 校验不匹配")
        if sha1_ok:
            identity_unconfirmed = False
            cloud_identity_changed = False
            content_conflict = False
            content_conflict_reason = ""
            local_identity_unconfirmed = False
            confirmed_identity = observed_identity
            confirmed_local_stat = local_stat
            confirmed_dest_stat = dest_stat
        else:
            if sha1_compared and local_sha1 != cloud_sha1:
                content_conflict = True
                content_conflict_reason = "云端与本地 SHA1 校验不匹配（已持久化内容冲突，禁止降级放行）"
            if cloud_identity_changed:
                identity_unconfirmed = True
            if local_identity_suspicious:
                local_identity_unconfirmed = True
    elif cloud_exists and size_ok and prev_content_conflict and not confirm_identity:
        # A (F11/F15)：已确认过哈希冲突，后续无 SHA1 响应绝不可降级为 pickcode_size 放行
        sha1_ok = False
        evidence_ok = False
        content_conflict = True
        sha1_mode = "content_conflict_unconfirmed"
        evidence_type = "unconfirmed"
        sha1_note = content_conflict_reason or "历史已检出 SHA1 内容冲突，后续无指纹响应禁止降级放行"
    elif cloud_exists and size_ok and cloud_identity_changed:
        sha1_ok = False
        evidence_ok = False
        identity_unconfirmed = True
        sha1_mode = "identity_changed_unconfirmed"
        evidence_type = "unconfirmed"
        sha1_note = "云端对象身份（file_id/pickcode）已变化且无新 SHA1，已持续拦截待人工确认"
    elif cloud_exists and size_ok and local_identity_suspicious:
        # B (F05/F06/F16)：本地文件 inode/mtime 变化且无新 SHA1，保留原 confirmed_local_stat 不得重建新基准
        sha1_ok = False
        evidence_ok = False
        local_identity_unconfirmed = True
        sha1_mode = "local_identity_changed_unconfirmed"
        evidence_type = "unconfirmed"
        sha1_note = "本地文件身份（inode/mtime）已变化且无新 SHA1 证明，禁止自动建立新基准"
    elif cloud_exists and size_ok and strm_pickcode_verified:
        # S13：未进行 SHA1 比较时严禁将 sha1_ok 置真，由 evidence_ok + evidence_type='pickcode_size' 独立表达
        sha1_ok = False
        evidence_ok = True
        sha1_mode = "pickcode_size"
        evidence_type = "pickcode_size"
        sha1_note = "云端存在 + 精确大小一致 + STRM pickcode 精确匹配（未比较 SHA1）"
        confirmed_identity = observed_identity
        if confirmed_local_stat is None or confirm_identity or not raw_local_identity_changed:
            confirmed_local_stat = local_stat
            confirmed_dest_stat = dest_stat
    elif cloud_exists and size_ok:
        sha1_ok = False
        evidence_ok = False
        sha1_mode = "size_only_unconfirmed"
        evidence_type = "unconfirmed"
        sha1_note = "云端未返回 SHA1 且缺少可验证 pickcode+STRM 绑定，仅大小一致（待确认）"
    else:
        sha1_ok = False
        evidence_ok = False
        if prev_unconfirmed:
            identity_unconfirmed = True
        if prev_content_conflict:
            content_conflict = True
        if prev_local_unconfirmed:
            local_identity_unconfirmed = True
        sha1_mode = "unavailable"
        evidence_type = "unconfirmed"
        sha1_note = "云端文件不存在或大小不一致"

    meta_res = check_companion_metadata(strm_path) if strm_path else {"nfo": False, "poster": False, "subtitles": [], "ok": False}

    ffprobe_res: dict[str, Any] = {"checked": False, "ok": False, "reason": "未执行"}
    if not enable_ffprobe:
        ffprobe_res = {"checked": False, "ok": False, "skipped": True, "reason": "已跳过 ffprobe 抽检"}
    elif strm_res.get("readable") and strm_res.get("url"):
        fallback_302 = ""
        if cloud_pickcode and p115_helper_url:
            try:
                fallback_302 = core_executor.build_p115_strm_url(p115_helper_url, cloud_pickcode, PurePosixPath(cloud_path or "video.mkv").name)
            except Exception:
                fallback_302 = ""
        try:
            if ffprobe_runner is not None:
                probe_out = ffprobe_runner(strm_res["url"])
            else:
                probe_out = _default_ffprobe_runner(strm_res["url"], fallback_302_url=fallback_302)
            ffprobe_res = {
                "checked": True,
                "ok": bool(probe_out.get("ok")),
                "parsed": probe_out.get("parsed") or {},
                "reason": "ok" if probe_out.get("ok") else str(probe_out.get("reason") or "媒体流探测未通过"),
            }
            if not ffprobe_res["ok"] and _is_rate_limit_text(ffprobe_res["reason"]):
                raise RuntimeError(f"115 直链探测触发风控/限流已熔断: {ffprobe_res['reason']}")
        except RuntimeError:
            raise
        except Exception as exc:
            if _is_rate_limit_text(str(exc)):
                raise RuntimeError(f"115 直链探测触发风控/限流已熔断: {exc}") from exc
            ffprobe_res = {"checked": True, "ok": False, "reason": f"ffprobe 探测异常: {exc}"}
    else:
        ffprobe_res = {"checked": False, "ok": False, "reason": "STRM 不可读，无法执行 ffprobe"}

    reasons: list[str] = []
    if local_size_conflict:
        reasons.append(f"本地文件实际大小({actual_local_size})与记录大小({stored_size})冲突")
    if not cloud_path:
        reasons.append("缺少 115 云端目标路径")
    elif cloud_info is None:
        reasons.append("115 云端查询暂不可用")
    elif not cloud_exists:
        reasons.append("115 云端文件不存在")
    else:
        if not size_ok and not local_size_conflict:
            reasons.append(f"文件大小不一致(本地 {actual_local_size or expected_size} vs 云端 {cloud_size})")
        if cloud_sha1:
            if not local_sha1:
                reasons.append("本地 SHA1 不可用")
            elif not sha1_ok:
                reasons.append("SHA1 校验不匹配")
        elif size_ok and not evidence_ok:
            reasons.append(sha1_note)
    if not strm_res.get("exists"):
        reasons.append(strm_res.get("reason") or "STRM 不存在")
    elif not strm_res.get("matches_cloud") and not strm_res.get("pending_cloud"):
        reasons.append(strm_res.get("reason") or "STRM 与云端对象不匹配")
    if enable_ffprobe and not ffprobe_res.get("ok"):
        reasons.append(ffprobe_res.get("reason") or "ffprobe 探测未通过")

    if not reasons:
        verify_status = "VERIFIED"
    elif cloud_info is None and not local_size_conflict:
        # 115 云端查询暂时不可用属于可恢复临时状态，严禁直接判终态 FAILED，保持 PENDING 待后台自动重试
        verify_status = "PENDING"
    elif (
        local_size_conflict
        or content_conflict
        or (cloud_info is not None and not cloud_exists)
        or (cloud_exists and expected_size > 0 and cloud_size > 0 and cloud_size != expected_size)
        or (cloud_exists and actual_local_size > 0 and cloud_size > 0 and cloud_size != actual_local_size)
        or (local_sha1 and cloud_sha1 and local_sha1 != cloud_sha1)
        or (strm_res.get("exists") and not strm_res.get("matches_cloud") and not strm_res.get("pending_cloud"))
        or (ffprobe_res.get("checked") and not ffprobe_res.get("ok"))
    ):
        verify_status = "FAILED"
    else:
        verify_status = "PENDING"

    return {
        "verify_status": verify_status,
        "local_sha1": local_sha1,
        "cloud_file_id": cloud_file_id,
        "cloud_pickcode": cloud_pickcode,
        "cloud_size": cloud_size,
        "cloud_sha1": cloud_sha1,
        "strm_path": strm_path,
        "reasons": reasons,
        "remote_io_used": remote_io_used or bool(enable_ffprobe and ffprobe_res.get("checked")),
        "detail": {
            "evidence_version": EVIDENCE_SCHEMA_VERSION,
            "evidence_source": "remote_strict",
            "cloud_exists": cloud_exists,
            "size_ok": size_ok,
            "local_size_conflict": local_size_conflict,
            "sha1_compared": sha1_compared,
            "sha1_ok": sha1_ok,
            "evidence_ok": evidence_ok,
            "sha1_mode": sha1_mode,
            "evidence_type": evidence_type,
            "sha1_note": sha1_note,
            "identity_changed": cloud_identity_changed,
            "identity_unconfirmed": identity_unconfirmed,
            "content_conflict": content_conflict,
            "content_conflict_reason": content_conflict_reason,
            "local_identity_unconfirmed": local_identity_unconfirmed,
            "confirmed_cloud_identity": confirmed_identity,
            "observed_cloud_identity": observed_identity,
            "confirmed_local_stat": confirmed_local_stat,
            "confirmed_dest_stat": confirmed_dest_stat,
            "observed_local_stat": local_stat,
            "local_stat": confirmed_local_stat if local_identity_unconfirmed else local_stat,
            "src_stat": confirmed_local_stat if local_identity_unconfirmed else src_stat,
            "dest_stat": confirmed_dest_stat if local_identity_unconfirmed else dest_stat,
            "strm": strm_res,
            "ffprobe": ffprobe_res,
            "metadata": meta_res,
            "reasons": reasons,
        },
    }


def _sync_verified_task_to_ledger(
    store,
    task: dict[str, Any],
    verified_files: list[dict[str, Any]],
    *,
    now: int,
) -> int:
    """校验通过后自动写入 core_library_ledger，完整填充分类/原始名/档位，绝不污染资源库清单。"""
    work_key = str(task.get("work_key") or "").strip()
    media_type = str(task.get("media_type") or "").strip()
    tmdb_id = str(task.get("tmdb_id") or "").strip()
    if not work_key or not tmdb_id:
        return 0

    core_cfg = core_config.load_core_config(store)
    library_roots = list(getattr(core_cfg, "u115_library_roots", None) or [])
    rule_group = str(getattr(core_cfg, "priority_rule_group", "") or getattr(core_cfg, "rule_group", "") or "")
    adapter = core_mp_adapter.MPNativeAdapter()

    best_by_work: dict[str, dict[str, Any]] = {}
    for idx, f in enumerate(verified_files):
        cloud_path = str(f.get("cloud_path") or "").strip()
        if not cloud_path:
            continue
        se = _extract_file_se(f)
        if media_type == "tv":
            # 严禁将缺少合法季集信息（如 S00E00）的剧集文件写入账本，避免产生幽灵脏记录
            if se is None or se[1] <= 0 or (se[0] <= 0 and se[1] <= 0):
                continue
            season_val, episode_val = se[0], se[1]
            wk = f"{work_key}:S{season_val:02d}E{episode_val:02d}"
        else:
            season_val = None
            episode_val = None
            wk = work_key
        orig_name = PurePosixPath(str(f.get("local_src_path") or cloud_path)).name
        top_cat, sub_cat = _derive_categories_from_cloud_path(cloud_path, library_roots, str(task.get("title") or ""))

        prio_rank = 0
        prio_label = "未命中"
        pri_order = 0
        if rule_group:
            try:
                ev = core_ledger._evaluate_priority_with_compat(
                    adapter,
                    orig_name or PurePosixPath(cloud_path).name,
                    rule_group,
                    media_type=media_type or "movie",
                    category=sub_cat or top_cat,
                )
                if isinstance(ev, dict):
                    prio_rank = int(ev.get("rank") or 0)
                    prio_label = str(ev.get("label") or "未命中")
                    pri_order = int(ev.get("pri_order") or 0)
            except Exception:
                pass

        best_by_work[wk] = {
            "work_key": wk,
            "media_type": media_type or "movie",
            "tmdb_id": tmdb_id,
            "title": str(task.get("title") or ""),
            "year": str(task.get("year") or ""),
            "season": season_val,
            "episode": episode_val,
            "object_id": str(f.get("cloud_file_id") or f.get("cloud_fileid") or ""),
            "provider_id": str(f.get("cloud_file_id") or f.get("cloud_fileid") or ""),
            "pickcode": str(f.get("cloud_pickcode") or ""),
            "sha1": str(f.get("cloud_sha1") or f.get("local_sha1") or ""),
            "size": int(f.get("cloud_size") or f.get("size") or 0),
            "cloud_path": cloud_path,
            "rule_group": rule_group,
            "priority_rank": prio_rank,
            "priority_label": prio_label,
            "pri_order": pri_order,
            "strm_path": str(f.get("strm_path") or ""),
            "strm_status": "present" if f.get("strm_path") else "missing",
            "top_category": top_cat,
            "category": sub_cat,
            "poster_url": "",
            "original_name": orig_name,
            "updated_at": now,
        }
    if not best_by_work:
        return 0
    core_ledger.persist_library_ledger_entries(
        store,
        best_by_work,
        unrecognized=0,
        rule_group=rule_group,
        prune_missing=False,
        preserve_existing_metadata=True,
    )
    return len(best_by_work)


def verify_pipeline_task(
    store,
    pipeline_id: str,
    *,
    cloud_lookup: Callable[[str], dict[str, Any] | None] | None = None,
    cloud_cache: dict[str, dict[str, Any]] | None = None,
    strm_index: list[dict[str, Any]] | None = None,
    transfer_index: dict[str, Any] | None = None,
    ffprobe_runner: Callable[[str], dict[str, Any]] | None = None,
    enable_ffprobe: bool = False,
    local_fast: bool | None = None,
    sync_ledger: bool = True,
    throttle_seconds: float = DEFAULT_VERIFY_THROTTLE_SECONDS,
    sleep_fn: Callable[[float], None] = sleep,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_event=None,
    now: int | None = None,
    max_verify_age_seconds: int = 86400 * 7,
    force_reverify: bool = False,
    confirm_identity: bool = False,
) -> dict[str, Any]:
    """
    按文件逐项校验整条 PT 流水线任务：
    - 默认走纯本地毫秒级核对（local_fast=True，0 次 115 API 请求、不算 SHA1、关闭 ffprobe），
      逐文件统计已就绪数 X/N，仅当 X==N 时才晋升 VERIFIED，未满严禁清理整部剧。
    - 显式传入 cloud_lookup 或 enable_ffprobe=True 时走深度串行限速校验。
    """
    pid = str(pipeline_id or "").strip()
    if not pid:
        raise ValueError("缺少 pipeline_id")
    stamp = int(time() * 1000) if now is None else int(now)

    use_local_fast = (cloud_lookup is None and not enable_ffprobe) if local_fast is None else bool(local_fast)

    core_cfg = core_config.load_core_config(store)
    library_roots = list(getattr(core_cfg, "u115_library_roots", None) or [])
    strm_root = str(core_cfg.local_strm_root or "")
    storage_id = str(getattr(core_cfg, "u115_storage", "") or "")
    p115_helper_url = str(
        getattr(core_cfg, "strm_helper_origin", "")
        or getattr(core_cfg, "p115_helper_url", "")
        or ""
    )
    strm_url_format = str(getattr(core_cfg, "strm_url_format", "") or "pickcode")

    with store.read() as db:
        task_row = db.execute("SELECT * FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()
        if task_row is None:
            raise ValueError(f"未找到流水线任务: {pid}")
        task = dict(task_row)
        all_file_rows = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM pt_pipeline_files WHERE pipeline_id=? ORDER BY id ASC",
                (pid,),
            ).fetchall()
        ]
        task_id = task.get("torrent_task_id")
        revision_row = db.execute(
            "SELECT revision FROM task_files WHERE task_id=? ORDER BY revision DESC LIMIT 1",
            (task_id,),
        ).fetchone() if task_id is not None else None
        if revision_row is not None:
            keys = {
                str(r["file_key"])
                for r in db.execute(
                    "SELECT file_key,name FROM task_files WHERE task_id=? AND revision=? AND selected=1",
                    (task_id, int(revision_row["revision"])),
                ).fetchall()
                if PurePosixPath(str(r["name"] or "")).suffix.lower() in VIDEO
            }
            file_rows = [
                f for f in all_file_rows
                if int(f.get("task_id") or -1) == int(task_id) and str(f.get("file_key") or "") in keys
            ] if keys else all_file_rows
        else:
            file_rows = all_file_rows

    if not file_rows:
        return {
            "pipeline_id": pid,
            "state": task["state"],
            "verified_files": 0,
            "total_files": 0,
            "ready_summary": "0/0",
            "ledger_synced": 0,
            "circuit_broken": False,
            "reasons": ["任务暂无可校验的视频文件"],
            "real_115_writes": 0,
        }

    valid_ids = [
        (str(f.get("cloud_fileid") or "").strip(), str(f.get("cloud_pickcode") or "").strip())
        for f in file_rows
    ]
    non_empty_strms = [str(f.get("strm_path") or "").strip() for f in file_rows if str(f.get("strm_path") or "").strip()]
    non_empty_clouds = [str(f.get("cloud_path") or "").strip() for f in file_rows if str(f.get("cloud_path") or "").strip()]
    cross_episode_mismatch = any(
        (
            (str(f.get("strm_path") or "").strip() and not _se_matches(str(f.get("strm_path") or ""), _extract_file_se(f)))
            or (str(f.get("cloud_path") or "").strip() and not _se_matches(str(f.get("cloud_path") or ""), _extract_file_se(f)))
        )
        for f in file_rows
    )
    duplicate_paths = (
        len(file_rows) > 1
        and (
            (len(non_empty_strms) > len(set(non_empty_strms)))
            or (len(non_empty_clouds) > len(set(non_empty_clouds)))
        )
    )
    duplicate_evidence = (
        cross_episode_mismatch
        or duplicate_paths
        or (
            len(file_rows) > 1
            and all(int(f.get("cloud_size") or 0) > 0 for f in file_rows)
            and all(str(f.get("upload_status") or "").upper() not in {"WAITING", "PENDING"} for f in file_rows)
            and all(str(f.get("verify_status") or "").upper() != "PENDING" for f in file_rows)
            and any((fid or pc) and valid_ids.count((fid, pc)) > 1 for fid, pc in valid_ids)
        )
    )
    if duplicate_evidence:
        with store.write() as db:
            for f in file_rows:
                db.execute(
                    "UPDATE pt_pipeline_files SET cloud_path='', strm_path='', cloud_fileid='', cloud_pickcode='', cloud_size=0, cloud_sha1='', verify_status='PENDING', verify_detail_json=? WHERE id=?",
                    (json.dumps({"needs_reverify": True, "reasons": ["检测到重复或跨集云端证据，已清除旧投影并重新按集核验"]}, ensure_ascii=False), int(f["id"])),
                )
        for f in file_rows:
            f.update(cloud_path="", strm_path="", cloud_fileid="", cloud_pickcode="", cloud_size=0, cloud_sha1="", verify_status="PENDING")

    # F08：洗版新版对象独立云端核验——仅当当前任务处于非正常就绪/疑似被洗版替换状态（未通过常规核验，例如 verified_at==0 或处于 SEEDING/FAILED/UPLOADED 且旧 STRM 缺失）时，
    # 才按同作品新版 cloud_path 实查 115 一次并校验存在/大小/pickcode 与本地新版 STRM 匹配，通过后写入 replacement_verified_at。
    old_missing_or_unverified = (
        int(task.get("verified_at") or 0) <= 0
        or str(task.get("state") or "") in ("SEEDING", "FAILED")
        or any(
            not str(f.get("strm_path") or "").strip()
            or not Path(str(f.get("strm_path") or "")).is_file()
            for f in file_rows
        )
    )
    if not use_local_fast and file_rows and old_missing_or_unverified:
        try:
            with store.read() as db:
                has_ledger = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
                ).fetchone()
                if has_ledger:
                    cols = {r[1] for r in db.execute("PRAGMA table_info(core_library_ledger)").fetchall()}
                    if "replacement_verified_at" in cols:
                        wk = str(task.get("work_key") or "").strip()
                        tid_s = str(task.get("tmdb_id") or "").strip()
                        mtype_s = str(task.get("media_type") or "").strip().lower()
                        title_s = str(task.get("title") or "").strip()
                        cand_rows = []
                        if wk:
                            cand_rows = [dict(r) for r in db.execute(
                                "SELECT * FROM core_library_ledger WHERE work_key=? ORDER BY updated_at DESC LIMIT 8",
                                (wk,),
                            ).fetchall()]
                        if not cand_rows and tid_s:
                            cand_rows = [dict(r) for r in db.execute(
                                "SELECT * FROM core_library_ledger WHERE tmdb_id=? AND (?='' OR media_type=?) ORDER BY updated_at DESC LIMIT 8",
                                (tid_s, mtype_s, mtype_s),
                            ).fetchall()]
                        if not cand_rows and title_s:
                            cand_rows = [dict(r) for r in db.execute(
                                "SELECT * FROM core_library_ledger WHERE LOWER(title)=LOWER(?) ORDER BY updated_at DESC LIMIT 8",
                                (title_s,),
                            ).fetchall()]
                        old_paths = {str(f.get("cloud_path") or "").strip() for f in file_rows}
                        for lrow in cand_rows:
                            rep_cpath = str(lrow.get("cloud_path") or "").strip()
                            rep_strm = str(lrow.get("strm_path") or "").strip()
                            rep_pc = str(lrow.get("pickcode") or "").strip()
                            rep_sz = int(lrow.get("size") or 0)
                            rep_ver_at = int(lrow.get("replacement_verified_at") or 0)
                            if not rep_cpath or not rep_strm or rep_sz <= 0:
                                continue
                            if rep_cpath in old_paths and all(int(f.get("size") or 0) == rep_sz for f in file_rows):
                                continue
                            if rep_ver_at > 0 and (stamp - rep_ver_at) <= 7 * 86400 * 1000:
                                continue
                            if not pt_cleanup._is_valid_strm_file(rep_strm, expected_pickcode=rep_pc, expected_cloud_path=rep_cpath):
                                continue
                            # 仅当旧文件在本地无有效 STRM 或旧云端路径已不存在时才触发新版对象核验，避免把同名的其他独立任务误当洗版
                            any_old_strm_missing = any(
                                not str(f.get("strm_path") or "").strip()
                                or not Path(str(f.get("strm_path") or "")).is_file()
                                for f in file_rows
                            )
                            if not any_old_strm_missing:
                                continue
                            rep_info = (
                                cloud_lookup(rep_cpath)
                                if cloud_lookup is not None
                                else _default_cloud_lookup(store, rep_cpath, storage_id=storage_id, cloud_cache=cloud_cache)
                            )
                            if not (isinstance(rep_info, dict) and rep_info.get("exists")):
                                continue
                            obs_sz = int(rep_info.get("size") or 0)
                            obs_pc = str(rep_info.get("pickcode") or "").strip()
                            obs_fid = str(rep_info.get("file_id") or "").strip()
                            exp_fid = str(lrow.get("object_id") or lrow.get("provider_id") or "").strip()
                            if obs_sz != rep_sz:
                                continue
                            if rep_pc and obs_pc and obs_pc != rep_pc:
                                continue
                            if exp_fid and obs_fid and obs_fid != exp_fid:
                                continue
                            if not pt_cleanup._is_valid_strm_file(rep_strm, expected_pickcode=obs_pc or rep_pc, expected_cloud_path=rep_cpath):
                                continue
                            with store.write() as wdb:
                                wdb.execute(
                                    "UPDATE core_library_ledger SET replacement_verified_at=? WHERE work_key=? AND cloud_path=?",
                                    (stamp, str(lrow.get("work_key") or ""), rep_cpath),
                                )
        except Exception:
            pass

    # 洗版感知：同作品已有新版资源库记录时，旧种子的云端对象已被替换，
    # 严格核验对旧对象判 FAILED 只会让任务从清理列表消失；此时降为
    # PENDING 并保留原因，是否可清理交给清理门禁凭新版证据判定。
    replacement: dict[str, Any] = {"matched": False}
    try:
        with store.read() as db:
            replacement = pt_cleanup._replacement_evidence(db, task, file_rows, now=stamp)
    except Exception:
        replacement = {"matched": False}
    replacement_ok = bool(replacement.get("matched"))

    def _apply_replacement_relaxation(vr: dict[str, Any]) -> dict[str, Any]:
        if replacement_ok and vr.get("verify_status") == "FAILED":
            note = "同作品已有新版资源库记录（洗版），旧对象核验不一致不判失败，清理门禁将凭新版证据判定"
            vr = dict(vr)
            vr["verify_status"] = "PENDING"
            vr["reasons"] = list(dict.fromkeys([*(vr.get("reasons") or []), note]))
            detail = dict(vr.get("detail") or {})
            detail["reasons"] = list(dict.fromkeys([*(detail.get("reasons") or []), note]))
            detail["replacement_evidence"] = replacement
            vr["detail"] = detail
        return vr

    results: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    circuit_broken = False
    circuit_reason = ""
    delay = 0.0 if use_local_fast else max(0.0, float(throttle_seconds or 0.0))
    need_path_assist = use_local_fast or any(
        not str(f.get("cloud_path") or "").strip() or not str(f.get("strm_path") or "").strip()
        for f in file_rows
    )
    cached_strm_index = strm_index if strm_index is not None else (_build_strm_index(strm_root) if need_path_assist else None)
    cached_transfer_index = transfer_index
    if need_path_assist and cached_transfer_index is None:
        try:
            raw_th = core_mp_adapter.load_mp_transfer_history_index()
            if isinstance(raw_th, dict):
                cached_transfer_index = raw_th
        except Exception:
            cached_transfer_index = None
    shared_cloud_cache = cloud_cache if cloud_cache is not None else {}
    task_remote_io_count = 0

    def _should_heal_upload_status(orig: dict[str, Any], vr: dict[str, Any]) -> bool:
        if use_local_fast or vr.get("verify_status") != "VERIFIED":
            return False
        if str(orig.get("upload_status") or "").upper() == "SUCCESS":
            return False
        det = vr.get("detail") or {}
        strm_d = det.get("strm") or {}
        return bool(
            det.get("cloud_exists")
            and det.get("size_ok")
            and det.get("sha1_ok")
            and strm_d.get("matches_cloud")
            and strm_d.get("readable")
        )

    def persist_file_result(fid: int, orig: dict[str, Any], vr: dict[str, Any]) -> None:
        f_state = (
            "VERIFIED" if vr["verify_status"] == "VERIFIED"
            else ("FAILED" if vr["verify_status"] == "FAILED" else str(orig.get("state") or "UPLOADED"))
        )
        healed = _should_heal_upload_status(orig, vr)
        next_upload_status = "SUCCESS" if healed else str(orig.get("upload_status") or "WAITING")
        if healed:
            vr["detail"]["upload_healed"] = True
        resolved_cpath = str(vr.get("cloud_path") if "cloud_path" in vr else (orig.get("cloud_path") or ""))
        with store.write() as db:
            db.execute(
                """
                UPDATE pt_pipeline_files
                SET local_sha1=CASE WHEN ?<>'' THEN ? ELSE local_sha1 END,
                    cloud_path=CASE WHEN ?<>'' THEN ? ELSE cloud_path END,
                    cloud_fileid=CASE WHEN ?<>'' THEN ? ELSE cloud_fileid END,
                    cloud_pickcode=CASE WHEN ?<>'' THEN ? ELSE cloud_pickcode END,
                    cloud_size=CASE WHEN ?>0 THEN ? ELSE cloud_size END,
                    cloud_sha1=CASE WHEN ?<>'' THEN ? ELSE cloud_sha1 END,
                    strm_path=CASE WHEN ?<>'' THEN ? ELSE strm_path END,
                    upload_status=?, verify_status=?, verify_detail_json=?,
                    strm_ok=?, ffprobe_ok=?, meta_ok=?, state=?, updated_at=?
                WHERE id=?
                """,
                (
                    vr["local_sha1"], vr["local_sha1"],
                    resolved_cpath, resolved_cpath,
                    vr["cloud_file_id"], vr["cloud_file_id"],
                    vr["cloud_pickcode"], vr["cloud_pickcode"],
                    vr["cloud_size"], vr["cloud_size"],
                    vr["cloud_sha1"], vr["cloud_sha1"],
                    vr["strm_path"], vr["strm_path"],
                    next_upload_status, vr["verify_status"],
                    json.dumps(vr["detail"], ensure_ascii=False),
                    1 if (vr["detail"].get("strm") or {}).get("matches_cloud") else 0,
                    1 if (vr["detail"].get("ffprobe") or {}).get("ok") else 0,
                    1 if (vr["detail"].get("metadata") or {}).get("ok") else 0,
                    f_state, stamp, fid,
                ),
            )

    skipped_files = 0
    last_used_remote_io = False
    for idx, f in enumerate(file_rows):
        if cancel_event is not None and cancel_event.is_set():
            break
        if last_used_remote_io and delay > 0:
            sleep_fn(delay)
        last_used_remote_io = False
        if on_progress is not None:
            on_progress({
                "processed_files": idx,
                "total_files": len(file_rows),
                "current_path": str(f.get("cloud_path") or f.get("local_src_path") or ""),
                "message": f"正在核对 {idx + 1}/{len(file_rows)}：{PurePosixPath(str(f.get('cloud_path') or f.get('file_key'))).name}",
            })
        detail = {}
        try:
            detail = json.loads(f.get("verify_detail_json") or "{}")
        except Exception:
            detail = {}
        stored_strm = str(f.get("strm_path") or "").strip()
        strm_disk_ok = False
        if stored_strm:
            try:
                sp_obj = Path(stored_strm)
                strm_disk_ok = sp_obj.is_file() and sp_obj.stat().st_size > 0
            except OSError:
                strm_disk_ok = False
        ffprobe_satisfied = (
            not enable_ffprobe
            or (bool((detail.get("ffprobe") or {}).get("checked")) and bool((detail.get("ffprobe") or {}).get("ok")))
        )
        # P0-B + 升级迁移：缓存复用要求证据版本 >= 2、无未确认身份变化、且本地文件真实 stat 未变化
        cur_src_stat = _stat_path_info(str(f.get("local_src_path") or ""))
        cur_dest_stat = _stat_path_info(str(f.get("transfer_dest_path") or ""))
        rec_local_stat = detail.get("local_stat") if isinstance(detail.get("local_stat"), dict) else None
        rec_src_stat = detail.get("src_stat") if isinstance(detail.get("src_stat"), dict) else rec_local_stat
        stored_sz = int(f.get("size") or 0)
        local_stat_valid = True
        if cur_src_stat is not None:
            if stored_sz > 0 and cur_src_stat["size"] != stored_sz:
                local_stat_valid = False
            elif rec_src_stat is not None and cur_src_stat != rec_src_stat:
                local_stat_valid = False
        elif cur_dest_stat is not None:
            rec_dest_stat = detail.get("dest_stat") if isinstance(detail.get("dest_stat"), dict) else rec_local_stat
            if stored_sz > 0 and cur_dest_stat["size"] != stored_sz:
                local_stat_valid = False
            elif rec_dest_stat is not None and cur_dest_stat != rec_dest_stat:
                local_stat_valid = False
        cloud_ready = bool(
            str(f.get("verify_status") or "") == "VERIFIED"
            and cloud_lookup is None
            and detail.get("mode") != "local_fast"
            and int(detail.get("evidence_version") or 0) >= EVIDENCE_SCHEMA_VERSION
            and not bool(detail.get("identity_unconfirmed"))
            and not bool(detail.get("identity_changed"))
            and not bool(detail.get("content_conflict"))
            and not bool(detail.get("local_identity_unconfirmed"))
            and local_stat_valid
            and detail.get("cloud_exists")
            and detail.get("size_ok")
            and int(f.get("cloud_size") or 0) > 0
            and int(f.get("cloud_size") or 0) == int(f.get("size") or 0)
            and strm_disk_ok
            and ffprobe_satisfied
            and bool((detail.get("strm") or {}).get("exists"))
            and bool((detail.get("strm") or {}).get("readable"))
            and bool((detail.get("strm") or {}).get("matches_cloud"))
            and (
                (
                    detail.get("sha1_mode") == "pickcode_size"
                    and bool(detail.get("evidence_ok", detail.get("sha1_ok")))
                    and bool(f.get("cloud_pickcode"))
                )
                or (
                    bool(f.get("local_sha1")) and bool(f.get("cloud_sha1"))
                    and str(f.get("local_sha1")).lower() == str(f.get("cloud_sha1")).lower()
                    and bool(detail.get("sha1_ok"))
                )
            )
        )
        file_se = _extract_file_se(f)
        file_se_consistent = (
            (not str(f.get("strm_path") or "").strip() or _se_matches(str(f.get("strm_path") or ""), file_se))
            and (not str(f.get("cloud_path") or "").strip() or _se_matches(str(f.get("cloud_path") or ""), file_se))
        )
        verified_ts = int(task.get("verified_at") or 0)
        verify_fresh = (
            not force_reverify
            and (
                max_verify_age_seconds <= 0
                or (verified_ts > 0 and (stamp - verified_ts) <= int(max_verify_age_seconds) * 1000)
            )
        )
        if verify_fresh and file_se_consistent and ((use_local_fast and str(f.get("verify_status") or "") == "VERIFIED") or (not use_local_fast and cloud_ready)):
            results.append((int(f["id"]), f, {
                "verify_status": "VERIFIED",
                "local_sha1": str(f.get("local_sha1") or ""),
                "cloud_path": str(f.get("cloud_path") or ""),
                "cloud_file_id": str(f.get("cloud_fileid") or ""),
                "cloud_pickcode": str(f.get("cloud_pickcode") or ""),
                "cloud_size": int(f.get("cloud_size") or 0),
                "cloud_sha1": str(f.get("cloud_sha1") or ""),
                "strm_path": str(f.get("strm_path") or ""),
                "reasons": [],
                "detail": detail,
                "skipped": True,
            }))
            persist_file_result(int(f["id"]), f, results[-1][2])
            skipped_files += 1
            continue
        if use_local_fast:
            vr = verify_pipeline_file_local_fast(
                store,
                task,
                f,
                library_roots=library_roots,
                strm_root=strm_root,
                strm_index=cached_strm_index,
                transfer_index=cached_transfer_index,
            )
            vr = _apply_replacement_relaxation(vr)
            if replacement_ok and vr["verify_status"] == "PENDING" and str(f.get("state") or "") == "FAILED":
                f = {**f, "state": "UPLOADED"}
            results.append((int(f["id"]), f, vr))
            persist_file_result(int(f["id"]), f, vr)
            continue
        try:
            # strict 模式若文件缺少 cloud_path/strm_path（例如上传日志缺失导致 upload_status 非 SUCCESS），
            # 先按本地 STRM 索引与整理历史补全候选路径，再去 115 云端实锤验证，避免永久卡在「上传结果尚未确认」。
            candidate_f = f
            if not str(f.get("cloud_path") or "").strip() or not str(f.get("strm_path") or "").strip():
                try:
                    hint_vr = verify_pipeline_file_local_fast(
                        store,
                        task,
                        f,
                        library_roots=library_roots,
                        strm_root=strm_root,
                        strm_index=cached_strm_index,
                        transfer_index=cached_transfer_index,
                    )
                    hint_cpath = str(hint_vr.get("cloud_path") or "").strip()
                    hint_strm = str(hint_vr.get("strm_path") or "").strip()
                    if hint_cpath or hint_strm:
                        candidate_f = {
                            **f,
                            "cloud_path": str(f.get("cloud_path") or "").strip() or hint_cpath,
                            "strm_path": str(f.get("strm_path") or "").strip() or hint_strm,
                            "cloud_pickcode": str(f.get("cloud_pickcode") or "").strip() or str(hint_vr.get("cloud_pickcode") or ""),
                        }
                except Exception:
                    candidate_f = f
            vr = verify_pipeline_file(
                store,
                candidate_f,
                library_roots=library_roots,
                strm_root=strm_root,
                storage_id=storage_id,
                p115_helper_url=p115_helper_url,
                strm_url_format=strm_url_format,
                cloud_lookup=cloud_lookup,
                cloud_cache=shared_cloud_cache,
                ffprobe_runner=ffprobe_runner,
                enable_ffprobe=enable_ffprobe,
                force_reverify=force_reverify,
                confirm_identity=confirm_identity,
            )
            if candidate_f is not f and candidate_f.get("cloud_path") and "cloud_path" not in vr:
                vr = {**vr, "cloud_path": candidate_f["cloud_path"]}
            if vr.get("remote_io_used"):
                last_used_remote_io = True
                task_remote_io_count += 1
            vr = _apply_replacement_relaxation(vr)
            if replacement_ok and vr["verify_status"] == "PENDING" and str(f.get("state") or "") == "FAILED":
                f = {**f, "state": "UPLOADED"}
            results.append((int(f["id"]), f, vr))
            persist_file_result(int(f["id"]), f, vr)
        except RuntimeError as exc:
            if _is_rate_limit_text(str(exc)):
                circuit_broken = True
                circuit_reason = str(exc)
                break
            raise

    statuses = [vr["verify_status"] for _, _, vr in results]
    ready_count = sum(1 for st in statuses if st == "VERIFIED")
    total_count = len(file_rows)
    all_verified = (not circuit_broken) and len(results) == total_count and bool(statuses) and ready_count == total_count
    any_failed = any(st == "FAILED" for st in statuses)

    if circuit_broken:
        next_task_state = str(task["state"])
        task_error = circuit_reason
    elif all_verified:
        next_task_state = "VERIFIED"
        task_error = ""
    elif any_failed:
        next_task_state = "FAILED"
        failed_reasons = [
            r for _, _, vr in results if vr["verify_status"] == "FAILED" for r in vr["reasons"]
        ]
        task_error = "；".join(dict.fromkeys(failed_reasons))[:500] or "文件完整性校验失败"
    else:
        pending_reasons = [
            r for _, _, vr in results if vr["verify_status"] == "PENDING" for r in vr["reasons"]
        ]
        # 文件未全部 VERIFIED（例如云端暂不可用导致文件退回 PENDING）时，任务绝不得停留在 VERIFIED
        next_task_state = "UPLOADED" if str(task["state"]) in ("FAILED", "VERIFIED") else str(task["state"])
        task_error = "；".join(dict.fromkeys(pending_reasons))[:500] if pending_reasons else ""
        if replacement_ok and next_task_state == "FAILED":
            next_task_state = "UPLOADED"

    if all_verified:
        for _fid, _orig, vr in results:
            vr["detail"]["needs_reverify"] = False
            vr["detail"]["reasons"] = [
                x for x in (vr["detail"].get("reasons") or [])
                if "重复" not in str(x) and "跨集" not in str(x)
            ]
    updated_files: list[dict[str, Any]] = []
    with store.write() as db:
        for fid, orig, vr in results:
            f_state = (
                "VERIFIED" if vr["verify_status"] == "VERIFIED"
                else ("FAILED" if vr["verify_status"] == "FAILED" else str(orig.get("state") or "UPLOADED"))
            )
            healed = _should_heal_upload_status(orig, vr)
            next_upload_status = "SUCCESS" if healed else str(orig.get("upload_status") or "WAITING")
            if healed:
                vr["detail"]["upload_healed"] = True
            resolved_cpath = str(vr.get("cloud_path") if "cloud_path" in vr else (orig.get("cloud_path") or ""))
            # P0-A：若本次检测到未确认的身份变化（identity_unconfirmed），保留 DB 中原确认基准列，绝不用未确认新对象覆盖
            is_strict_write = (not use_local_fast and not vr.get("skipped"))
            preserve_confirmed_base = bool((vr.get("detail") or {}).get("identity_unconfirmed"))
            if is_strict_write and not preserve_confirmed_base:
                next_local_sha1 = vr["local_sha1"]
                next_cloud_sha1 = vr["cloud_sha1"]
                next_cloud_fid = vr["cloud_file_id"]
                next_cloud_pc = vr["cloud_pickcode"]
                next_cloud_sz = vr["cloud_size"]
            elif is_strict_write and preserve_confirmed_base:
                next_local_sha1 = vr["local_sha1"]
                next_cloud_sha1 = ""
                next_cloud_fid = str(orig.get("cloud_fileid") or "")
                next_cloud_pc = str(orig.get("cloud_pickcode") or "")
                next_cloud_sz = int(orig.get("cloud_size") or 0)
            else:
                next_local_sha1 = vr["local_sha1"] or str(orig.get("local_sha1") or "")
                next_cloud_sha1 = vr["cloud_sha1"] or str(orig.get("cloud_sha1") or "")
                next_cloud_fid = vr["cloud_file_id"] or str(orig.get("cloud_fileid") or "")
                next_cloud_pc = vr["cloud_pickcode"] or str(orig.get("cloud_pickcode") or "")
                next_cloud_sz = vr["cloud_size"] if vr["cloud_size"] > 0 else int(orig.get("cloud_size") or 0)
            db.execute(
                """
                UPDATE pt_pipeline_files
                SET local_sha1=?,
                    cloud_path=CASE WHEN ?<>'' THEN ? ELSE cloud_path END,
                    cloud_fileid=?,
                    cloud_pickcode=?,
                    cloud_size=?,
                    cloud_sha1=?,
                    strm_path=CASE WHEN ?<>'' THEN ? ELSE strm_path END,
                    upload_status=?, verify_status=?, verify_detail_json=?,
                    strm_ok=?, ffprobe_ok=?, meta_ok=?, state=?, updated_at=?
                WHERE id=?
                """,
                (
                    next_local_sha1,
                    resolved_cpath, resolved_cpath,
                    next_cloud_fid,
                    next_cloud_pc,
                    next_cloud_sz,
                    next_cloud_sha1,
                    vr["strm_path"], vr["strm_path"],
                    next_upload_status, vr["verify_status"],
                    json.dumps(vr["detail"], ensure_ascii=False),
                    1 if (vr["detail"].get("strm") or {}).get("matches_cloud") else 0,
                    1 if (vr["detail"].get("ffprobe") or {}).get("ok") else 0,
                    1 if (vr["detail"].get("metadata") or {}).get("ok") else 0,
                    f_state, stamp, fid,
                ),
            )
            merged = {**orig, **vr, "cloud_path": resolved_cpath, "upload_status": next_upload_status, "state": f_state}
            updated_files.append(merged)
        # 仅当本次真正执行了 strict 远端核验（非 local_fast 且非全部跳过）且进入 VERIFIED 时才刷新 verified_at；
        # 临时不可用（PENDING 且带待重试原因）递增 retry_count 便于观测退避重试进展
        actually_verified = (not use_local_fast and len(results) > 0 and skipped_files < len(results))
        transient_retry_bump = 1 if (not all_verified and not any_failed and not circuit_broken and bool(task_error)) else 0
        db.execute(
            """
            UPDATE pt_pipeline_tasks
            SET state=?, last_error=?,
                retry_count=retry_count + ?,
                verified_at=CASE WHEN ?='VERIFIED' AND ?=1 THEN ? ELSE verified_at END,
                updated_at=?
            WHERE pipeline_id=?
            """,
            (next_task_state, task_error, transient_retry_bump, next_task_state, 1 if actually_verified else 0, stamp, stamp, pid),
        )

    ledger_synced = 0
    # 严禁 local_fast 本地快检回写 core_library_ledger（防止本地文件大小伪装成 115 云端账本记录）
    if all_verified and sync_ledger and not use_local_fast:
        ledger_synced = _sync_verified_task_to_ledger(store, task, updated_files, now=stamp)

    unit = "集" if str(task.get("media_type") or "").lower() == "tv" else "个视频"
    local_matched_count = sum(
        1 for _fid, _orig, vr in results
        if vr.get("verify_status") == "LOCAL_MATCHED" or bool((vr.get("detail") or {}).get("local_fast_ready"))
    )
    cloud_verified_count = sum(
        1 for _fid, _orig, vr in results
        if vr.get("verify_status") == "VERIFIED" and str((vr.get("detail") or {}).get("mode") or "") != "local_fast"
    )
    if use_local_fast:
        ready_summary = f"本地匹配 {local_matched_count}/{total_count} {unit}（待云端核实）"
    else:
        ready_summary = f"云端已核实 {cloud_verified_count}/{total_count} {unit}"
    return {
        "pipeline_id": pid,
        "state": next_task_state,
        "verified_files": cloud_verified_count,
        "cloud_verified_files": cloud_verified_count,
        "local_matched_files": local_matched_count,
        "failed_files": sum(1 for st in statuses if st == "FAILED"),
        "total_files": total_count,
        "processed_files": len(results),
        "skipped_files": skipped_files,
        "ready_summary": ready_summary,
        "mode": "local_fast" if use_local_fast else "strict",
        "ledger_synced": ledger_synced,
        "circuit_broken": circuit_broken,
        "last_error": task_error,
        "remote_io_count": task_remote_io_count,
        "real_115_writes": 0,
    }


def verify_pending_tasks(
    store,
    *,
    limit: int = 100,
    pipeline_ids: list[str] | None = None,
    cloud_lookup: Callable[[str], dict[str, Any] | None] | None = None,
    ffprobe_runner: Callable[[str], dict[str, Any]] | None = None,
    enable_ffprobe: bool = False,
    local_fast: bool | None = None,
    sync_ledger: bool = True,
    throttle_seconds: float = DEFAULT_VERIFY_THROTTLE_SECONDS,
    sleep_fn: Callable[[float], None] = sleep,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_event=None,
    now: int | None = None,
    max_verify_age_seconds: int = 86400 * 7,
    force_reverify: bool = False,
    confirm_identity: bool = False,
) -> dict[str, Any]:
    """批量核对待核验任务（默认纯本地毫秒级核对 0 次 115 请求；开启抽检或 strict 云端核验时自动串行限速+熔断）。"""
    stamp = int(time() * 1000) if now is None else int(now)
    use_local_fast = (cloud_lookup is None and not enable_ffprobe) if local_fast is None else bool(local_fast)
    max_items = max(1, int(limit or 100))
    if pipeline_ids is not None:
        seen_pids: set[str] = set()
        pids = []
        for raw_pid in pipeline_ids:
            pid_s = str(raw_pid or "").strip()
            if pid_s and pid_s not in seen_pids:
                seen_pids.add(pid_s)
                pids.append(pid_s)
                if len(pids) >= max_items:
                    break
    else:
        target_states = ("UPLOADED", "DOWNLOADED", "TRANSFERRED") if use_local_fast else ("UPLOADED",)
        placeholders = ",".join("?" for _ in target_states)
        expire_cutoff = stamp - int(max_verify_age_seconds) * 1000 if max_verify_age_seconds > 0 else 0
        with store.read() as db:
            if force_reverify:
                rows = db.execute(
                    f"""
                    SELECT pipeline_id FROM pt_pipeline_tasks
                    WHERE state IN ({placeholders}, 'VERIFIED')
                    ORDER BY updated_at ASC LIMIT ?
                    """,
                    (*target_states, max_items),
                ).fetchall()
            elif max_verify_age_seconds > 0:
                if use_local_fast:
                    rows = db.execute(
                        f"""
                        SELECT pipeline_id FROM pt_pipeline_tasks
                        WHERE state IN ({placeholders})
                           OR (state='VERIFIED' AND (verified_at IS NULL OR verified_at<=0 OR verified_at<?))
                        ORDER BY updated_at ASC LIMIT ?
                        """,
                        (*target_states, expire_cutoff, max_items),
                    ).fetchall()
                else:
                    # strict 云端核验：覆盖 UPLOADED、超期 VERIFIED、旧版缺 evidence_version=2 核验记录、未确认身份变化、存量 local_fast 以及卡在 SEEDING/LOCAL_CLEANED/FAILED 且缺证据的任务
                    rows = db.execute(
                        f"""
                        SELECT pipeline_id FROM pt_pipeline_tasks
                        WHERE state IN ({placeholders})
                           OR (state='VERIFIED' AND (verified_at IS NULL OR verified_at<=0 OR verified_at<?))
                           OR (state='VERIFIED' AND EXISTS (
                                SELECT 1 FROM pt_pipeline_files f
                                WHERE f.pipeline_id = pt_pipeline_tasks.pipeline_id
                                  AND (
                                    f.verify_detail_json LIKE '%"local_fast"%'
                                    OR f.verify_detail_json LIKE '%"local_fast_skipped"%'
                                    OR f.verify_detail_json LIKE '%"identity_unconfirmed": true%'
                                    OR f.verify_detail_json NOT LIKE '%"cloud_exists": true%'
                                    OR f.verify_detail_json NOT LIKE '%"evidence_version": 2%'
                                  )
                           ))
                           OR (state IN ('SEEDING', 'LOCAL_CLEANED', 'FAILED') AND (
                                verified_at IS NULL OR verified_at<=0
                                OR EXISTS (
                                    SELECT 1 FROM pt_pipeline_files f
                                    WHERE f.pipeline_id = pt_pipeline_tasks.pipeline_id
                                      AND (
                                        f.upload_status != 'SUCCESS'
                                        OR f.verify_detail_json NOT LIKE '%"cloud_exists": true%'
                                        OR f.verify_detail_json NOT LIKE '%"evidence_version": 2%'
                                      )
                                )
                           ))
                        ORDER BY updated_at ASC LIMIT ?
                        """,
                        (*target_states, expire_cutoff, max_items),
                    ).fetchall()
            else:
                if use_local_fast:
                    rows = db.execute(
                        f"""
                        SELECT pipeline_id FROM pt_pipeline_tasks
                        WHERE state IN ({placeholders})
                        ORDER BY updated_at ASC LIMIT ?
                        """,
                        (*target_states, max_items),
                    ).fetchall()
                else:
                    rows = db.execute(
                        f"""
                        SELECT pipeline_id FROM pt_pipeline_tasks
                        WHERE state IN ({placeholders})
                           OR (state='VERIFIED' AND EXISTS (
                                SELECT 1 FROM pt_pipeline_files f
                                WHERE f.pipeline_id = pt_pipeline_tasks.pipeline_id
                                  AND (
                                    f.verify_detail_json LIKE '%"local_fast"%'
                                    OR f.verify_detail_json LIKE '%"local_fast_skipped"%'
                                    OR f.verify_detail_json NOT LIKE '%"cloud_exists": true%'
                                  )
                           ))
                        ORDER BY updated_at ASC LIMIT ?
                        """,
                        (*target_states, max_items),
                    ).fetchall()
        pids = [str(r["pipeline_id"]) for r in rows]
    outcomes: list[dict[str, Any]] = []
    verified_so_far = 0
    failed_so_far = 0
    circuit_broken = False
    circuit_reason = ""
    cancelled = False
    delay = 0.0 if use_local_fast else max(0.0, float(throttle_seconds or 0.0))
    # 批量任务共享内存缓存（避免 47 项重复查同一云端路径或重复扫盘构建 STRM/整理索引）
    shared_cloud_cache: dict[str, dict[str, Any]] = {}
    core_cfg = core_config.load_core_config(store)
    shared_strm_index = _build_strm_index(str(core_cfg.local_strm_root or "")) if use_local_fast else None
    shared_transfer_index = None
    if use_local_fast:
        try:
            raw_th = core_mp_adapter.load_mp_transfer_history_index()
            if isinstance(raw_th, dict):
                shared_transfer_index = raw_th
        except Exception:
            shared_transfer_index = None
    last_task_remote_io = False

    for idx, pid in enumerate(pids):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        if last_task_remote_io and delay > 0:
            sleep_fn(delay)
        last_task_remote_io = False
        if on_progress is not None:
            on_progress({
                "processed_files": idx,
                "total_files": len(pids),
                "verified": verified_so_far,
                "failed": failed_so_far,
                "current_path": pid,
                "message": f"正在核对任务 {idx + 1}/{len(pids)}（已通过 {verified_so_far} · 失败 {failed_so_far}）…",
            })
        out = verify_pipeline_task(
            store,
            pid,
            cloud_lookup=cloud_lookup,
            cloud_cache=shared_cloud_cache,
            strm_index=shared_strm_index,
            transfer_index=shared_transfer_index,
            ffprobe_runner=ffprobe_runner,
            enable_ffprobe=enable_ffprobe,
            local_fast=use_local_fast,
            sync_ledger=sync_ledger,
            throttle_seconds=delay,
            sleep_fn=sleep_fn,
            cancel_event=cancel_event,
            now=stamp,
            max_verify_age_seconds=max_verify_age_seconds,
            force_reverify=force_reverify,
            confirm_identity=bool(confirm_identity and pipeline_ids is not None and len(pids) > 0),
        )
        last_task_remote_io = bool(int(out.get("remote_io_count") or 0) > 0)
        outcomes.append(out)
        if out.get("state") == "VERIFIED":
            verified_so_far += 1
        elif out.get("state") == "FAILED":
            failed_so_far += 1
        if on_progress is not None:
            on_progress({
                "processed_files": len(outcomes),
                "total_files": len(pids),
                "verified": verified_so_far,
                "failed": failed_so_far,
                "message": f"已核验 {len(outcomes)}/{len(pids)}（通过 {verified_so_far} · 失败 {failed_so_far}）",
            })
        if out.get("circuit_broken"):
            circuit_broken = True
            circuit_reason = str(out.get("last_error") or "115 触发风控/限流已自动熔断")
            break

    return {
        "checked": len(outcomes),
        "total": len(pids),
        "verified": verified_so_far,
        "failed": failed_so_far,
        "ledger_synced": sum(int(o.get("ledger_synced") or 0) for o in outcomes),
        "mode": "local_fast" if use_local_fast else "strict",
        "circuit_broken": circuit_broken,
        "circuit_reason": circuit_reason,
        "cancelled": cancelled,
        "items": outcomes,
        "real_115_writes": 0,
    }
