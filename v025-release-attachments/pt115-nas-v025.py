#!/usr/bin/env python3
"""PT115 V7 持久候选仓换版。管理员在 NAS 宿主执行，仓及数据库操作限定 PT115。"""
import argparse
import ast
from contextlib import closing
import fcntl
import getpass
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import warnings
from urllib.error import HTTPError, URLError
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zipfile import ZipFile

PLUGIN = "PT115Orchestrator"
LOWER = PLUGIN.lower()
PREFIX = "plugins.v3/" + LOWER + "/"
BUNDLE = "MoviePilot-PT115-v0.2.5-candidate-r2.zip"
DIGEST = "c7cb96bfb855c17e24b22e33dc6f019638b4c31b8a383f0b6ebcbeddd0659eb6"
OLD_INIT = "e8298ee8148d83fcb62a065108aec586ce3ff34cfb92a5fe57632969545daab0"
HOST = {
    "version.py": "3b92e2d989c808505054817c65f5ecead8ac87e759ffa7e4bace312a4e0bfbc3",
    "app/startup/initializers/plugins.py": "393b874027ee0a54e1fc4c22a8797a0f118068e76c8b151f8640e800d41cf8de",
    "app/runtime/extensions/plugin/sync.py": "22ee81f5e584691cf433e12e8c0955cb9f3d1393d6b1058543576f9a022eba02",
    "app/application/plugin/admission.py": "2eea1283160f89eee606f7a24af226c31411078adb2075e0a7d90d8231c66d39",
    "app/adapters/external/plugin/client.py": "6e65b51918feecc8b2bb70f75c3433ddca6c13a4b3fbb726a968e525b684faf9",
    "app/adapters/system/plugin/package.py": "4e18ff00e1fe5436ed9b1c3af868234a83b78929ecd745c2f0fc5a2717f1a3f9",
    "app/api/endpoints/plugin.py": "8c6c2ee12ad553c0b030d432d29044cd9f0478faf65a6b7c7e4918b93ec2aa1a",
    "app/runtime/config.py": "b7d5c63c6b56f98de8157635199ff0ade0980784dd88411fd9517c50cdcda0f9",
}
APP = Path("/app")
CONFIG = Path("/config")
OLD_REPO = CONFIG / "pt115-persistent-v025-c90ae85ba021"
OLD_RECEIPT = "sha256:2c3384b14d928e889196d378fd21352c1b198aa0b0b7a22f60a21e16d2f13624"
OLD_TREE = "sha256:e34b84e5e1a2aad54a9e8cbcb041a4627f7fb175d62eba72ca9fb87dc07cc879"
REPO = CONFIG / ("pt115-persistent-v025-" + DIGEST[:12])
PAYLOAD = APP / "app/plugins" / LOWER
DATABASE = CONFIG / "plugins" / PLUGIN / "pt115.sqlite3"
SETTING = "PLUGIN_LOCAL_REPO_PATHS"
SETTING_URL = "/system/settings/describe/" + SETTING
PLUGIN_URL = "/plugin/" + PLUGIN
SOURCE_URL = "/plugin/source/" + PLUGIN
HELPER_URL = "/plugin/P115StrmHelper/get_status"
LOCAL_URL = "local://" + PLUGIN + "?" + urlencode({"path": str(REPO), "version": "v3"})
CONFIG_TYPES = {
    "enabled": bool, "downloaders": str, "history_days": int, "poll_seconds": int,
    "path_maps": str, "upload_logs": str, "cloud_enabled": bool, "cloud_native": bool,
    "cloud_strm_probe": bool, "cloud_roots_json": str, "cloud_native_rpm": int,
    "history_enabled": bool, "qb_enabled": bool, "logs_enabled": bool, "log_timezone": str,
}
HISTORY_KEYS = {
    "torrent_tasks": "id", "task_files": "task_id,file_key,revision",
    "download_samples": "id", "pt_usage": "sample_id",
    "mp_observations": "kind,record_key", "upload_events": "stream,byte_start",
    "upload_attempts": "id", "source_gaps": "id", "evidence": "source,event_key",
}
HOST_FIELDS = ("plugin_id", "trusted_source_type", "trusted_source_key", "binding_basis",
               "payload_source_type", "payload_source_key", "declared_version",
               "package_generation", "payload_receipt", "revision")


class Stop(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise Stop(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def exact(path):
    require(path.exists() and path.resolve(strict=True) == path, "路径缺失或含符号链接")
    return path


def bundle_files(data):
    require(sha(data) == DIGEST, "候选 ZIP SHA256 不符")
    with ZipFile(BytesIO(data)) as archive:
        names = archive.namelist()
        require(len(names) == len(set(names)) and all(
            name == "package.v3.json" or (name.startswith(PREFIX) and
                all(part not in {"", ".", ".."} for part in name.split("/")))
            for name in names), "候选 ZIP 路径不符")
        require(json.loads(archive.read("package.v3.json"))[PLUGIN]["version"] == "0.2.5.2",
                "候选市场版本不符")
        return {name: archive.read(name) for name in names}


def ignored_relative(path):
    return any(part in {"__pycache__", "node_modules", ".DS_Store"} or part.endswith(".pyc")
               for part in path.parts)


def payload_tree(root):
    result = {}
    exact(root)
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root)
        if ignored_relative(relative):
            continue
        require(not path.is_symlink() and (path.is_dir() or path.is_file()), "运行载荷中有异常文件")
        result[relative.as_posix()] = None if path.is_dir() else path.read_bytes()
    return result


def receipt(tree):
    digest = hashlib.sha256()
    for name, value in sorted(tree.items()):
        key = name.encode()
        digest.update(len(key).to_bytes(4, "big") + key)
        digest.update(b"D" if value is None else b"F" + value)
    return "sha256:" + digest.hexdigest()


def expected_tree(files):
    tree = {}
    for name, data in files.items():
        if name.startswith(PREFIX):
            rel = Path(name[len(PREFIX):])
            tree[rel.as_posix()] = data
            tree.update({parent.as_posix(): None for parent in rel.parents if parent != Path(".")})
    return tree


def app_version(path, key, classname=None):
    nodes = ast.parse(path).body
    if classname:
        nodes = next(node.body for node in nodes if isinstance(node, ast.ClassDef) and node.name == classname)
    return next(ast.literal_eval(node.value) for node in nodes if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == key for t in node.targets))


def health(db):
    require(db.execute("PRAGMA user_version").fetchone()[0] == 7, "数据库不是 V7")
    require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "V7 quick_check 失败")
    require(db.execute("PRAGMA foreign_key_check").fetchone() is None, "V7 foreign_key_check 失败")


# 与候选 scan_overview 与 duplicate_groups 的筛选语义一致。
ACTIVE_NATIVE = """
    FROM cloud_objects o JOIN cloud_native_scopes n ON n.scope_id=o.scope_id
    JOIN cloud_scope_accounts a ON a.scope_id=n.scope_id AND a.invalidated=0
    JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL
    JOIN cloud_revisions v ON v.id=p.revision_id
    LEFT JOIN cloud_native_checks d ON d.revision_id=v.id
    WHERE o.kind='file' AND EXISTS (
      SELECT 1 FROM cloud_memberships m JOIN cloud_roots r ON r.id=m.root_id
      WHERE m.object_id=o.id AND r.active=1
        AND (r.path='/' OR p.path=r.path OR substr(p.path,1,length(r.path)+1)=r.path||'/')
    )
"""
CLOUD_TABLES = (
    "cloud_roots", "cloud_scopes", "cloud_objects", "cloud_revisions", "cloud_paths",
    "cloud_memberships", "cloud_scans", "cloud_scan_dirs", "cloud_scan_entries", "cloud_links",
    "cloud_verifications", "cloud_media_facts", "cloud_scope_accounts", "cloud_native_scopes",
    "cloud_native_pages", "cloud_native_checks",
)


def cloud_report(db):
    health(db)
    scans = [list(row) for row in db.execute(
        "SELECT id,state,coverage_level,native_requests FROM cloud_scans ORDER BY id")]
    known = list(db.execute("SELECT COUNT(*),COALESCE(SUM(v.sha1 IS NOT NULL AND "
                           "d.outcome IS NOT 'mismatch'),0)" + ACTIVE_NATIVE).fetchone())
    duplicates = [row[0] for row in db.execute(
        "SELECT COUNT(*)" + ACTIVE_NATIVE + """
        AND v.sha1 IS NOT NULL AND v.size IS NOT NULL
        AND v.sha1_source IN ('host_u115_open_list','host_u115_open_detail')
        AND d.outcome IS NOT 'mismatch'
        GROUP BY n.scope_id,v.sha1,v.size HAVING COUNT(*)>1 ORDER BY 1
        """)]
    roots = [list(row) for row in db.execute("""
        SELECT r.path,r.provider_id,r.role,COALESCE(n.storage,c.storage),
               CASE WHEN n.scope_id IS NULL THEN 'public' ELSE 'native' END,
               (SELECT COUNT(*) FROM cloud_memberships m
                JOIN cloud_objects o ON o.id=m.object_id AND o.kind='file'
                JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL
                WHERE m.root_id=r.id
                  AND (r.path='/' OR substr(p.path,1,length(r.path)+1)=r.path||'/')),
               COALESCE((SELECT SUM(v.size) FROM cloud_memberships m
                  JOIN cloud_objects o ON o.id=m.object_id AND o.kind='file'
                  JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL
                  JOIN cloud_revisions v ON v.id=p.revision_id
                  WHERE m.root_id=r.id AND
                    (r.path='/' OR substr(p.path,1,length(r.path)+1)=r.path||'/')),0),
               r.strm_root
        FROM cloud_roots r JOIN cloud_scopes c ON c.id=r.scope_id
        LEFT JOIN cloud_native_scopes n ON n.scope_id=r.scope_id WHERE r.active=1 ORDER BY r.id
    """)]
    return {"schema": 7, "quick_check": "ok", "foreign_keys": "ok",
            "tables": db.execute("SELECT COUNT(*) FROM sqlite_schema WHERE type='table'").fetchone()[0],
            "scans": scans, "native_sha1": known, "duplicate_member_counts": duplicates, "roots": roots,
            "history_rows": {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                             for table in (*HISTORY_KEYS, "source_streams")}}


def read_db(path):
    return closing(sqlite3.connect(exact(path).as_uri() + "?mode=ro", uri=True, timeout=10))


def cursor_fields(name, old, new):
    suffix = name.rsplit(":", 1)[-1]
    result = {"category": suffix if suffix in {"pass", "request", "reconcile"} else "stream_or_pointer"}
    values = []
    for key, raw in (("before", old), ("after", new)):
        try:
            value = json.loads(raw)
            result[key] = "object" if isinstance(value, dict) else "scalar_or_array"
        except (ValueError, TypeError):
            value = None
            result[key] = "empty" if not raw else "opaque"
        values.append(value if isinstance(value, dict) else {})
    for key in ("offset", "generation"):
        first, last = (item.get(key) for item in values)
        if type(first) is int and type(last) is int:
            result[key] = "same" if first == last else "increased" if last > first else "decreased"
        else:
            result[key] = "not_comparable"
    return result


def cursor_compare(db):
    comparisons = {"unchanged": 0, "advanced": 0, "generation_changed": 0, "other_changed": 0}
    comparisons["field_changes"] = []
    for name, old, new in db.execute("""
        SELECT s.name,s.cursor,l.cursor FROM saved.source_streams s LEFT JOIN main.source_streams l USING(name)
        WHERE s.name LIKE '115:%'
    """):
        require(new is not None, "115 日志游标行丢失")
        if old == new:
            comparisons["unchanged"] += 1
            continue
        try:
            comparisons["field_changes"].append(cursor_fields(name, old, new))
            a, b = json.loads(old), json.loads(new)
        except (ValueError, TypeError):
            a = b = None
        if not all(isinstance(x, dict) and type(x.get("generation")) is int
                   and type(x.get("offset")) is int for x in (a, b)):
            comparisons["other_changed"] += 1
        elif a["generation"] != b["generation"]:
            require(b["generation"] > a["generation"], "115 日志游标代际回退")
            comparisons["generation_changed"] += 1
        else:
            require(b["offset"] >= a["offset"], "115 日志游标偏移回退")
            comparisons["advanced"] += 1
    return comparisons


def compare_snapshot(db, path):
    with read_db(path) as old:
        health(old)
    db.execute("ATTACH DATABASE ? AS saved", (path.as_uri() + "?mode=ro",))
    for table in CLOUD_TABLES:
        require(db.execute(f"SELECT * FROM saved.{table} EXCEPT SELECT * FROM main.{table}").fetchone()
                is None, f"历史索引内容变化，需人工核对 {table}")
    for table, keys in (*HISTORY_KEYS.items(), ("source_streams", "name")):
        require(db.execute(f"SELECT {keys} FROM saved.{table} EXCEPT SELECT {keys} FROM main.{table}").fetchone()
                is None, f"历史标识丢失 {table}")
    return {"cloud_tables_retained": len(CLOUD_TABLES), "history_key_tables_retained": len(HISTORY_KEYS),
            "cursors": cursor_compare(db)}


def snapshot(out):
    with tempfile.TemporaryDirectory(prefix="pt115-v7-copy-") as work:
        target = Path(work) / "snapshot.sqlite3"
        deadline = time.monotonic() + 150

        def progress(status, *_):
            require(time.monotonic() < deadline, "V7 一致性快照超时")

        with read_db(DATABASE) as db, closing(sqlite3.connect(target)) as backup:
            db.backup(backup, pages=256, progress=progress)
            health(backup)
            cloud_report(backup)
        with target.open("rb") as stream:
            shutil.copyfileobj(stream, out)


def host_state():
    hashes = {name: sha(exact(APP / name).read_bytes()) == expected for name, expected in HOST.items()}
    require(os.environ.get("DB_TYPE", "sqlite").lower() == "sqlite", "只支持宿主 SQLite 安装收据")
    with read_db(CONFIG / "user.db") as db:
        db.execute("BEGIN")
        row = db.execute(f"SELECT {','.join(HOST_FIELDS)} FROM pluginidentity WHERE normalized_plugin_id=?",
                         (LOWER,)).fetchone()
        transactions = db.execute("SELECT count(*) FROM plugininstallation WHERE lower(plugin_id)=?",
                                  (LOWER,)).fetchone()[0]
    tree = payload_tree(PAYLOAD)
    return {"fingerprints": hashes, "version": app_version(tree["__init__.py"], "plugin_version", PLUGIN),
            "init_sha256": sha(tree["__init__.py"]), "disk_receipt": receipt(tree),
            "identity": dict(zip(HOST_FIELDS, row)) if row else None, "pending_install": transactions,
            "settings_env": SETTING in os.environ,
            "helper_receipt": receipt(payload_tree(PAYLOAD.parent / "p115strmhelper"))}


def check_registered_paths(value):
    require(not {str(OLD_REPO), str(REPO)} <= set(value), "新旧候选仓不能同时登记")
    require(all(not path.is_symlink() and (path.is_dir() or path.is_file()) and
                not ignored_relative(path.relative_to(OLD_REPO)) for path in exact(OLD_REPO).rglob("*")),
            "旧持久仓存在未核实内容")
    require(receipt(payload_tree(exact(OLD_REPO))) == OLD_TREE, "旧持久候选仓整树不符")
    for raw in value:
        root = Path(raw)
        if not root.is_absolute():
            root = APP / root
        root = root.resolve(strict=True)
        require(root.is_dir(), "登记中有不可读本地仓")
        if root in (REPO, OLD_REPO):
            require(raw == str(root), "持久候选仓重复登记或使用别名")
            continue
        for manifest in (root / "package.json", *root.glob("package.v*.json")):
            if manifest.exists():
                data = json.loads(manifest.read_text())
                require(isinstance(data, dict) and all(key.lower() != LOWER for key in data),
                        "其他本地仓存在同 ID 候选")


def check_persistence(value):
    # MoviePilot 对该字段使用 python-dotenv set_key(quote_mode="always")。
    config_path = exact(CONFIG / "app.env")
    lines = [line.strip() for line in config_path.read_text().splitlines() if
             re.match(r"^\s*(?:export\s+)?" + SETTING + r"\s*=", line)]
    expected = SETTING + "='" + value.replace("'", "\\'") + "'"
    require(lines == [expected], "本地仓运行设置未按预期写入 /config/app.env")


def verify_repo(files):
    exact(REPO)
    tree = {}
    for path in REPO.rglob("*"):
        require(not path.is_symlink() and (path.is_dir() or path.is_file()), "持久仓有异常文件")
        if path.is_file():
            tree[path.relative_to(REPO).as_posix()] = path.read_bytes()
    require(tree == files, "持久仓内容与候选不一致")


def stage_repo(files):
    if os.path.lexists(REPO):
        verify_repo(files)
        return
    with tempfile.TemporaryDirectory(prefix=".pt115-recovery-stage-", dir=REPO.parent) as tmp:
        staged = Path(tmp) / "repo"
        staged.mkdir(mode=0o755)
        staged.chmod(0o755)
        for name, content in files.items():
            dest = staged / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            dest.chmod(0o644)
        for path in staged.rglob("*"):
            if path.is_dir():
                path.chmod(0o755)
        require(not os.path.lexists(REPO), "持久仓被并发创建")
        staged.rename(REPO)
    verify_repo(files)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def strict_json(data):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("JSON 有重复字段")
        return result

    def reject(_):
        raise ValueError("JSON 有非标准数值")

    return json.loads(data, object_pairs_hook=unique, parse_constant=reject)


# 沿用阶段 A r2 的按端点验证合同。安装和来源身份为 P0 工具额外使用的端点。
ENDPOINTS = {
    ("GET", "/plugin/runtime"): "runtime",
    ("GET", "/plugin/installed"): "installed",
    ("GET", SETTING_URL): "setting",
    ("POST", "/system/settings"): "setting_update",
    ("GET", HELPER_URL): "helper",
    ("GET", PLUGIN_URL): "config",
    ("GET", PLUGIN_URL + "/status"): "status",
    ("GET", PLUGIN_URL + "/cloud/scans"): "scans",
    ("GET", SOURCE_URL): "identity",
    ("GET", SOURCE_URL + "/options"): "options",
    ("GET", "/plugin/install/" + PLUGIN): "install",
}
PUBLIC_FIELDS = {
    "success", "message", "data", "detail", "code", "msg",
    "ready", "generation", "active_operation", "pending_count", "failed_count", "restart_required_plugin_ids",
    "gil_enabled_plugin_ids", "setting_key", "revision", "value", "setting", "changed",
    "enabled", "has_client", "running", "status", "collector", "configuration_error", "log_timezone", "sources",
    "roots", "scans", "native_enabled", "native_rpm", "native_sha1", "restart_required",
    "plugin_id", "trusted_source_type", "trusted_source_key", "payload_source_type", "payload_source_key",
    "binding_basis", "inventory_complete", "selection_status", "selection_reason", "identity", "candidates",
    *CONFIG_TYPES,
}


class ContractError(Stop):
    pass


def matches_contract(contract, value):
    if contract == "installed":
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    if not isinstance(value, dict):
        return False

    def types(fields):
        return all(key in value and type(value[key]) is kind for key, kind in fields.items())

    if contract == "runtime":
        return (types({"ready": bool, "pending_count": int, "failed_count": int,
                       "restart_required_plugin_ids": list})
                and "active_operation" in value and (value["active_operation"] is None
                or isinstance(value["active_operation"], (dict, str)))
                and all(isinstance(x, str) for x in value["restart_required_plugin_ids"]))
    if contract == "setting":
        return (value.get("setting_key") == SETTING and types({"revision": str}) and "value" in value
                and (value["value"] is None or isinstance(value["value"], str)))
    if contract == "setting_update":
        return (types({"changed": bool, "revision": str, "setting": dict})
                and value["setting"].get("setting_key") == SETTING)
    if contract == "helper":
        return types({"enabled": bool, "has_client": bool, "running": bool})
    if contract == "config":
        try:
            private_config(value)
        except (Stop, ValueError, RecursionError):
            return False
        return True
    if contract == "status":
        return (types({"status": str}) and all(key in value and (value[key] is None or isinstance(value[key], str))
                                             for key in ("configuration_error", "collector")))
    if contract == "scans":
        return (types({"enabled": bool, "scans": list})
                and all(isinstance(row, dict) and isinstance(row.get("state"), str) for row in value["scans"]))
    if contract == "identity":
        return (value.get("plugin_id") == PLUGIN
                and types({"trusted_source_type": str, "payload_source_type": str, "revision": int})
                and all(key in value and (value[key] is None or isinstance(value[key], str))
                        for key in ("trusted_source_key", "payload_source_key")))
    if contract == "options":
        return (types({"inventory_complete": bool, "candidates": list})
                and all(isinstance(row, dict) and isinstance(row.get("source_type"), str)
                        for row in value["candidates"]))
    if contract == "install":
        return types({"restart_required": bool})
    return False


def body_metadata(value):
    kinds = {dict: "object", list: "list", str: "string", bool: "boolean",
             int: "number", float: "number", type(None): "null"}
    fields = value if isinstance(value, dict) else {}
    return {"top_level_type": kinds[type(value)],
            "fields": sorted(fields.keys() & PUBLIC_FIELDS),
            "unlisted_field_count": len(fields.keys() - PUBLIC_FIELDS),
            "envelope_field_types": {key: kinds[type(fields[key])] for key in
                                     ("success", "message", "data", "detail", "code", "msg") if key in fields}}


def decode_api(contract, status, value, transport_error, audit):
    if status in {401, 403, 429}:
        raise ContractError({401: "authentication_required", 403: "administrator_required",
                             429: "rate_limited"}[status])
    if status is not None and status != 200:
        raise ContractError("http_error")
    if transport_error:
        raise ContractError(transport_error)
    if status != 200:
        raise ContractError("bridge_contract_invalid")

    payload, wrapper = value, "raw"
    if isinstance(value, dict) and "success" in value:
        audit["envelope"] = "moviepilot"
        if value["success"] is False:
            raise ContractError("moviepilot_business_failure")
        if (value["success"] is not True or "data" not in value or value.keys() - {"success", "message", "data"}
                or value.get("message") is not None and not isinstance(value["message"], str)):
            raise ContractError("moviepilot_envelope_invalid")
        payload, wrapper = value["data"], "moviepilot"
    if contract == "helper" and isinstance(payload, dict) and "code" in payload:
        audit["envelope"] = "p115" if wrapper == "raw" else "moviepilot+p115"
        if (type(payload["code"]) is not int or "data" not in payload or payload.keys() - {"code", "msg", "data"}
                or payload.get("msg") is not None and not isinstance(payload["msg"], str)):
            raise ContractError("helper_envelope_invalid")
        if payload["code"] != 0:
            raise ContractError("helper_business_failure")
        payload, wrapper = payload["data"], audit["envelope"]
    audit["envelope"] = wrapper
    audit["payload_structure"] = body_metadata(payload)
    if not matches_contract(contract, payload):
        raise ContractError("endpoint_payload_mismatch")
    audit["matched_contract"] = f"{wrapper}:{contract}"
    return payload


def response_packet(response, token):
    status = response.code
    retry = response.headers.get("Retry-After", "")
    retry = int(retry) if status == 429 and re.fullmatch(r"[0-9]{1,9}", retry) else None
    try:
        data = response.read(4 * 1024 * 1024 + 1)
    except TimeoutError:
        return status, None, "http_timeout", retry
    except (OSError, HTTPException):
        return status, None, "http_transport_error", retry
    if len(data) > 4 * 1024 * 1024 or token.encode() in data:
        return status, None, "response_blocked", retry
    try:
        return status, strict_json(data), None, retry
    except (ValueError, RecursionError):
        return status, None, "non_json_response", retry


def bridge():
    method, path, token, body = strict_json(sys.stdin.buffer.read())
    port = os.environ.get("PORT", "3001")
    if not port.isdigit() or not 0 < int(port) < 65536:
        return None, None, "invalid_api_port", None
    if (method, path.split("?", 1)[0]) not in ENDPOINTS:
        return None, None, "endpoint_not_registered", None
    request = Request(f"http://127.0.0.1:{port}/api/v1{path}", method=method,
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                      data=None if body is None else json.dumps(body).encode())
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        try:
            response = opener.open(request, timeout=100)
        except HTTPError as exc:
            response = exc
        with response:
            return response_packet(response, token)
    except TimeoutError:
        return None, None, "http_timeout", None
    except (URLError, OSError, HTTPException) as exc:
        reason = "http_timeout" if isinstance(getattr(exc, "reason", None), TimeoutError) else "http_transport_error"
        return None, None, reason, None


def container_main(action):
    if action == "api":
        print(json.dumps(bridge()))
    elif action == "host":
        print(json.dumps(host_state()))
    elif action == "config_paths":
        check_registered_paths(strict_json(sys.stdin.buffer.read()))
    elif action == "persistence":
        check_persistence(strict_json(sys.stdin.buffer.read()))
    elif action in {"stage_repo", "verify_repo"}:
        files = bundle_files(sys.stdin.buffer.read())
        (stage_repo if action == "stage_repo" else verify_repo)(files)
    elif action == "snapshot":
        snapshot(sys.stdout.buffer)
    elif action == "archive":
        payload_tree(PAYLOAD)
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
            archive.add(PAYLOAD, arcname=LOWER, filter=lambda entry: entry if
                        (entry.isfile() or entry.isdir()) and not ignored_relative(Path(entry.name)) else None)
    elif action in {"database", "compare"}:
        with tempfile.TemporaryDirectory(prefix="pt115-recovery-check-") as tmp:
            saved = Path(tmp) / "snapshot.sqlite3"
            if action == "compare":
                with saved.open("xb") as stream:
                    shutil.copyfileobj(sys.stdin.buffer, stream)
            with read_db(DATABASE) as db:
                db.execute("BEGIN")
                report = cloud_report(db)
                if action == "compare":
                    report["comparison"] = compare_snapshot(db, saved)
            print(json.dumps(report))
    else:
        raise Stop("未知容器操作")


def save(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def repository_paths(value):
    require(value is None or isinstance(value, str) and value == value.strip(), "本地仓配置格式异常")
    parts = value.split(",") if value else []
    require(all(item and item == item.strip() for item in parts) and len(parts) == len(set(parts)),
            "本地仓配置存在空项或重复")
    return parts


def private_config(data):
    required = ("enabled", "downloaders", "history_days", "poll_seconds", "path_maps", "upload_logs",
                "cloud_enabled", "cloud_native", "cloud_native_rpm", "cloud_roots_json")
    require(isinstance(data, dict) and all(k in data for k in required) and all(
        key not in data or type(data[key]) is kind for key, kind in CONFIG_TYPES.items()),
        "无法验证原 PT115 配置")
    roots = strict_json(data["cloud_roots_json"])
    require(isinstance(roots, list) and all(isinstance(x, dict) for x in roots), "原云端根配置异常")
    # 这里保留整个原配置，恢复工具不 PUT 配置。
    return data


class NAS:
    def __init__(self, token, bundle):
        self.token = token
        self.api_audit = []
        self.bundle = bundle
        self.expected_receipt = receipt(expected_tree(bundle_files(bundle)))
        self.code = Path(__file__).read_text()
        try:
            raw = subprocess.check_output(["docker", "inspect", "moviepilot"], stderr=subprocess.DEVNULL,
                                          timeout=15)
        except (OSError, subprocess.SubprocessError):
            raise Stop("无法读取 Docker，检查容器及权限，必要时使用 sudo") from None
        result, = json.loads(raw)
        require(result.get("State", {}).get("Running") is True
                and result.get("State", {}).get("Health", {}).get("Status") == "healthy",
                "MoviePilot 容器未处于 healthy")
        mounts = result.get("Mounts", [])
        require(any(m.get("Destination") == "/config" and m.get("RW") is True
                    and m.get("Type") in {"bind", "volume"} for m in mounts)
                and not any(m.get("Destination", "").startswith("/config/") for m in mounts),
                "无法证实 /config 持久化挂载边界")
        self.container = result["Id"]
        self.started_at = result["State"]["StartedAt"]

    def startup_trace(self):
        # 只输出固定证据项。宿主日志缺失时仍可用收据和文件哈希完成诊断。
        process = subprocess.Popen(
            ["docker", "logs", "--since", self.started_at, "--tail", "3000", self.container],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            raw, _ = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            return {"status": "unavailable"}
        if process.returncode:
            return {"status": "unavailable"}
        lines = raw.decode(errors="replace").splitlines()
        return {"status": "checked_last_3000_since_current_start",
                "plugin_sync_started": any("开始安装第三方插件" in line for line in lines),
                "pt115_sync_completed": any("PT115 自动化管理中心 同步成功" in line for line in lines)}

    def inside(self, action, *, data=None, stream=None, output=None, timeout=140):
        try:
            process = subprocess.run(
                ["docker", "exec", "-i", self.container, "python3", "-IB", "-c", self.code, "_inside", action],
                input=data, stdin=stream, stdout=output if output is not None else subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Stop(f"{action} 超时，宿主事务结果需实查") from None
        require(process.returncode == 0, process.stderr.decode(errors="replace").strip()
                if process.stderr.startswith(b"PT115: ") else f"容器步骤失败 {action}")
        return process.stdout

    def read(self, action):
        return strict_json(self.inside(action))

    def api(self, path, method="GET", body=None):
        endpoint = path.split("?", 1)[0]
        contract = ENDPOINTS.get((method, endpoint))
        require(contract is not None, "未登记的 HTTP 接口")
        audit = {"method": method, "path": "/api/v1" + endpoint, "http_status": None,
                 "expected_contract": contract, "matched_contract": None, "envelope": None,
                 "response_structure": None, "payload_structure": None, "failure": None}
        self.api_audit.append(audit)
        try:
            packet = strict_json(self.inside("api", data=json.dumps([method, path, self.token, body]).encode()))
            if not isinstance(packet, list) or len(packet) != 4:
                raise ContractError("bridge_contract_invalid")
            status, value, failure, retry = packet
            if (status is not None and (type(status) is not int or not 100 <= status <= 599)
                    or failure is not None and failure not in {"invalid_api_port", "endpoint_not_registered",
                          "response_blocked", "non_json_response", "http_timeout", "http_transport_error"}
                    or retry is not None and (type(retry) is not int or retry < 0 or status != 429)):
                raise ContractError("bridge_contract_invalid")
            audit["http_status"] = status
            audit["response_structure"] = None if failure else body_metadata(value)
            if retry is not None:
                audit["retry_after_seconds"] = retry
            return decode_api(contract, status, value, failure, audit)
        except ContractError as exc:
            audit["failure"] = str(exc)
        except Stop:
            audit["failure"] = "container_bridge_failed"
        except (ValueError, TypeError, RecursionError):
            audit["failure"] = "bridge_contract_invalid"
        if audit["failure"] == "authentication_required":
            raise Stop(f"HTTP 401 authentication_required {audit['path']}，请获取当前管理员令牌，在原状态目录重试当前阶段。重启后仅重试 verify-restart，无需重装或再次重启")
        raise Stop("HTTP 接口检查失败 " + json.dumps(audit, ensure_ascii=False)) from None

    def health(self, wait=False):
        for attempt in range(30 if wait else 1):
            runtime = self.api("/plugin/runtime")
            if (runtime.get("ready") is True and "active_operation" in runtime
                    and runtime["active_operation"] is None and runtime.get("pending_count") == 0
                    and runtime.get("failed_count") == 0 and not runtime.get("restart_required_plugin_ids")):
                break
            if wait:
                time.sleep(2)
        else:
            raise Stop("宿主插件事务未收敛或需要重启")
        membership = self.api("/plugin/installed")
        require(isinstance(membership, list) and all(isinstance(x, str) for x in membership),
                "宿主安装记录格式异常")
        require({LOWER, "p115strmhelper"} <= {x.lower() for x in membership}
                and not {"pt115hostprobe", "pt115hostprober3", "pt115hostprober4"} &
                {x.lower() for x in membership}, "插件安装记录不符合恢复前置条件")
        helper = self.api(HELPER_URL)
        result = {key: helper.get(key) for key in ("enabled", "has_client", "running")}
        require(all(type(x) is bool for x in result.values()) and result["running"],
                "115 助手状态无法确认或未运行")
        return result

    def setting(self):
        value = self.api(SETTING_URL)
        require(isinstance(value, dict) and value.get("setting_key") == SETTING
                and isinstance(value.get("revision"), str) and "value" in value, "本地仓设置响应不合法")
        repository_paths(value["value"])
        return value

    def inspect(self):
        helper = self.health()
        host = self.read("host")
        require(all(host["fingerprints"].values()) and not host["settings_env"] and host["pending_install"] == 0,
                "宿主指纹、环境变量覆盖或 PT115 安装事务未通过")
        identity = host["identity"]
        require(identity and identity["declared_version"] == host["version"]
                and identity["payload_receipt"] == host["disk_receipt"], "磁盘版本与宿主安装收据不一致")
        public = self.api(SOURCE_URL)
        require(all(public.get(k) == identity[k] for k in
                    ("trusted_source_type", "trusted_source_key", "payload_source_type", "revision")),
                "API 来源与数据库安装收据不一致")
        setting = self.setting()
        self.inside("config_paths", data=json.dumps(repository_paths(setting["value"])).encode())
        options = self.api(SOURCE_URL + "/options")
        require(options.get("inventory_complete") is True and isinstance(options.get("candidates"), list),
                "宿主当前来源候选库存不完整")
        return {"host": host, "config": private_config(self.api(PLUGIN_URL)),
                "helper": helper, "setting": setting, "options": options,
                "db": self.read("database"), "container": self.container, "started_at": self.started_at,
                "startup_trace": self.startup_trace()}

    def check_target(self, evidence):
        host = evidence["host"]
        require(host["version"] == "0.2.5.2" and host["disk_receipt"] == self.expected_receipt
                and host["identity"]["payload_source_type"] == "local", "未确认完整 V0.2.5 r2 本地载荷和安装收据")
        require(str(REPO) in repository_paths(evidence["setting"]["value"]), "持久候选仓未登记")
        self.inside("verify_repo", data=self.bundle)
        self.inside("persistence", data=json.dumps(evidence["setting"]["value"]).encode())
        local_candidate(evidence["options"])
        for _ in range(15):
            status = self.api(PLUGIN_URL + "/status")
            if status.get("collector") != "starting":
                break
            time.sleep(2)
        require(status.get("configuration_error") is None
                and status.get("remote_probe_policy") == "disabled_unverified_redirect"
                and status.get("status") == "configured"
                and (not evidence["config"]["enabled"] or status.get("collector") == "observing"),
                "PT115 V7 运行状态或采集器尚未就绪")
        scans = self.api(PLUGIN_URL + "/cloud/scans")
        require(isinstance(scans.get("scans"), list), "增强索引动态路由未就绪")
        return status.get("collector")


def local_candidate(options, version="0.2.5.2"):
    local = [row for row in options["candidates"] if row.get("source_type") == "local"]
    require(len(local) == 1 and local[0].get("package_generation") == "v3"
            and local[0].get("plugin_version") == version
            and local[0].get("repo_url") == f"local://{PLUGIN}?version=v3",
            f"无法确认唯一 {version} 本地来源")


def recovery_baseline(evidence):
    host, db, cfg = (evidence[key] for key in ("host", "db", "config"))
    identity = host["identity"]
    require(host["version"] == "0.2.5" and host["init_sha256"] == OLD_INIT
            and identity["trusted_source_type"] in {"official", "third_party"}
            and identity["payload_source_type"] == "local" and host["disk_receipt"] == OLD_RECEIPT,
            "当前载荷必须为已验证的 V0.2.5 本地候选")
    require(db["schema"] == 7 and db["tables"] == 27 and {row[0] for row in db["scans"]} >= set(range(1, 13)),
            "V7 表数或历史任务 #1 至 #12 不符")
    require(all(any(row[0] == task and row[1] == "complete" and row[2] == 3 for row in db["scans"])
                for task in (11, 12)), "任务 #11、#12 必须保留 C3")
    require(not any(row[1] in {"queued", "running"} for row in db["scans"]), "存在未结束的索引任务")
    roots = strict_json(cfg["cloud_roots_json"])
    by_root = {}
    for path, cid, role, storage, adapter, count, size, strm in db["roots"]:
        by_root.setdefault((path, cid, role, storage, strm), {})[adapter] = [count, size]
    require(len(roots) == 2 and len(by_root) == 2 and all(
        (root.get("path"), str(root.get("id")), root.get("role"), root.get("storage"), root.get("strm_root") or None) in by_root for root in roots),
        "两个现场索引根与原配置不能精确核对")
    require(sorted(group.get("native", [0, 0])[0] for group in by_root.values()) == [1, 201]
            and db["native_sha1"] == [202, 202] and db["duplicate_member_counts"] == [2]
            and cfg["cloud_enabled"] and cfg["cloud_native"] and cfg["cloud_native_rpm"] == 12,
            "现场增强索引容量、重复成员或配置基准不符")


def public_report(evidence):
    host, db = evidence["host"], evidence["db"]
    identity = host["identity"]
    return {"version": host["version"], "host_fingerprints": host["fingerprints"], "init_sha256": host["init_sha256"],
            "disk_receipt": host["disk_receipt"], "receipt_matches": identity["payload_receipt"] == host["disk_receipt"],
            "trusted_source_type": identity["trusted_source_type"], "payload_source_type": identity["payload_source_type"],
            "online_bound_versions": [row.get("plugin_version") for row in evidence["options"]["candidates"]
                                      if row.get("source_key") == identity["trusted_source_key"]
                                      and isinstance(row.get("plugin_version"), str)
                                      and re.fullmatch(r"[0-9A-Za-z.+_-]{1,48}", row["plugin_version"])],
            "identity_revision": identity["revision"], "startup_trace": evidence["startup_trace"],
            "persistent_repo_registered": str(REPO) in
            repository_paths(evidence["setting"]["value"]), "v7": {key: value for key, value in db.items() if key != "roots"},
            "root_stats": [{"adapter": row[4], "files": row[5], "bytes": row[6]} for row in db["roots"]],
            "root_count_by_adapter": {name: sum(row[4] == name for row in db["roots"])
                                      for name in ("public", "native")}, "helper": evidence["helper"]}


def backup(nas, before, run):
    snapshot_file = run / "pt115-v7.sqlite3"
    for action, path in (("snapshot", snapshot_file), ("archive", run / "pt115-source-before.tar")):
        with path.open("xb") as stream:
            nas.inside(action, output=stream, timeout=180)
            stream.flush()
            os.fsync(stream.fileno())
    with read_db(snapshot_file) as db:
        require(cloud_report(db) == before["db"], "备份期间 V7 证据发生变化")
    with tarfile.open(run / "pt115-source-before.tar") as archive:
        files = {member.name[len(LOWER)+1:]: (None if member.isdir() else archive.extractfile(member).read())
                 for member in archive if member.name != LOWER}
    require(receipt(files) == before["host"]["disk_receipt"], "原源码备份和原宿主收据不同")
    save(run / "before-private.json", before)
    save(run / "backup-complete.json", {p.name: file_sha(p) for p in run.iterdir() if p.is_file()})


def file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_backup(run):
    marker = strict_json((run / "backup-complete.json").read_bytes())
    for name in ("pt115-v7.sqlite3", "pt115-source-before.tar", "before-private.json"):
        require(marker.get(name) == file_sha(run / name), "恢复事务备份散列不符")
    return strict_json((run / "before-private.json").read_bytes())


def installed_matches(nas, before, after, run):
    nas.check_target(after)
    require(after["host"]["identity"]["revision"] > before["host"]["identity"]["revision"], "安装收据未换版")
    require(repository_paths(after["setting"]["value"]) == [
        str(REPO) if path == str(OLD_REPO) else path for path in repository_paths(before["setting"]["value"])
    ], "候选仓以外的登记发生变化")
    require(before["config"] == after["config"], "正式 PT115 原配置发生变化")
    require(before["helper"] == after["helper"] and before["host"]["helper_receipt"] == after["host"]["helper_receipt"],
            "115 助手状态或载荷发生变化")
    for field in ("trusted_source_type", "trusted_source_key"):
        require(before["host"]["identity"][field] == after["host"]["identity"][field], "在线可信来源发生变化")
    require(before["db"]["roots"] == after["db"]["roots"]
            and before["db"]["native_sha1"] == after["db"]["native_sha1"]
            and before["db"]["duplicate_member_counts"] == after["db"]["duplicate_member_counts"],
            "现有索引根、SHA1 或重复证据发生变化")
    with (run / "pt115-v7.sqlite3").open("rb") as snapshot_stream:
        return strict_json(nas.inside("compare", stream=snapshot_stream, timeout=180))["comparison"]


def recover(nas, run, evidence, before):
    require(evidence["container"] == before["container"] and evidence["config"] == before["config"],
            "恢复事务容器或原配置已改变")
    original = repository_paths(before["setting"]["value"])
    require(str(OLD_REPO) in original and str(REPO) not in original, "原候选仓登记不符")
    desired = [str(REPO) if path == str(OLD_REPO) else path for path in original]
    paths = repository_paths(evidence["setting"]["value"])
    require(evidence["host"]["identity"] == before["host"]["identity"] or
            (paths == desired and evidence["host"]["disk_receipt"] == nas.expected_receipt), "安装身份发生并发变化")
    require(paths in (original, desired), "本地仓已发生其他改动，保留现场")
    require(evidence["host"]["version"] == "0.2.5" or
            evidence["host"]["disk_receipt"] == nas.expected_receipt, "恢复现场载荷已改变")
    if evidence["host"]["version"] == "0.2.5":
        recovery_baseline(evidence)
        require(evidence["started_at"] == before["started_at"], "升级期间宿主已经重启，请人工核对")
    def mark(phase):
        save(run / "journal.json", {"phase": phase})
    if (run / "after-private.json").exists():
        require(evidence["host"]["version"] == "0.2.5.2", "已验证的恢复后再次回退，保留现场并停止")
        comparison = installed_matches(nas, before, evidence, run)
        return {**public_report(evidence), "result": "already_upgraded", "comparison": comparison}
    mark("stage_repository")
    nas.inside("stage_repo", data=nas.bundle)
    current = nas.setting()
    require(current["revision"] == evidence["setting"]["revision"]
            and repository_paths(current["value"]) == paths, "仓配置已被并发更新")
    if paths != desired:
        require(current["revision"] == before["setting"]["revision"], "原仓登记版本已变化")
        mark("register_repository")
        nas.api("/system/settings", "POST", {"setting_key": SETTING, "value": ",".join(desired),
                "operation": "replace", "expected_revision": current["revision"]})
        nas.health(wait=True)
    registered = nas.setting()
    require(repository_paths(registered["value"]) == desired
            and registered["revision"] != before["setting"]["revision"], "持久仓登记未生效")
    nas.inside("persistence", data=json.dumps(",".join(desired)).encode())
    local_candidate(nas.api(SOURCE_URL + "/options"))
    if evidence["host"]["version"] == "0.2.5":
        require(nas.setting() == registered and nas.read("host")["identity"] == before["host"]["identity"],
                "安装前来源或身份已变化")
        nas.inside("verify_repo", data=nas.bundle)
        mark("host_install_requested")
        result = nas.api("/plugin/install/" + PLUGIN + "?" + urlencode({"repo_url": LOCAL_URL}))
        require(isinstance(result, dict) and result.get("restart_required") is False,
                "宿主安装未确认热生效，先核对事务和收据")
    mark("verify")
    nas.health(wait=True)
    after = nas.inspect()
    comparison = installed_matches(nas, before, after, run)
    if not (run / "after-private.json").exists():
        save(run / "after-private.json", after)
    mark("upgraded_waiting_for_restart_evidence")
    return {**public_report(after), "result": "upgraded_waiting_for_restart_evidence", "comparison": comparison}


def execute(main_args=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("diagnose", "upgrade", "verify", "verify-restart"))
    parser.add_argument("--bundle", type=Path, default=Path(BUNDLE))
    parser.add_argument("--state", required=True, type=Path)
    args = parser.parse_args(main_args)
    os.umask(0o077)
    run = args.state.absolute()
    if not run.exists():
        require(args.action in {"diagnose", "upgrade"}, "状态目录不存在")
        run.mkdir(mode=0o700)
    exact(run)
    require(run.is_dir() and run.stat().st_uid == os.geteuid() and run.stat().st_mode & 0o077 == 0,
            "状态目录必须归当前用户且权限为 0700")
    bundle = args.bundle.read_bytes()
    bundle_files(bundle)
    require(sys.stdin.isatty(), "需要交互终端隐藏输入管理员令牌")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            token = getpass.getpass("重启后请重新获取 MoviePilot 当前管理员令牌（隐藏输入）: ").strip()
        except (getpass.GetPassWarning, EOFError):
            raise Stop("无法隐藏输入，请使用交互 SSH 终端") from None
    require(bool(re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)), "管理员令牌格式无效")
    with (run / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("已有恢复工具使用此状态目录") from None
        nas = NAS(token, bundle)
        try:
            evidence = nas.inspect()
            report = public_report(evidence)
            if args.action == "diagnose":
                save(run / "diagnosis-private.json", evidence)
                report["result"] = "diagnosed"
                if evidence["host"]["version"] == "0.2.5":
                    recovery_baseline(evidence)
                    paths = repository_paths(evidence["setting"]["value"])
                    require(str(OLD_REPO) in paths and str(REPO) not in paths, "请核对原仓或继续中断事务")
                    local_candidate(evidence["options"], "0.2.5")
                    nas.inside("persistence", data=json.dumps(evidence["setting"]["value"]).encode())
                    report["upgrade_baseline_matches"] = True
            elif args.action == "upgrade":
                if not (run / "backup-complete.json").exists():
                    diagnosis = strict_json(exact(run / "diagnosis-private.json").read_bytes())
                    require(all(evidence[key] == diagnosis[key] for key in ("container", "started_at", "setting", "config", "host")),
                            "诊断后载荷、配置或容器发生变化，重新诊断")
                    require(not any((run / name).exists() for name in (
                        "pt115-v7.sqlite3", "pt115-source-before.tar", "before-private.json")),
                            "旧备份没有完成标记，请保留旧目录并使用新状态目录")
                    recovery_baseline(evidence)
                    paths = repository_paths(evidence["setting"]["value"])
                    require(str(OLD_REPO) in paths and str(REPO) not in paths, "请先确认原持久仓登记")
                    local_candidate(evidence["options"], "0.2.5")
                    nas.inside("persistence", data=json.dumps(evidence["setting"]["value"]).encode())
                    backup(nas, evidence, run)
                report = recover(nas, run, evidence, load_backup(run))
            else:
                before = load_backup(run)
                after = strict_json((run / "after-private.json").read_bytes())
                desired = repository_paths(after["setting"]["value"])
                require(repository_paths(evidence["setting"]["value"]) == desired, "本地仓清单已变化")
                comparison = installed_matches(nas, before, evidence, run)
                if args.action == "verify-restart":
                    require(evidence["setting"] == after["setting"], "重启后登记 revision 发生变化")
                    require(evidence["container"] == after["container"]
                            and evidence["started_at"] != after["started_at"],
                            "未观察到同一容器发生重启")
                    require(all(evidence["host"]["identity"][key] == after["host"]["identity"][key] for key in HOST_FIELDS)
                            and evidence["host"]["disk_receipt"] == after["host"]["disk_receipt"],
                            "重启后来源身份、收据或载荷发生变化")
                report.update(result=args.action + "_passed", comparison=comparison)
            save(run / (args.action + "-result.json"), report)
            print(json.dumps(report, ensure_ascii=False, indent=2))
        finally:
            save(run / ("api-contract-" + args.action + ".json"),
                 {"action": args.action, "requests": nas.api_audit})


def handle_interrupt(*_):
    raise Stop("操作中断。保留 V7、持久仓与事务记录，先执行 diagnose 再用原状态目录恢复")


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "_inside":
            container_main(sys.argv[2])
        else:
            signal.signal(signal.SIGTERM, handle_interrupt)
            signal.signal(signal.SIGINT, handle_interrupt)
            execute()
    except Stop as error:
        print(f"PT115: {error}", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, StopIteration, sqlite3.Error) as error:
        print(f"PT115: 检查失败 [{type(error).__name__}]，保留数据库和事务记录", file=sys.stderr)
        sys.exit(1)
