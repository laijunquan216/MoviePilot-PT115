"""整包模拟目标和短期意向。没有文件操作或正式计划执行权限。"""
from collections import Counter
import hashlib
import json
from pathlib import PurePosixPath
import re
import unicodedata

from . import package_classification as classification
from .package_claims import claim_fingerprint


def valid(part: str) -> bool:
    return bool(part and part == part.strip() and not part.endswith(".")
                and len(part.encode()) <= 255 and not re.search(r'[\\/:*?"<>|\x00-\x1f]', part))


def safe_relative(value: str) -> bool:
    return (isinstance(value, str) and bool(value) and normalized(value).count("/") == value.count("/")
            and all(valid(p) and valid(normalized(p)) for p in value.split("/")))


def routes(raw: dict) -> dict:
    if type(raw) is not dict or raw.keys() - {*classification.GROUPS, "mapping", "priority", "rules"}:
        raise ValueError
    priority = raw.get("priority", classification.PRIORITY)
    mapping = raw.get("mapping", {})
    if (type(priority) is not list or not all(isinstance(v, str) for v in priority)
            or sorted(priority) != sorted(classification.PRIORITY)
            or type(mapping) is not dict or mapping.keys() - classification.DEFAULTS.keys()):
        raise ValueError
    groups = {k: raw[k] for k in classification.GROUPS if k in raw}
    for value in (*groups.values(), *mapping.values()):
        if (not isinstance(value, str) or len(value) > 160 or not all(map(valid, value.split("/")))
                or not all(map(valid, normalized(value).split("/"))) or normalized(value).count("/") != value.count("/")):
            raise ValueError
    return dict(groups, mapping=classification.DEFAULTS | mapping, priority=list(priority),
                rules=classification.rules(raw.get("rules", [])))


def formats() -> dict:
    try:
        from app.sdk.config import settings
        return dict(movie=settings.MOVIE_RENAME_FORMAT, tv=settings.TV_RENAME_FORMAT)
    except (ImportError, AttributeError):
        return {}


def render(template: str, values: dict) -> str:
    """只替换白名单字段及简单条件，不求值 Jinja 表达式。"""
    if len(template) > 1024:
        raise ValueError
    template = re.sub(r"{% if (\w+) %}([^%]*?){% endif %}",
                      lambda m: m[2] if values[m[1]] else "", template)
    if re.search(r"[{}]", re.sub(r"{{\s*\w+\s*}}", "", template)):
        raise ValueError
    return re.sub(r"{{\s*(\w+)\s*}}", lambda m: str(values[m[1]]), template)


def category(row: dict, custom: dict) -> str | None:
    return classification.classify(row, routes(custom))["folder"]


def target(row: dict, custom: dict, templates: dict) -> tuple[str, str, list]:
    return _target(row, routes(custom), templates)


def _target(row: dict, config: dict, templates: dict) -> tuple[str, str, list]:
    directory, name, issues = _base_target(row, config, templates)
    tags = row.get("suggestion", {}).get("version_tags", [])
    if name and tags:
        ext = PurePosixPath(name).suffix
        name = name[:-len(ext)] + " [" + " ".join(tags) + "]" + ext
        if not ext or not valid(name) or not valid(normalized(name)):
            return "", "", issues + ["版本名称非法或过长"]
    return directory, name, issues


def _base_target(row: dict, config: dict, templates: dict) -> tuple[str, str, list]:
    decision = row["classification"] = classification.classify(row, config)
    if not row["identity_confirmed"] or row["media_type"] not in ("movie", "tv") or not row["tmdb_id"]:
        return "", "", ["身份待确认"]
    best = row.get("selected_candidate") or row.get("recommendation") or {}
    native = "mp_name" in best and all(row[k] == best.get(k) for k in ("media_type", "tmdb_id", "year"))
    if "mp_status" in row and not native and row.get("source") != "manual":
        return "", "", ["缺少绑定身份的原生命名结果"]
    if "人工指定类型" in decision["basis"]:
        row["category_source"] = "管理员分类覆盖"
    if native:
        row["naming"] = "MP recommend_name"
        folder = best.get("mp_folder", row.get("mp_folder"))
        custom = any(b.startswith(("自定义", "人工指定")) for b in decision["basis"])
        rule = decision["rule"]
        custom |= rule in classification.DEFAULTS and config["mapping"][rule] != classification.DEFAULTS[rule]
        if folder and not custom:
            if not safe_relative(folder):
                return "", "", ["MP 分类目录非法"]
            decision.update(folder=folder, rule="mp", basis=["MP 生效分类目录"])
            row["category_source"] = "MP 生效分类目录"
        elif decision["folder"]:
            row["category_source"] = ("管理员分类覆盖" if "人工指定类型" in decision["basis"]
                                      else "自定义分类" if custom else "PT115 分类覆盖")
        if row.get("category_error") or best.get("category_error"):
            decision["conflicts"].append("MP 分类接口异常")
        if not decision["folder"]:
            return "", "", ["分类待确认", *decision["conflicts"]]
    folder = decision["folder"]
    issues = [] if folder else ["分类待确认"]
    issues.extend(decision["conflicts"])
    if row["status"] == "review":
        issues.append("整理保护待核")
    title = row["title"]
    base = f'{title} ({row["year"]})'
    ext = PurePosixPath(row["relative_path"]).suffix
    if native:
        name = best["mp_name"]
        if (not safe_relative(name) or not name.endswith(ext) or not ext
                or not PurePosixPath(name).name[:-len(ext)].strip()
                or re.search(r"(?i)passkey|password|token=|cookie=|[a-f0-9]{32}", name)):
            row["naming_error"] = best.get("naming_error") or ("模板返回空值" if not name else "路径、扩展名或敏感字段检查未通过")
            return "", "", issues + ["MP 命名为空或非法"]
        parts = name.split("/")
        return "/".join(["影视资源", folder or "待分类", *parts[:-1]]), parts[-1], issues
    # 使用 MP 两版默认规则中可离线确认的字段，不执行外部分类扩展。
    directory = f'影视资源/{folder or "待分类"}/{base}'
    if row["media_type"] == "tv":
        s, e = row["season"], row["episode"]
        directory += f"/Season {s}"
        name = f"{title} - S{s:02d}E{e:02d} - 第 {e} 集{ext}"
    else:
        height = row["traits"].get("height", [])
        name = base + (f" - {height[0]}p" if height else "") + ext
    if not valid(title) or not valid(normalized(title)) or not valid(base) or not valid(name):
        return "", "", ["目标名称非法或过长"]
    template = templates.get(row["media_type"])
    row["naming"] = "默认格式"
    if template:
        height = row["traits"].get("height", [])
        values = dict(title=title, year=row["year"], fileExt=ext, part="",
                      videoFormat=f"{height[0]}p" if height else "")
        if row["media_type"] == "tv":
            values.update(season=s, episode=e, season_episode=f"S{s:02d}E{e:02d}")
        try:
            parts = render(template, values).split("/")
            if not safe_relative("/".join(parts)) or not parts[-1].endswith(ext):
                raise ValueError
            directory = "/".join(["影视资源", folder or "待分类", *parts[:-1]])
            name = parts[-1]
            row["naming"] = "MP 命名规则"
        except (KeyError, ValueError):
            issues.append("MP 格式不支持，默认预览待核")
    return directory, name, issues


def normalized(path: str) -> str:
    return unicodedata.normalize("NFKC", path).casefold()


def build(report: dict, custom: dict, occupied: set[str]) -> None:
    custom = routes(custom)
    templates = formats()
    counts = Counter()
    for row in report["items"]:
        directory, filename, issues = _target(row, custom, templates)
        path = normalized(directory + "/" + filename) if filename else ""
        if path:
            counts[path] += 1
        row["target"] = dict(directory=directory, filename=filename, conflicts=issues, path=path)
    count = size = 0
    for row in report["items"]:
        dest = row["target"]
        path = dest["path"]
        if counts[path] > 1:
            dest["conflicts"].append("包内目标重名")
        if path in occupied:
            dest["conflicts"].append("正式库或其他计划已占用目标")
        suggestion = row["suggestion"]
        row["version_review"] = bool(row.get("version_review") or row.get("has_variant")
                                     or row.get("duplicates", {}).get("pending")
                                     or "version_year_review" in row["reasons"])
        if row.get("version_review"):
            dest["conflicts"].append("版本待复核")
        include = (suggestion["label"] in ("建议入库", "建议升级") and not dest["conflicts"]
                   and (not suggestion.get("protected") or suggestion.get("separate_add", False))
                   and bool(path))
        if dest["conflicts"]:
            suggestion["review"] = suggestion["manual_review"] = True
        dest.update(preview=bool(path), actual_eligible=False, included=include,
                    original=row["source_path"], location="/" + dest["directory"] + "/" + dest["filename"]
                    if path else "", cross_library=row.get("cross_library", "未完成跨库核验"))
        dest["bytes"] = row["quality"]["sources"]["index"]["size_bytes"][0] if include else 0
        count += int(include)
        size += dest["bytes"]
    report["simulation"] = dict(count=count, bytes=str(size), routes=custom, dry_run=True,
                                preview_count=sum(r["target"]["preview"] for r in report["items"]),
                                actual_eligible=False, library_covered=report["library_covered"])


def active(db, space: tuple, task: int, now: int) -> list:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='pkg_simulation'").fetchone():
        return []
    return db.execute("""SELECT a.snapshot_id,a.claims FROM pkg_simulation a
        JOIN pkg_snapshot s ON s.id=a.snapshot_id JOIN pkg_scope g ON g.id=s.grant_id
        WHERE g.scope_id=? AND g.account_generation=? AND g.revoked_at IS NULL
          AND s.package_id<>(SELECT package_id FROM pkg_snapshot WHERE id=?)
          AND a.created<=? AND a.created>? ORDER BY a.snapshot_id""",
                      (*space, task, now, now-1800000)).fetchall()


def save(db, report: dict, now: int) -> None:
    claims = []
    for row in report["items"]:
        dest = row["target"]
        digest = row.pop("_digest", None)
        if dest["included"]:
            claims.append([dest["path"], row["media_type"], row["tmdb_id"], row["year"],
                           row["season"], row["episode"],
                           claim_fingerprint("content", digest.lower(), dest["bytes"]) if digest else None])
    db.execute("""CREATE TABLE IF NOT EXISTS pkg_simulation(
        snapshot_id INTEGER PRIMARY KEY REFERENCES pkg_snapshot(id), created INTEGER NOT NULL,
        revision TEXT NOT NULL, claims TEXT NOT NULL)""")
    db.execute("""UPDATE pkg_simulation SET created=0 WHERE snapshot_id IN (
        SELECT id FROM pkg_snapshot WHERE package_id=(SELECT package_id FROM pkg_snapshot WHERE id=?))""",
               (report["task"],))
    db.execute("""INSERT INTO pkg_simulation VALUES(?,?,?,?) ON CONFLICT(snapshot_id)
        DO UPDATE SET created=excluded.created,revision=excluded.revision,claims=excluded.claims""",
               (report["task"], now, report["simulation"]["revision"], json.dumps(claims)))


def revision(report: dict) -> str:
    digest = hashlib.sha256()
    for block in json.JSONEncoder(sort_keys=True, ensure_ascii=False).iterencode(report):
        digest.update(block.encode())
    return digest.hexdigest()


def review_page(db, report: dict, filters: dict, batch: dict | None) -> None:
    """整包计算后筛选。意见只适用于同一份证据，不改变模拟建议和占用。"""
    task = report["task"]
    plan = report["simulation"]
    rows = report["items"]
    db.execute("""CREATE TABLE IF NOT EXISTS pkg_sim_opinion(
        snapshot_id INTEGER PRIMARY KEY REFERENCES pkg_snapshot(id),
        revision TEXT NOT NULL, serial INTEGER NOT NULL, decisions TEXT NOT NULL)""")
    old = db.execute("SELECT revision,serial,decisions FROM pkg_sim_opinion WHERE snapshot_id=?",
                     (task,)).fetchone()
    serial = old[1] if old else 0
    decisions = json.loads(old[2]) if old and old[0] == plan["revision"] else {}
    if batch is not None:
        ids = batch["ids"]
        if (set(batch) != {"revision", "serial", "ids", "decision"}
                or batch["revision"] != plan["revision"] or type(batch["serial"]) is not int
                or batch["serial"] != serial or batch["decision"] not in ("已核对", "需修订", "未审核")
                or not isinstance(ids, list) or not 1 <= len(ids) <= report["page_size"]
                or any(type(i) is not int for i in ids) or len(set(ids)) != len(ids)
                or not set(ids) <= {r["object_id"] for r in rows}):
            raise ValueError
        decisions.update({str(i): batch["decision"] for i in ids})
    if batch is not None or not old or old[0] != plan["revision"]:
        serial += 1
        db.execute("""INSERT INTO pkg_sim_opinion VALUES(?,?,?,?) ON CONFLICT(snapshot_id)
            DO UPDATE SET revision=excluded.revision,serial=excluded.serial,decisions=excluded.decisions""",
                   (task, plan["revision"], serial, json.dumps(decisions)))
    plan["serial"] = serial
    stats = dict(videos=len(rows), recognized=0, automatic=0, manual=0, failed=0, exact=0, versions=0,
                 recommended=0, upgrades=0, protected=0, pending=0, checked=0, revise=0)
    saved = 0
    groups = set()
    matched = []
    facets = {key: set() for key in ("identity", "quality", "suggestion", "review")}
    if not isinstance(filters, dict) or filters.keys() - facets.keys():
        raise ValueError
    for index, row in enumerate(rows):
        row["original_page"] = index // report["page_size"] + 1
        decision = row["decision"] = decisions.get(str(row["object_id"]), "未审核")
        label = row["suggestion"]["label"]
        ok = row["identity_confirmed"]
        pending = decision == "需修订" or (decision == "未审核" and row["suggestion"].get("manual_review", row["suggestion"]["review"]))
        stats["recognized" if ok else "failed"] += 1
        if ok:
            stats[row["identity_status"]] += 1
        stats["pending"] += pending
        stats["checked"] += decision == "已核对"
        stats["revise"] += decision == "需修订"
        stats["recommended"] += label == "建议入库"
        stats["upgrades"] += label == "建议升级"
        stats["protected"] += label == "保留特殊版本"
        dup = row["duplicates"]
        stats["versions"] += row["has_variant"]
        if "exact" in dup["kinds"]:
            stats["exact"] += 1
            size = row["quality"]["sources"]["index"].get("size_bytes", [0])[0]
            key = (row.get("_digest"), size)
            if key[0] and (key in groups or any(c["kind"] == "exact" and c["scope"] != "internal"
                                                for c in dup["counts"])):
                saved += size
            groups.add(key)
        quality = [str(h) + "P" for h in row["traits"].get("height", [])] or ["分辨率未知"]
        if row["quality"]["conflicts"]:
            quality.append("质量冲突")
        choices = dict(identity=["已识别" if ok else "待确认"], quality=quality,
                       suggestion=[label], review=[decision] + (["待人工确认"] if pending else []))
        if row["source"] == "manual":
            choices["identity"].append("人工纠错")
        for key, values in choices.items():
            facets[key].update(values)
        if all(value in choices[key] for key, value in filters.items()):
            matched.append(row)
    plan.update(stats=stats, saved_bytes=str(saved), facets={k: sorted(v) for k, v in facets.items()})
    report.update(total=len(matched), items=matched)
