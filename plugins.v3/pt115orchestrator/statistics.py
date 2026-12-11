"""管理员查询。全部数据来自同一个 SQLite 读快照。"""

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import sqlite3
from zoneinfo import ZoneInfo

from .presentation import VIDEO, decorate_task, file_role


RESULTS = {"PENDING", "UPLOADING", "SUCCESS", "FAILED", "TIMED_OUT", "UNKNOWN", "NO_SOURCE", "NOT_REQUIRED"}
BYTE_FIELDS = ("total_bytes", "selected_bytes", "completed_bytes")
TASKS = """
    SELECT t.*, s.revision, s.total_bytes, s.selected_bytes, s.completed_bytes,
           (SELECT CASE WHEN count(DISTINCT m.site_name)=1 THEN min(m.site_name) END
            FROM mp_observations m WHERE m.kind='download'
              AND m.downloader=t.downloader AND m.info_hash=t.info_hash) AS site_name
    FROM torrent_tasks t JOIN download_samples s ON s.id=(
        SELECT max(id) FROM download_samples WHERE task_id=t.id
    )
"""
# A source path with several reported remote targets has ambiguous upload coverage.
VIDEO_FILE = " OR ".join(f"lower(f.name) LIKE '%{suffix}'" for suffix in sorted(VIDEO))
FILES = f"""
    SELECT f.*, CASE
        WHEN f.selected=0 THEN 'NOT_REQUIRED'
        WHEN (SELECT count(DISTINCT alt.dest) FROM upload_attempts alt
              WHERE alt.task_id=f.task_id AND alt.file_key=f.file_key AND alt.revision=f.revision
                AND alt.result='SUCCESS') > 1 THEN 'UNKNOWN'
        WHEN a.id IS NOT NULL THEN a.result
        WHEN instr(f.name,'.')>0 AND NOT ({VIDEO_FILE}) THEN 'NOT_REQUIRED'
        WHEN f.selected=1 THEN {{otherwise}}
        ELSE 'UNKNOWN' END AS upload_result,
        CASE WHEN a.mode IN ('INSTANT','NORMAL_TO_INSTANT') THEN 'UNKNOWN'
             ELSE COALESCE(a.mode, 'UNKNOWN') END AS upload_mode,
        CASE WHEN a.mode IN ('INSTANT','NORMAL_TO_INSTANT') THEN 'legacy_scope_evidence'
             WHEN a.result='SUCCESS' AND a.mode='UNKNOWN' THEN 'no_attempt_identifier'
        END AS upload_mode_reason,
        a.ended_at, a.started_at
    FROM task_files f LEFT JOIN upload_attempts a ON a.id=(
        SELECT u.id FROM upload_attempts u
        WHERE u.task_id=f.task_id AND u.file_key=f.file_key AND u.revision=f.revision
        ORDER BY COALESCE(u.ended_at, u.started_at, 0) DESC, u.id DESC LIMIT 1
    )
"""


def _files(has_source: bool) -> str:
    return FILES.format(otherwise="'UNKNOWN'" if has_source else "'NO_SOURCE'")


@dataclass(frozen=True)
class Filters:
    resource: str = ""
    site: str = ""
    result: str = ""
    start: int | None = None
    end: int | None = None

    @classmethod
    def load(cls, resource: str, site: str, result: str, from_day: date | None,
             to_day: date | None, timezone: str) -> "Filters":
        if result and result not in RESULTS:
            raise ValueError("上传结果筛选值无效")
        if from_day and to_day and from_day > to_day:
            raise ValueError("起始日期不能晚于结束日期")
        zone = ZoneInfo(timezone)
        start = int(datetime.combine(from_day, time.min, zone).timestamp()) * 1000 if from_day else None
        end = int(datetime.combine(to_day + timedelta(days=1), time.min, zone).timestamp()) * 1000 if to_day else None
        return cls(resource.strip(), site.strip(), result, start, end)

    def within(self, value: int | None) -> bool:
        if self.start is None and self.end is None:
            return True
        return value is not None and (self.start is None or value >= self.start) and (
            self.end is None or value < self.end
        )


def _time_clause(column: str, filters: Filters, params: list) -> str:
    clauses = []
    if filters.start is not None:
        clauses.append(f"{column}>=?")
        params.append(filters.start)
    if filters.end is not None:
        clauses.append(f"{column}<?")
        params.append(filters.end)
    return " AND ".join(clauses) or "1=1"


def _filtered(filters: Filters) -> tuple[str, list]:
    params = []
    clauses = []
    if filters.resource:
        clauses.append("""
            (instr(lower(COALESCE(t.title,'')), lower(?))>0 OR EXISTS (
                SELECT 1 FROM mp_observations m WHERE m.downloader=t.downloader AND m.info_hash=t.info_hash
                  AND m.kind='download' AND (instr(lower(COALESCE(m.title,'')), lower(?))>0 OR m.media_id=?)
            ))
        """)
        params.extend([filters.resource] * 3)
    if filters.site:
        clauses.append("t.site_name=?")
        params.append(filters.site)
    if filters.result or filters.start is not None or filters.end is not None:
        when = _time_clause("COALESCE(f.ended_at, f.started_at)", filters, params)
        result = "1=1"
        if filters.result:
            result = "f.upload_result=?"
            params.append(filters.result)
        file_clause = f"""EXISTS (
            SELECT 1 FROM files f WHERE f.task_id=t.id AND f.revision=t.revision
                AND {when} AND {result}
        )"""
        if filters.result:
            clauses.append(file_clause)
        else:
            task_time = _time_clause("COALESCE(t.completed_at,t.first_complete,t.first_active,t.added_at)",
                                     filters, params)
            usage_time = _time_clause("sd.observed_at", filters, params)
            clauses.append(f"""({file_clause} OR ({task_time}) OR EXISTS (
                SELECT 1 FROM download_samples sd JOIN pt_usage u ON u.sample_id=sd.id
                WHERE sd.task_id=t.id AND {usage_time}
            ))""")
    return " AND ".join(clauses) or "1=1", params


def _bytes(row: dict, fields=BYTE_FIELDS) -> dict:
    for name in fields:
        if row.get(name) is not None:
            row[name] = str(row[name])
    return row


def overview(db: sqlite3.Connection, filters: Filters, page: int, page_size: int, has_source: bool = True) -> dict:
    clause, params = _filtered(filters)
    cte = f"""WITH tasks AS ({TASKS}), files AS ({_files(has_source)}),
              filtered AS (SELECT t.* FROM tasks t WHERE {clause})"""
    items = [
        _bytes(dict(row)) for row in db.execute(
            cte + " SELECT * FROM filtered ORDER BY last_seen DESC,id DESC LIMIT ? OFFSET ?",
            (*params, page_size, (page - 1) * page_size),
        )
    ]
    for item in items:
        item["upload_summary"] = _task_upload(db, item["id"], item["revision"], has_source)
        decorate_task(db, item)
    total = db.execute(cte + " SELECT count(*) FROM filtered", params).fetchone()[0]
    resource_count = db.execute(cte + """
        SELECT count(*) FROM (
            SELECT DISTINCT m.media_source,m.media_id,m.media_type FROM filtered t JOIN mp_observations m
            ON m.downloader=t.downloader AND m.info_hash=t.info_hash
            WHERE m.kind='download' AND m.media_source IS NOT NULL AND m.media_id IS NOT NULL
              AND m.media_type IS NOT NULL
        )
        """, params).fetchone()[0]
    pending_qb = db.execute("""
        SELECT count(*) FROM (
            SELECT DISTINCT m.downloader,m.info_hash FROM mp_observations m
            WHERE m.kind='download' AND m.info_hash IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM torrent_tasks t WHERE t.info_hash=m.info_hash
                              AND t.downloader=m.downloader)
        )
        """).fetchone()[0]
    upload = Counter()
    count_formats = Counter()
    video_upload = Counter()
    for row in db.execute(cte + """
        SELECT f.name, f.upload_result, f.upload_mode, f.ended_at, f.started_at
        FROM filtered t JOIN files f ON f.task_id=t.id AND f.revision=t.revision
        WHERE f.selected=1
        """, params):
        if (not filters.result or filters.result == row["upload_result"]) and filters.within(
            row["ended_at"] if row["ended_at"] is not None else row["started_at"]
        ):
            upload[row["upload_result"]] += 1
            if file_role(row["name"]) == "video":
                video_upload[row["upload_result"]] += 1
            if row["upload_result"] == "SUCCESS":
                count_formats[row["upload_mode"]] += 1
    sums = Counter()
    unknown_tasks = set()
    for row in db.execute(cte + """
        SELECT u.*,s.observed_at,s.task_id FROM filtered t
        JOIN download_samples s ON s.task_id=t.id JOIN pt_usage u ON u.sample_id=s.id
        """, params):
        if not filters.within(row["observed_at"]):
            continue
        if row["attribution"] == "known":
            sums["estimates"] += 1
            sums["estimated_bytes"] += row["estimated_bytes"]
            sums["remainder"] += row["estimated_remainder"]
            if row["multiplier_ppm"] == 0:
                sums["free_bytes"] += row["counted_bytes"]
            elif row["multiplier_ppm"] < 1000000:
                sums["discounted_bytes"] += row["counted_bytes"]
        elif row["attribution"] == "baseline":
            sums["baseline_bytes"] += row["counted_bytes"] or 0
            sums["baseline_observations"] += row["counted_bytes"] is not None
        else:
            unknown_tasks.add(row["task_id"])
            sums["unknown_bytes"] += row["counted_bytes"] or 0
            sums["unknown_size_intervals"] += row["counted_bytes"] is None
    measured_increment = 0
    measured_intervals = 0
    unavailable_intervals = 0
    for row in db.execute(cte + """
        SELECT s.observed_at, s.downloaded_bytes,
               lag(s.downloaded_bytes) OVER(PARTITION BY t.id ORDER BY s.id) AS prior_bytes,
               row_number() OVER(PARTITION BY t.id ORDER BY s.id) AS ordinal
        FROM filtered t JOIN download_samples s ON s.task_id=t.id
        """, params):
        if row["ordinal"] < 2 or not filters.within(row["observed_at"]):
            continue
        previous, current = row["prior_bytes"], row["downloaded_bytes"]
        if previous is None or current is None or current < previous:
            unavailable_intervals += 1
        else:
            measured_increment += current - previous
            measured_intervals += 1
    estimate_reason = None
    if not sums["estimates"]:
        if not total:
            estimate_reason = "no_tasks"
        elif not measured_intervals and not unknown_tasks:
            estimate_reason = "baseline_only"
        else:
            estimate_reason = "no_attributable_discount"
    task_totals = Counter()
    for row in db.execute(cte + " SELECT total_bytes,selected_bytes,completed_bytes FROM filtered", params):
        for name in BYTE_FIELDS:
            if row[name] is not None:
                task_totals[name] += row[name]
                task_totals[name + "_coverage"] += 1
    # Current providers expose no per-attempt provenance for historical or new instant modes.
    log_params = []
    observed = _time_clause("occurred_at", filters, log_params)
    log_kinds = dict(db.execute(
        f"SELECT kind,count(*) FROM upload_events WHERE {observed} GROUP BY kind", log_params
    ))
    unassigned = db.execute(f"""
        SELECT count(*) FROM upload_events
        WHERE task_id IS NULL AND kind IN ('success','failure') AND {observed}
        """, log_params).fetchone()[0]
    return {
        "items": items, "total": total, "page": page, "page_size": page_size,
        "global_upload": global_upload(db, filters),
        "summary": {
            "resource_count": resource_count, "pending_qb": pending_qb,
            "task_capacity": {name: {
                "bytes": str(task_totals[name]) if task_totals[name + "_coverage"] else None,
                "known_tasks": task_totals[name + "_coverage"],
            } for name in BYTE_FIELDS},
            "upload": dict(upload), "upload_modes": dict(count_formats),
            "upload_rate": {"numerator": upload["SUCCESS"], "denominator": upload["SUCCESS"] + upload["FAILED"]},
            "instant_rate": {"numerator": 0, "denominator": 0},
            "video_upload_rate": {"numerator": video_upload["SUCCESS"],
                                  "denominator": video_upload["SUCCESS"] + video_upload["FAILED"]},
            "estimated_bytes": str(sums["estimated_bytes"] + sums["remainder"] // 1000000)
            if sums["estimates"] else None,
            "unknown_tasks": len(unknown_tasks), "unknown_bytes": str(sums["unknown_bytes"]),
            "attributed_intervals": sums["estimates"],
            "unknown_size_intervals": sums["unknown_size_intervals"],
            "baseline_bytes": str(sums["baseline_bytes"]) if sums["baseline_observations"] else None,
            "estimated_reason": estimate_reason,
            "download_increment_bytes": str(measured_increment) if measured_intervals else None,
            "download_increment_intervals": measured_intervals,
            "download_increment_unknown_intervals": unavailable_intervals,
            "free_bytes": str(sums["free_bytes"]), "discounted_bytes": str(sums["discounted_bytes"]),
            "actual_billed_bytes": None, "verified_cloud_bytes": None,
        },
        "coverage": {
            "open_gaps": db.execute("SELECT count(*) FROM source_gaps WHERE resolved_at IS NULL").fetchone()[0],
            "unassigned_upload_events": unassigned,
            "log_events": log_kinds,
            "gaps": [dict(row) for row in db.execute("""
                SELECT source, reason, first_seen, last_seen FROM source_gaps
                WHERE resolved_at IS NULL ORDER BY last_seen DESC,id DESC LIMIT 20
                """)],
        },
    }


def _task_upload(db: sqlite3.Connection, task_id: int, revision: int, has_source: bool) -> str:
    rows = db.execute(
        f"SELECT name, selected, upload_result FROM ({_files(has_source)}) WHERE task_id=? AND revision=?",
        (task_id, revision),
    ).fetchall()
    videos = [row for row in rows if file_role(row["name"]) == "video"]
    required = [row["upload_result"] for row in videos if row["selected"] == 1]
    if any(row["selected"] is None for row in videos):
        return "UNKNOWN"
    if not required:
        return "NOT_REQUIRED" if rows else "UNKNOWN"
    if all(result == "SUCCESS" for result in required):
        return "ALL_OBSERVED_SUCCESS"
    if "FAILED" in required:
        return "FAILED"
    if "SUCCESS" in required:
        return "PARTIAL"
    if "UPLOADING" in required:
        return "UPLOADING"
    if "TIMED_OUT" in required:
        return "TIMED_OUT"
    if all(result == "PENDING" for result in required):
        return "PENDING"
    if all(result == "NO_SOURCE" for result in required):
        return "NO_SOURCE"
    return "UNKNOWN"


def file_page(db: sqlite3.Connection, task_id: int, page: int, page_size: int, has_source: bool = True) -> dict | None:
    task = db.execute(f"SELECT * FROM ({TASKS}) WHERE id=?", (task_id,)).fetchone()
    if task is None:
        return None
    identity = (task_id, task["revision"])
    total = db.execute("SELECT count(*) FROM task_files WHERE task_id=? AND revision=?", identity).fetchone()[0]
    rows = db.execute(
        f"SELECT * FROM ({_files(has_source)}) WHERE task_id=? AND revision=? ORDER BY name,file_key LIMIT ? OFFSET ?",
        (*identity, page_size, (page - 1) * page_size),
    )
    task_data = _bytes(dict(task))
    decorate_task(db, task_data)
    task_data["upload_summary"] = _task_upload(db, task_id, task["revision"], has_source)
    events = {row["kind"]: row["observed"] for row in db.execute("""
        SELECT kind,max(occurred_at) AS observed FROM upload_events
        WHERE task_id=? AND revision=? AND kind IN ('strm','delete_intent','success','failure','begin','metadata')
        GROUP BY kind
    """, identity)}
    task_data["events"] = events
    return {
        "task": task_data, "total": total, "page": page, "page_size": page_size,
        "items": [{**_bytes(dict(row), ("size",)), "role": file_role(row["name"])} for row in rows],
    }



def global_upload(db, filters):
    params = []
    time_filter = _time_clause("COALESCE(ended_at,started_at)", filters, params)
    totals = Counter()
    modes = Counter()
    associated = unassigned = 0
    for row in db.execute(f"""
        SELECT src,result,mode,task_id,COALESCE(ended_at,started_at) AS occurred
        FROM upload_attempts WHERE {time_filter}
    """, params):
        if not row["src"] or file_role(row["src"]) != "video":
            continue
        totals[row["result"]] += 1
        if row["result"] in {"SUCCESS", "FAILED"}:
            associated += row["task_id"] is not None
            unassigned += row["task_id"] is None
        if row["result"] == "SUCCESS":
            modes["NORMAL" if row["mode"] == "NORMAL" else "UNKNOWN"] += 1
    event_params = []
    event_filter = _time_clause("occurred_at", filters, event_params)
    evidence = Counter(dict(db.execute(f"""
        SELECT kind,count(*) FROM upload_events
        WHERE kind IN ('instant','normal_to_instant','redirect_resolved','redirect_address') AND {event_filter}
        GROUP BY kind
    """, event_params)))
    independent = evidence["instant"] + evidence["normal_to_instant"]
    return {"attempts": sum(totals.values()), "results": dict(totals), "modes": dict(modes),
            "success_rate": {"numerator": totals["SUCCESS"], "denominator": totals["SUCCESS"] + totals["FAILED"]},
            "instant_evidence": independent, "linked_terminals": associated, "unassigned_terminals": unassigned,
            "instant_markers": evidence["instant"], "converted_markers": evidence["normal_to_instant"],
            "redirect_markers": evidence["redirect_resolved"] + evidence["redirect_address"],
            "unique_files": None, "confirmed_bytes": None,
            "window": {"start": filters.start, "end": filters.end},
            "open_gaps": db.execute("SELECT COUNT(*) FROM source_gaps WHERE resolved_at IS NULL").fetchone()[0]}

def log_events(db: sqlite3.Connection, filters: Filters, page: int, page_size: int, unassigned: bool, search: str = "") -> dict:
    parameters = []
    observed = _time_clause("occurred_at", filters, parameters)
    clause = f"WHERE ({observed})"
    if unassigned:
        clause += " AND task_id IS NULL"
    if search:
        clause += " AND (instr(lower(COALESCE(src,'')),lower(?))>0 OR instr(lower(COALESCE(dest,'')),lower(?))>0 OR instr(lower(COALESCE(name,'')),lower(?))>0)"
        parameters.extend([search] * 3)
    columns = "id, source, kind, occurred_at, src, dest, name, task_id"
    items = db.execute(
        f"SELECT {columns} FROM upload_events {clause} ORDER BY occurred_at DESC,id DESC LIMIT ? OFFSET ?",
        (*parameters, page_size, (page - 1) * page_size),
    )
    total = db.execute(f"SELECT count(*) FROM upload_events {clause}", parameters).fetchone()[0]
    return {"items": [dict(row) for row in items], "total": total, "page": page, "page_size": page_size}
