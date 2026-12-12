sudo docker exec -i moviepilot python3 -IB - <<'PT115_DIAG'
"""只读 V7 诊断。只输出固定分类和数量，不加载插件或网络客户端。"""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path, PurePosixPath as P
import sqlite3
from time import monotonic

VIDEO = set(".mkv .mp4 .avi .ts .m2ts .mov .wmv .webm .iso .m4v .mpg .mpeg .rmvb .flv .vob".split())


def reader(path, deadline):
    db = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    db.set_progress_handler(lambda: int(monotonic() > deadline), 5000)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("BEGIN")
    return db


def mappings(path, deadline):
    try:
        with closing(reader(path, deadline)) as db:
            rows = db.execute("""SELECT json_extract(config_data,'$.path_maps')
                FROM plugininstance WHERE instance_id='PT115Orchestrator'
                AND source_plugin_id=instance_id""").fetchall()
        if len(rows) != 1 or not isinstance(rows[0][0], str) or len(rows[0][0]) > 8192:
            return None
        pairs = {}
        for line in rows[0][0].splitlines():
            if not line.strip():
                continue
            a, b = map(P, line.strip().split(" => "))
            if any(p.root != "/" or len(p.parts) < 2 or ".." in p.parts for p in (a, b)):
                return None
            if pairs.setdefault(a, b) != b:
                return None
        return sorted(pairs.items(), key=lambda pair: -len(pair[0].parts))
    except (OSError, sqlite3.Error, ValueError):
        return None


def analyze(db, maps, deadline=float("inf")):
    if db.execute("PRAGMA user_version").fetchone()[0] != 7:
        raise ValueError("schema")

    def mapped(value):
        p = P(value)
        for src, dst in maps or ():
            if p.is_relative_to(src):
                return str(dst / p.relative_to(src))
        return str(p)

    files, bridges = defaultdict(list), defaultdict(list)
    if maps is not None:
        for f in db.execute("""WITH samples AS (
            SELECT task_id,revision,min(observed_at) first_seen,max(id) last_id
            FROM download_samples GROUP BY task_id,revision),
            latest AS (SELECT task_id,max(last_id) lid FROM samples GROUP BY task_id),
            tasks AS (SELECT id,status,added_at,downloader,info_hash,
                 count(*) OVER(PARTITION BY downloader,info_hash) copies FROM torrent_tasks)
            SELECT f.task_id,f.file_key,f.revision,f.full_path,f.selected,t.*,s.first_seen,
                   s.last_id=l.lid current_rev FROM task_files f JOIN tasks t ON t.id=f.task_id
            LEFT JOIN samples s ON s.task_id=t.id AND s.revision=f.revision
            LEFT JOIN latest l ON l.task_id=t.id"""):
            if f["full_path"]:
                files[f["full_path"]].append(f)
        for m in db.execute("""SELECT src,dest,downloader,info_hash,occurred_at FROM mp_observations
                WHERE kind='transfer' AND success=1 AND src IS NOT NULL AND dest IS NOT NULL"""):
            for dest in {m["dest"], mapped(m["dest"])}:
                bridges[dest].append(m)

    def reasons(src, when):
        if when is None:
            return "无终态时间", {"无终态时间"}
        if maps is None:
            return "当前映射未知", {"当前映射未知"}
        target = mapped(src)
        hits, aliases, flags = set(), set(), set()
        if not files.get(target):
            flags.add("无直连文件")
        if not bridges.get(target):
            flags.add("缺成功整理桥")
        for m in [None, *bridges.get(target, ())]:
            paths = {target} if m is None else {m["src"], mapped(m["src"])}
            if m and not any(files.get(p) for p in paths):
                flags.add("整理源无任务文件")
            for path in paths:
                for f in files.get(path, ()):
                    if monotonic() > deadline:
                        raise TimeoutError
                    fails = set()
                    if f["status"] in ("MISSING", "ERROR") or not f["selected"]:
                        fails.add("任务不可用或未选择")
                    if not f["current_rev"]:
                        fails.add("非当前修订或缺样本")
                    seen = f["first_seen"] is not None and f["first_seen"] <= when
                    alias = False
                    if m:
                        alias = m["src"] != path or m["dest"] != target
                        stamp = m["occurred_at"]
                        if stamp is None or stamp > when:
                            fails.add("整理时间不符")
                        if any(m[k] is not None and m[k] != f[k] for k in ("downloader", "info_hash")):
                            fails.add("整理身份冲突")
                        if (f["revision"] == 1 and f["copies"] == 1 and stamp is not None
                                and f["added_at"] is not None and f["added_at"] <= stamp
                                and all(m[k] is not None and m[k] == f[k] for k in ("downloader", "info_hash"))):
                            seen = True
                    if not seen:
                        fails.add("历史观测不足")
                    flags.update(fails)
                    if not fails:
                        (aliases if alias else hits).add((f["task_id"], f["file_key"], f["revision"]))
        if len(aliases | hits) > 1 and aliases:
            flags.add("映射后候选冲突")
        if hits:
            main = "当前严格唯一" if len(hits) == 1 else "严格多候选"
        elif aliases:
            main = "仅映射后唯一" if len(aliases) == 1 else "映射后候选冲突"
        else:
            main = next(k for k in ("整理身份冲突", "整理时间不符", "历史观测不足", "非当前修订或缺样本",
                                    "任务不可用或未选择", "整理源无任务文件", "缺成功整理桥") if k in flags)
        return main, flags | {main}

    def driver(value):
        return value if value in ("P115Open", "P115Disk", "115") else "未知"

    markers, drivers, starts, names, primary, details, attempts = (Counter() for _ in range(7))
    for source, name, backend in db.execute("SELECT source,name,driver FROM upload_events WHERE kind='instant'"):
        markers[source, name] += 1
        drivers[driver(backend)] += 1
    for row in db.execute("""SELECT e.id,e.source,e.src,e.occurred_at,count(a.id) n,
            count(a.start_event_id) started,max(a.driver) backend
            FROM upload_events e LEFT JOIN upload_attempts a ON a.result_event_id=e.id
            WHERE e.kind IN ('success','failure') AND e.task_id IS NULL AND e.src IS NOT NULL
            GROUP BY e.id"""):
        if monotonic() > deadline:
            raise TimeoutError
        src = P(row["src"])
        if src.suffix.lower() not in VIDEO:
            continue
        main, flags = reasons(row["src"], row["occurred_at"])
        primary[main] += 1
        details.update(flags)
        starts["无对应尝试" if not row["n"] else "多次尝试" if row["n"] > 1 else
               "有开始记录" if row["started"] else "无开始记录"] += 1
        attempts[driver(row["backend"]) if row["n"] == 1 else "未知"] += 1
        names[("无", "单条", "多条")[min(2, markers[row["source"], src.name])]] += 1
    total = sum(primary.values())
    return {"schema": 7, "未归属视频终态": total, "符合270基线": total == 270,
            "当前映射条数": None if maps is None else len(maps), "历史映射": "未验证",
            "首要分类": primary, "多选线索含落选路径": details, "开始记录": starts,
            "终态对应尝试驱动": attempts, "全部类型秒传标记": sum(drivers.values()),
            "标记驱动": drivers, "同日志源同文件名标记数仅线索": names}


def run(config):
    deadline = monotonic() + 30
    maps = mappings(config / "user.db", deadline)
    with closing(reader(config / "plugins/PT115Orchestrator/pt115.sqlite3", deadline)) as db:
        return analyze(db, maps, deadline)


if __name__ == "__main__":
    try:
        print(json.dumps(run(Path("/config")), ensure_ascii=False, indent=2))
    except Exception as exc:
        raise SystemExit("只读诊断未完成，请核对 V7、挂载、读取权限和超时。" + type(exc).__name__) from None
PT115_DIAG
