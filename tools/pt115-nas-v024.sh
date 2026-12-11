#!/usr/bin/env bash
# 在飞牛 NAS 本机执行。仅操作指定 MoviePilot 容器中的 PT115 实例。
set +x
set -euo pipefail
umask 077
container=${MP_CONTAINER:-moviepilot}
plugin_dir=${MP_PT115_PLUGIN_DIR:-/app/app/plugins/pt115orchestrator}
db=/config/plugins/PT115Orchestrator/pt115.sqlite3
log=/config/logs/plugins/p115strmhelper.log
port=${MP_API_PORT:-3001}
api_prefix=${MP_API_PREFIX:-/api/v1}
id=PT115Orchestrator
temporary=
payload=
backup_in_progress=
cleanup() {
    local rc=$?
    if [[ -n "$backup_in_progress" ]]; then
        printf '备份未完成，禁止用于升级或回滚：%s\n' "$backup_in_progress" >&2
    fi
    if [[ -n "$payload" ]]; then rm -f -- "$payload" || true; fi
    if [[ -n "$temporary" ]]; then
        docker exec "$container" python3 -c "import shutil,sys; shutil.rmtree(sys.argv[1])" "$temporary" >/dev/null 2>&1 || true
    fi
    return "$rc"
}
trap cleanup EXIT
trap 'printf "\n操作已中断，宿主可能已经安装完成；请先运行 verify 核对版本、库版本和日志状态。\n" >&2; exit 130' INT
trap 'exit 143' TERM

docker_ready() {
    local reason
    if ! command -v docker >/dev/null; then
        printf '未找到 Docker 命令。请在飞牛 NAS 主机执行。\n' >&2
        return 1
    fi
    if ! reason=$(docker info --format '{{.ServerVersion}}' 2>&1); then
        case "${reason,,}" in
            *permission*|*denied*|*unauthorized*)
                printf 'Docker 权限不足，请用 sudo bash %s 重新执行。\n' "$0" >&2 ;;
            *) printf '无法连接 Docker 服务，请检查 Docker 是否已启动、容器所在主机是否正确。\n' >&2 ;;
        esac
        return 1
    fi
}

read -r -d '' json_contract <<'PY' || true
import http.client
import json
import sys
import urllib.error
import urllib.request

fields = {
    "enabled": bool, "downloaders": str, "history_days": int,
    "poll_seconds": int, "path_maps": str, "upload_logs": str,
}
optional = {
    "mp_history": bool, "history_enabled": bool, "qb_enabled": bool,
    "logs_enabled": bool, "upload_enabled": bool, "cloud_enabled": bool,
    "log_timezone": str, "cloud_native": bool, "cloud_native_rpm": int, "cloud_roots_json": str, "cloud_strm_origin": str,
}
envelope = {"success", "message", "data"}


def fail(message):
    raise SystemExit(message)


def parse(raw, label):
    def invalid_constant(_):
        raise ValueError()
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError()
        return result
    try:
        return json.loads(raw, parse_constant=invalid_constant, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        fail(f"{label}：无效 JSON（或含重复字段）")


def configuration(value, label):
    if not isinstance(value, dict) or envelope.intersection(value):
        fail(f"{label}：需要实际配置字典，不能包含 success/message/data")
    for field, expectation in fields.items():
        if field not in value:
            fail(f"{label}：缺少配置字段 {field}")
        if type(value[field]) is not expectation:
            fail(f"{label}：配置字段 {field} 必须是 {expectation.__name__}")
    for field, expectation in optional.items():
        if field in value and type(value[field]) is not expectation:
            fail(f"{label}：配置字段 {field} 必须是 {expectation.__name__}")
    return value


def output(value):
    json.dump(value, sys.stdout, ensure_ascii=False, indent=2, allow_nan=False)
    print()


mode = sys.argv[1]
if mode in {"saved", "disabled", "original"}:
    label = "本地配置备份"
    cfg = configuration(parse(sys.stdin.buffer.read(), label), label)
    if mode == "disabled":
        cfg["enabled"] = False
    if mode != "saved":
        cfg["cloud_enabled"] = False
        cfg["cloud_native"] = False
    cfg["cloud_strm_probe"] = False
    output(cfg)
    raise SystemExit(0)

kind, port, path, method = sys.argv[2:]
label = f"MoviePilot {method} {path}"
token = sys.stdin.buffer.readline().strip()
body = sys.stdin.buffer.read()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


try:
    if not token:
        fail(f"{label}：管理员 Bearer Token 为空")
    request = urllib.request.Request(
        f"http://127.0.0.1:{int(port)}{path}", data=body or None, method=method,
        headers={"Authorization": f"Bearer {token.decode('ascii')}", "Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=90) as response:
        raw = response.read(4 * 1024 * 1024 + 1)
except urllib.error.HTTPError as error:
    fail(f"{label}：HTTP {error.code}，请核对宿主状态、路由和管理员权限")
except (urllib.error.URLError, OSError, http.client.HTTPException):
    fail(f"{label}：连接或读取 HTTP 响应失败")
except (ValueError, UnicodeError):
    fail(f"{label}：端口、路由或授权头格式无效")
if len(raw) > 4 * 1024 * 1024:
    fail(f"{label}：响应超出大小限制")
value = parse(raw, label)
if not isinstance(value, dict):
    fail(f"{label}：响应必须是 JSON 对象")

wrapped = bool(envelope.intersection(value))
if wrapped:
    if type(value.get("success")) is not bool:
        fail(f"{label}：响应包装缺少布尔型 success")
    if not value["success"]:
        fail(f"{label}：宿主返回 success=false，请查阅 MoviePilot 中对应操作的错误")
    if not isinstance(value.get("message"), str):
        fail(f"{label}：响应包装缺少字符串型 message")
    if "data" not in value:
        fail(f"{label}：响应包装缺少 data")
    if set(value) != envelope:
        fail(f"{label}：响应包装含未声明字段")
    value = value["data"]

if token in raw:
    fail(f"{label}：响应包含授权凭据，已拒绝输出")
if kind == "config":
    output(configuration(value, label))
elif kind in {"empty", "install"}:
    if not wrapped:
        fail(f"{label}：操作响应缺少 success/message/data 包装")
    if kind == "empty" and value is not None:
        fail(f"{label}：该操作的 data 应为 null")
    if kind == "install":
        if not isinstance(value, dict) or type(value.get("restart_required")) is not bool:
            fail(f"{label}：安装响应 data 缺少布尔型 restart_required")
        if value["restart_required"]:
            fail(f"{label}：宿主要求重启方可完成安装；请先在 MoviePilot 确认状态")
    output({"success": True})
elif kind == "status":
    if not isinstance(value, dict) or not isinstance(value.get("status"), str):
        fail(f"{label}：状态响应缺少字符串型 status")
    output(value)
elif kind == "sources":
    if not isinstance(value, dict) or not isinstance(value.get("items"), list) or not all(
        isinstance(item, dict) for item in value["items"]
    ):
        fail(f"{label}：日志诊断响应缺少对象列表 items")
    output(value)
else:
    fail(f"{label}：未知响应类型")
PY

mp_api() {
    local kind=$1 method=$2 route=$3 body=${4:-}
    if [[ -z "${mp_bearer:-}" ]]; then
        if [[ -n "${MP_TOKEN_FILE:-}" ]]; then
            mp_bearer=$(cat "$MP_TOKEN_FILE")
        else
            IFS= read -rs -p 'MoviePilot 管理员 Bearer Token（输入隐藏）: ' mp_bearer </dev/tty
            printf '\n' >&2
        fi
        if [[ -z "$mp_bearer" ]]; then
            printf '管理员 Bearer Token 为空。\n' >&2
            return 1
        fi
    fi
    {
        printf '%s\n' "$mp_bearer"
        if [[ -n "$body" ]]; then cat "$body"; fi
    } | docker exec -i "$container" python3 -c "$json_contract" http "$kind" "$port" "$api_prefix/$route" "$method"
}

version() {
    docker exec "$container" python3 -c '
import ast, pathlib, sys
tree = ast.parse((pathlib.Path(sys.argv[1]) / "__init__.py").read_text())
for node in tree.body:
    if isinstance(node, ast.ClassDef) and node.name == "PT115Orchestrator":
        for statement in node.body:
            if isinstance(statement, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "plugin_version" for t in statement.targets):
                print(ast.literal_eval(statement.value))
                raise SystemExit(0)
raise SystemExit("无法核实 PT115 安装版本")
' "$plugin_dir"
}

snapshot() {
    docker exec "$container" python3 -c '
from contextlib import closing
from pathlib import Path
import shutil, sqlite3, sys, tempfile
p = Path(sys.argv[1])
with tempfile.TemporaryDirectory(prefix="pt115-snapshot-") as temp:
    target = Path(temp) / "snapshot.sqlite3"
    with closing(sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, timeout=10)) as src:
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst, pages=128, sleep=.05)
            assert dst.execute("PRAGMA user_version").fetchone()[0] in (5, 6), "需要升级前的 V5 或 V6 数据库"
            assert dst.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            assert not dst.execute("PRAGMA foreign_key_check").fetchall()
    with target.open("rb") as f:
        shutil.copyfileobj(f, sys.stdout.buffer)
' "$db"
}

inspect_db() {
    docker exec -i "$container" python3 -c '
from contextlib import closing
from pathlib import Path
import json, shutil, sqlite3, sys, tempfile
def inspect(p):
    with closing(sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.execute("BEGIN")
        totals = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                  for table in ("torrent_tasks", "task_files", "download_samples", "pt_usage",
                                "mp_observations", "upload_events", "upload_attempts", "source_streams", "cloud_scans", "cloud_objects")}
        print(json.dumps({"user_version": db.execute("PRAGMA user_version").fetchone()[0],
                          "quick_check": db.execute("PRAGMA quick_check").fetchone()[0],
                          "counts": totals}, indent=2))
if sys.argv[1] == "snapshot-stdin":
    with tempfile.TemporaryDirectory(prefix="pt115-check-") as temp:
        path = Path(temp)/"snapshot.sqlite3"
        with path.open("wb") as file:
            shutil.copyfileobj(sys.stdin.buffer, file)
        inspect(path)
else:
    inspect(Path(sys.argv[1]))
' "${1:-$db}"
}

log_inventory() {
    docker exec "$container" python3 -c '
import json, pathlib, re, sys
p = pathlib.Path(sys.argv[1])
out = []
for item in p.parent.iterdir():
    if item.name == p.name or re.fullmatch(re.escape(p.name) + r"\.[1-9][0-9]{0,2}", item.name):
        try:
            s = item.lstat()
        except FileNotFoundError:
            continue
        out.append(dict(path=str(item), device=s.st_dev, inode=s.st_ino, size=s.st_size, modified_ns=s.st_mtime_ns))
print(json.dumps(sorted(out, key=lambda x: x["path"]), indent=2, ensure_ascii=False))
' "$log"
}

check_backup() {
    local directory=$1
    if [[ ! -d "$directory" || ! -f "$directory/BACKUP_COMPLETE" || -e "$directory/BACKUP_INCOMPLETE" ||
          ! -s "$directory/SHA256SUMS" || ! -s "$directory/pt115-config.json" ||
          ! -s "$directory/pt115-before.sqlite3" || ! -f "$directory/plugin/__init__.py" ||
          ! -f "$directory/PLUGIN_VERSION" ]]; then
        printf '备份目录缺少 完成标记或必需文件，禁止用于升级或回滚：%s\n' "$directory" >&2
        return 1
    fi
    ( cd "$directory"; sha256sum --quiet -c SHA256SUMS ) || return 1
    if [[ "$(cat "$directory/PLUGIN_VERSION")" != 0.2.2 && "$(cat "$directory/PLUGIN_VERSION")" != 0.2.3 ]]; then
        printf '备份版本必须为 0.2.2 或 0.2.3。\n' >&2
        return 1
    fi
    docker exec -i "$container" python3 -c "$json_contract" saved <"$directory/pt115-config.json" >/dev/null
}

save_config() {
    local mode=$1 dir=$2
    check_backup "$dir" || return 1
    payload=$(mktemp)
    chmod 600 "$payload"
    docker exec -i "$container" python3 -c "$json_contract" "$mode" <"$dir/pt115-config.json" >"$payload"
    mp_api empty PUT "plugin/$id" "$payload"
    rm -f -- "$payload"
    payload=
}

case "${1:-}" in
    backup|upgrade|enable|verify|rollback) docker_ready ;;
esac

case "${1:-}" in
backup)
    current=$(version)
    [[ "$current" == 0.2.2 || "$current" == 0.2.3 ]]
    dir=$(mktemp -d "${2:-$PWD}/pt115-v024-backup.XXXXXXXX")
    backup_in_progress=$dir
    printf '%s\n' '备份未完成，禁止用于升级或回滚。' >"$dir/BACKUP_INCOMPLETE"
    printf '%s\n' "$current" >"$dir/PLUGIN_VERSION"
    mp_api config GET "plugin/$id" >"$dir/pt115-config.json"
    snapshot >"$dir/pt115-before.sqlite3"
    log_inventory >"$dir/assistant-log-inventory.json"
    mkdir "$dir/plugin"
    docker cp "$container:$plugin_dir/." "$dir/plugin/"
    inspect_db snapshot-stdin <"$dir/pt115-before.sqlite3" >"$dir/observed-before.json"
    docker exec -i "$container" python3 -c '
import json, sys
assert json.load(sys.stdin)["user_version"] == {"0.2.2": 5, "0.2.3": 6}[sys.argv[1]], "插件与快照版本不对应"
' "$current" <"$dir/observed-before.json"
    (
        cd "$dir"
        find plugin -type f -print0 | sort -z | xargs -0 sha256sum
        sha256sum PLUGIN_VERSION pt115-config.json pt115-before.sqlite3 assistant-log-inventory.json observed-before.json
    ) >"$dir/SHA256SUMS"
    [[ -s "$dir/pt115-before.sqlite3" && -f "$dir/plugin/__init__.py" ]]
    ( cd "$dir"; sha256sum --quiet -c SHA256SUMS )
    printf '%s\n' 'PT115 一致性备份完成' >"$dir/BACKUP_INCOMPLETE"
    mv -- "$dir/BACKUP_INCOMPLETE" "$dir/BACKUP_COMPLETE"
    backup_in_progress=
    printf '一致性备份已完成：%s\n' "$dir"
    ;;
upgrade)
    dir=${2:?需要备份目录}
    check_backup "$dir"
    current=$(version)
    if [[ "$current" == 0.2.4 ]]; then
        printf '磁盘已是 0.2.4，跳过安装。请执行 verify 检查数据库与采集状态。\n'
        exit 0
    fi
    if [[ "$current" != "$(cat "$dir/PLUGIN_VERSION")" ]]; then
        printf '当前版本 %s 与备份中的版本不符。\n' "$current" >&2
        exit 1
    fi
    repository=${3:?需要管理员已登记的独立本地候选仓绝对路径}
    bundle_dir=${4:?需要在 NAS 下载处核验的 SHA256SUMS 和候选 ZIP 目录}
    (cd "$bundle_dir" && sha256sum --strict -c SHA256SUMS)
    zipfile="$bundle_dir/MoviePilot-PT115-v0.2.4-candidate.zip"
    local_route=$(docker exec -i "$container" python3 -c '
from pathlib import Path
from urllib.parse import urlencode
from zipfile import ZipFile
import json, re, sys
root = Path(sys.argv[1])
assert re.fullmatch(r"/config/pt115-v024-candidate[.][a-zA-Z0-9_-]+", str(root))
assert root.is_dir() and root.resolve() == root
from io import BytesIO
with ZipFile(BytesIO(sys.stdin.buffer.read(16 * 1024 * 1024))) as package:
    names = package.namelist()
    assert len(set(names)) == len(names)
    assert all(name == "package.v3.json" or
               (name.startswith("plugins.v3/pt115orchestrator/") and
                all(x not in {"", ".", ".."} for x in name.split("/"))) for name in names)
    assert json.loads(package.read("package.v3.json"))["PT115Orchestrator"]["version"] == "0.2.4"
    assert all((root/name).is_file() and (root/name).resolve() == root/name
               and (root/name).read_bytes() == package.read(name) for name in names)
    assert {str(p.relative_to(root)) for p in root.rglob("*") if not p.is_dir()} == set(names)
print("plugin/install/PT115Orchestrator?" + urlencode({
    "repo_url": "local://PT115Orchestrator?" + urlencode({"path": str(root), "version":"v3"})}))
' "$repository" <"$zipfile")
    printf '[1/3] 保存停用观察配置并确认 SQLite 写锁已释放。\n'
    save_config disabled "$dir"
    docker exec "$container" python3 -c '
import fcntl, os, pathlib, sys
lock = pathlib.Path(sys.argv[1]).with_suffix(".lock")
with os.fdopen(os.open(lock, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600), "wb") as fd:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
' "$db"
    printf '[2/3] 请求宿主安装已绑定来源的候选版，最多等待 90 秒。\n'
    if ! mp_api install GET "$local_route"; then
        printf '安装未返回成功；先执行 verify，核对是否已实际写入新版本。\n' >&2
        exit 1
    fi
    current=$(version)
    if [[ "$current" != 0.2.4 ]]; then
        printf '宿主返回成功但实际版本为 %s；请核对市场索引及绑定来源。\n' "$current" >&2
        exit 1
    fi
    printf '[3/3] '
    printf '%s\n' '已安装 0.2.4。执行 enable 后按原配置恢复只读观察，云端索引保持关闭。'
    ;;
enable)
    dir=${2:?需要备份目录}
    [[ "$(version)" == 0.2.4 || "$(version)" == "$(cat "$dir/PLUGIN_VERSION")" ]]
    save_config original "$dir"
    ;;
verify)
    version
    inspect_db
    if [[ "$(version)" == 0.2.4 ]]; then
        mp_api status GET "plugin/$id/status"
        mp_api sources GET "plugin/$id/sources"
    fi
    ;;
rollback)
    dir=${2:?需要备份目录}
    check_backup "$dir"
    current=$(version)
    previous=$(cat "$dir/PLUGIN_VERSION")
    [[ "$current" == 0.2.4 || "$current" == "$previous" ]]
    save_config disabled "$dir"
    temporary=$(docker exec "$container" python3 -c 'import tempfile; print(tempfile.mkdtemp(prefix="pt115-rollback-"))')
    docker cp "$dir/pt115-before.sqlite3" "$container:$temporary/snapshot.sqlite3"
    docker cp "$dir/plugin" "$container:$temporary/plugin"
    docker exec "$container" python3 -c '
from contextlib import closing
from pathlib import Path
import ast, fcntl, os, shutil, sqlite3, stat, sys, tempfile
db, package, incoming = map(Path, sys.argv[1:4])
previous = sys.argv[4]
assert db.is_file() and package.is_dir() and not db.is_symlink() and not package.is_symlink()
assert all(not p.is_symlink() for p in (incoming/"plugin").rglob("*")), "原安装备份包含软链接"
tree = ast.parse((incoming/"plugin"/"__init__.py").read_text())
assert any(isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "plugin_version" for t in n.targets)
           and isinstance(n.value, ast.Constant) and n.value.value == previous for n in ast.walk(tree))
with os.fdopen(os.open(db.with_suffix(".lock"), os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600), "wb") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    db_stash = Path(tempfile.mkdtemp(prefix=".pt115-recovery-", dir=db.parent))
    pkg_stash = Path(tempfile.mkdtemp(prefix=".pt115-recovery-", dir=package.parent))
    staged_db, staged_package = db_stash/"restored.sqlite3", pkg_stash/"restored-package"
    with closing(sqlite3.connect((incoming/"snapshot.sqlite3").as_uri()+"?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(staged_db)) as dst:
            src.backup(dst)
            assert dst.execute("PRAGMA user_version").fetchone()[0] == {"0.2.2": 5, "0.2.3": 6}[previous]
            assert dst.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    shutil.copytree(incoming/"plugin", staged_package)
    for source, target in ((db, staged_db), (package, staged_package)):
        info = source.stat()
        paths = [target, *target.rglob("*")] if target.is_dir() else [target]
        for path in paths:
            observed = path.stat()
            if (observed.st_uid, observed.st_gid) != (info.st_uid, info.st_gid):
                os.chown(path, info.st_uid, info.st_gid)
        os.chmod(target, stat.S_IMODE(info.st_mode))
    # 保留被替换的安装目录和完整数据库文件组，若交换失败尝试恢复原路径。
    moved, installed = [], []
    try:
        for path in (db, Path(str(db)+"-wal"), Path(str(db)+"-shm"), package):
            if path.exists():
                saved = (pkg_stash if path == package else db_stash) / path.name
                path.rename(saved)
                moved.append((saved, path))
        for source, destination in ((staged_db, db), (staged_package, package)):
            source.rename(destination)
            installed.append((destination, source))
    except BaseException:
        for source, destination in reversed(installed):
            source.rename(destination)
        for source, destination in reversed(moved):
            source.rename(destination)
        raise
    print(f"升级时的 SQLite 文件组保存在 {db_stash}")
    print(f"升级时的安装目录保存在 {pkg_stash}")
' "$db" "$plugin_dir" "$temporary" "$previous"
    mp_api empty POST "plugin/reload/$id"
    [[ "$(version)" == "$previous" ]]
    inspect_db
    printf '已还原 %s 和迁移前数据库。复核后执行 enable，恢复只读观察。\n' "$previous"
    ;;
*)
    printf '%s\n' "用法：$0 backup [备份父目录] | upgrade 备份目录 已登记本地仓路径 ZIP目录 | enable 备份目录 | verify | rollback 备份目录" >&2
    exit 2
    ;;
esac
