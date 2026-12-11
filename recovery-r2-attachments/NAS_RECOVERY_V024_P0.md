# V0.2.4 重启版本回退调查与 V7 恢复

**恢复 r2。本轮修复助手响应包装兼容。P0 保持发布阻塞。** 这是同一容器内的插件载荷替换。现场 SQLite 仍为 V7，版本存在本身不构成完整性结论。

## 根因与证据

1. 阶段 A r2 的 `start()` 热登记临时本地仓、通过公开安装 API 热装 V0.2.4，最后在 `finally` 恢复原本地仓设置并移除仓目录。随后的 `verify()` 检查同一进程的代码、配置和 V7 数据，缺少重启及最终来源收据对照。
2. MoviePilot V3.3.0 的 `admit_plugin_install()` 在安装本地载荷时保留原在线 `trusted_source_type/key`，并由 `build_identity()` 持久化 `payload_source_type=local`、声明版本和载荷收据。Release 参数供本次安装选包。查看固定版的 [source admission](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/application/plugin/admission.py)。
3. 下次启动的 `sync_plugins()` 迁移来源身份并调用 `_collect_online_restore_plugins()`。已安装且「本地载荷 + 可信在线来源」进入在线恢复集合。随后 `PluginSyncService.sync()` 从集合中排除仍在登记本地仓可见的插件。已撤仓的 PT115 继续进入在线安装，无需满足运行目录缺失条件。准入从已绑定在线来源选包，旧市场版本因此可以替换更高版本的本地载荷。普通已安装在线包的版本更新是另一条流程。查看 [启动初始化](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/startup/initializers/plugins.py)、[启动同步](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/runtime/extensions/plugin/sync.py) 和 [来源选择](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/application/plugin/source.py)。
4. GitHub 在线核对正式市场索引为 0.2.2。在线 main 的插件入口 Git blob 为 `90f57398300e2076cbbee9c8c51c06da444353f1`，与本地同 blob 计算出的 18,219 B 和 SHA256 `72b46603bd8a7da161d1327ca55e5545241b81eb459bcd50e44fa0fb39c8208c` 与现场重启后文件完全一致。V0.2.2 的 V5 上限触发较高数据库版本的保护。查看 [正式市场索引](https://github.com/laijunquan216/MoviePilot-PT115/blob/main/package.v3.json) 和 [在线载荷入口](https://github.com/laijunquan216/MoviePilot-PT115/blob/main/plugins.v3/pt115orchestrator/__init__.py)。
5. 对 OCI 摘要 `sha256:d5400e3a97ebbe7190c6e61ad90e96805e2273ae9cf29ab349757290944f230a` 提取的官方应用层进行对照。来源修订 `c286157b8da5623909ab807a18ac04071e74b371`、官方标签源码和镜像内启动初始化、启动同步、选源准入、本地仓客户端、包管理和插件 API 六文件逐字节一致。发布快照 `3b36a1cabc9c3095092984f571bd39288be0cb39` 独立检查。检查了 Dockerfile 的构建期预置、entrypoint 权限处理、backend 启动以及 update.sh 的核心升级路径。已复现的替换发生在应用层启动同步，依据的是安装身份和候选库存。在同一容器中，插件目录没有挂载也不会单凭 `docker restart` 消失。

现场机制、产物及离线复现已相互印证。此次 NAS 的实际安装收据和启动日志尚未取回。恢复前使用一次 `diagnose` 读取真实收据、当前来源列表和当前启动期间的固定日志标记。若收据、版本或载荷不吻合，先停在取证阶段。

## 持久方案

| 方案 | 重启、停止再启动及 NAS 重启 | 重建和核心升级 | 市场同步、更新和恢复 | 对其他插件的影响 |
| --- | --- | --- | --- | --- |
| 独立 PT115 本地仓，保留在 `/config` 并持久登记 | 现有本地载荷可见，固定版启动把 PT115 排除出在线恢复集合 | 同一挂载和设置还在时，新运行目录缺包可用本地候选重装。核心升级须重验兼容和选源顺序 | 用候选仓来源安装更新，或以后受控切换可信在线来源。备份 V7、原配置、仓内容及登记 | 仓仅含 PT115。配置 API 刷新本地仓注册，保留原列表。无效本地仓路径会让宿主启动同步失败，因此须维护配置与目录对应 |
| 保留收据或用 Release 参数按版本热装 | 收据认证实际载荷，`release_version` 只服务本次安装。撤仓后的固定版恢复仍可选绑定的在线载荷 | 运行目录丢失时依赖绑定市场候选 | 暂无可核实的长期按 Release 锁定机制 | 局部操作，不能单独解决本故障 |
| 独立在线候选市场 | 需可被宿主识别为独立在线来源，并经管理员基于身份 revision 显式换源 | 正常由可信在线候选恢复，依赖环境网络和市场可用 | 单纯把同一仓库的候选分支当成不同来源缺少保证。须验证可识别的独立仓及默认索引 | 会新增市场配置及网络依赖，本轮没有采用 |
| 未来更新正式市场 | 正式来源改为 V7 兼容载荷后可恢复同版本或更高版本 | 同一来源可以重装，要求市场可用和版本兼容 | 需先验证正式包与回滚点，取得市场发布授权，再退出本地仓 | 会影响该市场中所有 PT115 使用者，当前不发布 |
| 手动覆盖运行目录或挂载插件目录 | 无法使来源身份与载荷恢复策略一致 | 容器重建及核心更新存在额外冲突 | 宿主仍可能同步覆盖。带只读挂载时可能使安装事务失败 | 可能影响整个插件运行目录，排除 |

本地仓采用宿主公开的管理员设置接口，`PLUGIN_LOCAL_REPO_PATHS` 由宿主落到持久挂载中的 `/config/app.env`。恢复工具同时确认运行设置及磁盘登记。仓固定为 `/config/pt115-persistent-v024-bd4c297`，版本与候选包散列一致。继续保留 原可信在线来源，**不得对这一个持久仓执行阶段 A 临时仓清理**。未来明确更新时，固定宿主按代际及版本比较公开和本地候选，用户显式在线选源或较高可信版本仍可能改变载荷。查看 [本地仓读取](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/adapters/external/plugin/client.py) 和 [设置持久化](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/runtime/config.py)。

## 飞牛 NAS 分三阶段执行

使用交互 SSH、Python 3.11 或以上、`curl`、`sha256sum`、Docker 权限和 `sudo`。`moviepilot` 的 `/config` 必须持久挂载，NAS 和容器内均须为 V7 快照预留空间。每次提示使用同一个 MoviePilot 管理员令牌，隐藏输入。请保留命令打印的下载目录，在同一个 SSH 终端运行三阶段。若换终端，先将 `RECOVERY_DIR` 设成第一次打印的目录。

### 阶段一 · 下载、校验及只读诊断

使用 r2 独立下载与状态目录。保留 r1 下载和状态目录以便取证。r1 此次失败路径在首次只读助手状态请求，可能留下目录和 `.lock` 文件，未执行仓登记、安装、备份或回滚。

```bash
if RECOVERY_DIR="$(umask 077; mktemp -d "$HOME/pt115-v024-p0-r2.XXXXXXXX")"; then
  printf '本次下载目录：%s\n' "$RECOVERY_DIR"
  (
    set -euo pipefail
    umask 077
    cd "$RECOVERY_DIR"
    base=https://github.com/laijunquan216/MoviePilot-PT115/releases/download
    for f in pt115-nas-v024-recover.py SHA256SUMS NAS_RECOVERY_V024_P0.md ROOT_CAUSE_REPORT.md TEST_REPORT_RECOVERY.md API_CONTRACT_REPORT.md; do
      curl -fLsS --retry 2 --proto '=https' --proto-redir '=https' \
        --output "$f" "$base/pt115-v024-recovery-r2/$f"
    done
    printf '%s  %s\n' 5c081221eec630309ff517f678508fc4abc80c6153a2b3e06295be9bb9d6cca6 pt115-nas-v024-recover.py | sha256sum --strict -c -
    sha256sum --strict -c SHA256SUMS
    zip=MoviePilot-PT115-v0.2.4-candidate.zip
    curl -fLsS --retry 2 --proto '=https' --proto-redir '=https' \
      --output "$zip" "$base/v0.2.4-candidate/$zip"
    printf '%s  %s\n' c40b38311e750fd4aa2950650fc3fb0dc76fdc61b5dd8bb3b6ccdb6540e16cee "$zip" | sha256sum --strict -c -
    sudo python3 ./pt115-nas-v024-recover.py diagnose --bundle "$zip" --state "$RECOVERY_DIR/state"
  )
fi
```

检查 `state/diagnose-result.json` 中 `result=diagnosed`、`recovery_baseline_matches=true`、0.2.2、在线载荷与可信来源的匹配、`receipt_matches=true`、V7 两项完整性检查及任务 #1 至 #9。环境含在途事务、记录缺失、收据不一致或未知来源时停止。若 `startup_trace` 没有 PT115 同步成功标记，可能受日志轮转与当前启动视窗限制，保留这项现场证据缺口。原完整配置、路径和安装来源只留在 NAS 的 `*-private.json`。可回传脱敏的 `diagnose-result.json` 及 `api-contract-diagnose.json`。每阶段的 HTTP 合同报告含固定接口、HTTP 状态、响应字段类型、匹配合同及脱敏失败码。

### 阶段二 · 备份并恢复

确认阶段一通过，保持容器 healthy，且无扫描、上传、整理、日志重扫或其他插件更新操作。此阶段不重启 MoviePilot。

```bash
(
  set -euo pipefail
  cd "${RECOVERY_DIR:?请先执行阶段一或设置原下载目录}"
  sha256sum --strict -c SHA256SUMS
  sudo python3 -c 'import json,sys; p=json.load(open(sys.argv[1])); sys.exit(0 if p.get("result")=="diagnosed" and p.get("recovery_baseline_matches") is True else "停止：没有通过的现场诊断")' "$RECOVERY_DIR/state/diagnose-result.json"
  zip=MoviePilot-PT115-v0.2.4-candidate.zip
  sudo python3 ./pt115-nas-v024-recover.py recover --bundle "$zip" --state "$RECOVERY_DIR/state"
  sudo python3 ./pt115-nas-v024-recover.py verify --bundle "$zip" --state "$RECOVERY_DIR/state"
)
```

`recover` 以 SQLite Online Backup API 复制已提交的 V7 记录，包括 WAL 中的已提交事务。验证快照、保存旧源码、配置及收据后才登记仅含 PT115 的持久仓。恢复后检查 0.2.4 完整载荷、宿主安装收据、V7、C2/C3 任务、两个索引根、可信 SHA1 202/202、唯一重复组两个成员及 P115StrmHelper 状态。云端历史表按行比较，其余持续观察的数据按历史主键保留和游标状态检查。游标代际变化会单独报告供核对轮转。

阶段二失败或中断时保留 V7、WAL、SHM、仓和状态目录。待宿主事务收敛，以原状态目录先运行 `diagnose`。若仍为准确的 0.2.2/V7 或 V0.2.4 已落盘，使用同一状态目录直接重跑 `recover` 继续事务。新诊断为已落盘 0.2.4 时不会给出初次恢复的布尔标记，续跑沿用已校验的 `backup-complete.json`。备份未完成时，如工具明确要求使用新目录，可保留旧目录后重新开始。来源、配置、收据或数据出现意外变化时暂停，避免手动覆盖 SQLite 或把源文件退回 0.2.2。

### 阶段三 · 维护窗口真实重启验收

先检查 PT115 新版页面、扫描记录和 115 助手仍正常。在维护窗口确认没有扫描、上传、整理等在途业务。命令先保存重启前版本与收据。只有在交互提示输入 `RESTART` 才会重启。健康检查通过后进行同一容器重启和 V7 复验。

```bash
(
  set -euo pipefail
  umask 077
  cd "${RECOVERY_DIR:?请设置原下载目录}"
  sha256sum --strict -c SHA256SUMS
  zip=MoviePilot-PT115-v0.2.4-candidate.zip
  sudo python3 ./pt115-nas-v024-recover.py verify --bundle "$zip" --state "$RECOVERY_DIR/state" | tee pre-restart-verification.json
  read -r -p '维护窗口已确认且当前无在途业务？输入 RESTART 执行重启：' answer
  test "$answer" = RESTART
  sudo docker restart moviepilot
  health=
  for attempt in $(seq 1 60); do
    health=$(sudo docker inspect --format '{{.State.Health.Status}}' moviepilot)
    test "$health" = healthy && break
    sleep 3
  done
  if test "$health" != healthy; then
    printf 'MoviePilot 未在等待窗口内恢复 healthy，已停止后续验收。\n' >&2
    exit 1
  fi
  sudo python3 ./pt115-nas-v024-recover.py verify-restart --bundle "$zip" --state "$RECOVERY_DIR/state"
)
```

通过须观察到同一容器的新启动时间、相同的候选版整树收据、相同来源身份和 revision、持久仓仍已登记、V7 快照差异检查通过、采集器和 P115StrmHelper 状态正常。随后打开 PT115 云端索引和设置确认联邦资源可用。失败时保留 `*-result.json` 和私有备份。P0 只在本阶段真实验收通过后关闭，再继续宿主客户端冷启动测试。

## 后续版本切换

### 仍采用 V0.2.5 本地候选仓

V0.2.5 候选版和恢复路径需另行验收与授权。维护窗口先备份当前数据库、配置、安装收据及 V0.2.4 仓，核对新版支持当前库和迁移方向。使用 `/config` 下新的版本专用目录，校验完整安装包并确认仓只有 PT115。保持旧仓目录原样，通过管理员设置接口的 revision 比较更新，一次把旧 PT115 仓条目换成新条目，保留其他本地仓。按宿主精确本地来源入口安装新版并验证当前库、前后端及收据。验证重启后保持新版及登记，再归档已退出登记的旧仓。中断时依据当前宿主事务和数据库版本处置；若新版已提升数据库，只能按新版批准的快照回滚程序恢复配套版本与数据库。

### 正式市场追平后退出本地仓

先确认当前可信在线来源在正式索引中提供相同或更高、且支持当前数据库的版本，并核验在线包。保留本地仓和备份，使用 MoviePilot 管理员显式在线来源安装绑定仓的准确版本。固定 3.3.0 支持 `POST /api/v1/plugin/source/PT115Orchestrator/install`，传入已绑定的 `repo_url`、核验过的 `release_version` 和 `force: true`。普通安装的同版本仲裁可能继续选择当前本地载荷。若目标是不同可信仓，应另行批准，通过 `POST /api/v1/plugin/source/PT115Orchestrator` 使用最新 `expected_revision` 换源。

确认持久化 `payload_source_type` 已是正确在线来源、安装收据与核验的在线包一致、当前数据库和采集正常后，再以 revision 比较从设置中移除唯一 PT115 本地仓条目。保留仓文件及快照至在线安装重启验收成功，其他仓原样保留。退出本地仓后也须做一次真实重启验证。
