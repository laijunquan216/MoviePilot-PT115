# V0.2.4 重启版本回退调查与 V7 恢复

> **P0 已关闭。** 正式 NAS 同一 MoviePilot 容器普通重启通过，V0.2.4 和 V7 均保留。使用已发布的 [恢复 r2 分阶段手册](https://github.com/laijunquan216/MoviePilot-PT115/releases/download/pt115-v024-recovery-r2/NAS_RECOVERY_V024_P0.md) 追溯本次流程。

## 根因与证据

1. 阶段 A r2 的 `start()` 热登记临时本地仓、通过公开安装 API 热装 V0.2.4，最后在 `finally` 恢复原本地仓设置并移除仓目录。随后的 `verify()` 检查同一进程的代码、配置和 V7 数据，缺少重启及最终来源收据对照。
2. MoviePilot V3.3.0 的 `admit_plugin_install()` 在安装本地载荷时保留原在线 `trusted_source_type/key`，并由 `build_identity()` 持久化 `payload_source_type=local`、声明版本和载荷收据。Release 参数供本次安装选包。查看固定版的 [source admission](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/application/plugin/admission.py)。
3. 下次启动的 `sync_plugins()` 迁移来源身份并调用 `_collect_online_restore_plugins()`。已安装且「本地载荷 + 可信在线来源」进入在线恢复集合。随后 `PluginSyncService.sync()` 从集合中排除仍在登记本地仓可见的插件。已撤仓的 PT115 继续进入在线安装，无需满足运行目录缺失条件。准入从已绑定在线来源选包，旧市场版本因此可以替换更高版本的本地载荷。普通已安装在线包的版本更新是另一条流程。查看 [启动初始化](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/startup/initializers/plugins.py)、[启动同步](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/runtime/extensions/plugin/sync.py) 和 [来源选择](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/application/plugin/source.py)。
4. GitHub 在线核对正式市场索引为 0.2.2。在线 main 的插件入口 Git blob 为 `90f57398300e2076cbbee9c8c51c06da444353f1`，与本地同 blob 计算出的 18,219 B 和 SHA256 `72b46603bd8a7da161d1327ca55e5545241b81eb459bcd50e44fa0fb39c8208c` 与现场重启后文件完全一致。V0.2.2 的 V5 上限触发较高数据库版本的保护。查看 [正式市场索引](https://github.com/laijunquan216/MoviePilot-PT115/blob/main/package.v3.json) 和 [在线载荷入口](https://github.com/laijunquan216/MoviePilot-PT115/blob/main/plugins.v3/pt115orchestrator/__init__.py)。
5. 对 OCI 摘要 `sha256:d5400e3a97ebbe7190c6e61ad90e96805e2273ae9cf29ab349757290944f230a` 提取的官方应用层进行对照。来源修订 `c286157b8da5623909ab807a18ac04071e74b371`、官方标签源码和镜像内启动初始化、启动同步、选源准入、本地仓客户端、包管理和插件 API 六文件逐字节一致。发布快照 `3b36a1cabc9c3095092984f571bd39288be0cb39` 独立检查。检查了 Dockerfile 的构建期预置、entrypoint 权限处理、backend 启动以及 update.sh 的核心升级路径。已复现的替换发生在应用层启动同步，依据的是安装身份和候选库存。在同一容器中，插件目录没有挂载也不会单凭 `docker restart` 消失。

现场 r2 诊断确认持久候选仓未登记、在线安装收据与实际 0.2.2 载荷一致，且启动日志记录了插件同步和 PT115 同步完成。结合官方宿主源码和版本摘要，现场回退证据链闭合。

## 持久方案

| 方案 | 重启、停止再启动及 NAS 重启 | 重建和核心升级 | 市场同步、更新和恢复 | 对其他插件的影响 |
| --- | --- | --- | --- | --- |
| 独立 PT115 本地仓，保留在 `/config` 并持久登记 | 现有本地载荷可见，固定版启动把 PT115 排除出在线恢复集合 | 同一挂载和设置还在时，新运行目录缺包可用本地候选重装。核心升级须重验兼容和选源顺序 | 用候选仓来源安装更新，或以后受控切换可信在线来源。备份 V7、原配置、仓内容及登记 | 仓仅含 PT115。配置 API 刷新本地仓注册，保留原列表。无效本地仓路径会让宿主启动同步失败，因此须维护配置与目录对应 |
| 保留收据或用 Release 参数按版本热装 | 收据认证实际载荷，`release_version` 只服务本次安装。撤仓后的固定版恢复仍可选绑定的在线载荷 | 运行目录丢失时依赖绑定市场候选 | 暂无可核实的长期按 Release 锁定机制 | 局部操作，不能单独解决本故障 |
| 独立在线候选市场 | 需可被宿主识别为独立在线来源，并经管理员基于身份 revision 显式换源 | 正常由可信在线候选恢复，依赖环境网络和市场可用 | 单纯把同一仓库的候选分支当成不同来源缺少保证。须验证可识别的独立仓及默认索引 | 会新增市场配置及网络依赖，本轮没有采用 |
| 未来更新正式市场 | 正式来源改为 V7 兼容载荷后可恢复同版本或更高版本 | 同一来源可以重装，要求市场可用和版本兼容 | 需先验证正式包与回滚点，取得市场发布授权，再退出本地仓 | 会影响该市场中所有 PT115 使用者，当前不发布 |
| 手动覆盖运行目录或挂载插件目录 | 无法使来源身份与载荷恢复策略一致 | 容器重建及核心更新存在额外冲突 | 宿主仍可能同步覆盖。带只读挂载时可能使安装事务失败 | 可能影响整个插件运行目录，排除 |

本地仓采用宿主公开的管理员设置接口，`PLUGIN_LOCAL_REPO_PATHS` 由宿主落到持久挂载中的 `/config/app.env`。恢复工具同时确认运行设置及磁盘登记。仓固定为 `/config/pt115-persistent-v024-bd4c297`，版本与候选包散列一致。继续保留原可信在线来源，**不得对这一个持久仓执行阶段 A 临时仓清理**。未来明确更新时，固定宿主按代际及版本比较公开和本地候选，用户显式在线选源或较高可信版本仍可能改变载荷。查看 [本地仓读取](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/adapters/external/plugin/client.py) 和 [设置持久化](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/runtime/config.py)。

## 恢复工具 r1 与 r2

恢复 r1 在首次只读诊断的助手状态查询遇到响应包装误判。r1 的通用包装识别只要看到 `data` 就按 MoviePilot 的 `success/message/data` 解析。实际 P115StrmHelper 响应为 `code/msg/data`，有效的 `code=0` 在进入助手校验前被拒绝。这次退出发生在备份、仓登记和安装前。r2 复用阶段 A r2 已验证的按端点合同，覆盖 11 个 HTTP 接口，并输出逐接口脱敏报告。现场重新诊断后通过。 [API 合同及离线复现](https://github.com/laijunquan216/MoviePilot-PT115/releases/download/pt115-v024-recovery-r2/API_CONTRACT_REPORT.md)

## 正式 NAS 三阶段验收

以下为用户回报的现场结果，环境为 MoviePilot 3.3.0、候选 `bd4c297`，使用 `pt115-v024-recovery-r2`。

| 阶段 | 现场结果与证据 |
| --- | --- |
| 只读诊断 | `diagnosed`，`recovery_baseline_matches=true`。8 项宿主指纹匹配，旧插件 0.2.2，V7 共 27 张表，SQLite `quick_check` 和 `foreign_key_check` 通过。在线收据吻合且启动日志记录同步完成，持久候选仓未登记。 |
| V7 备份与源码恢复 | `restored_waiting_for_restart_evidence`，随后 `verify_passed`。V0.2.4 前后端恢复，`payload_source_type=local`，持久仓登记生效，身份 revision 从 4 增至 5。保留现有 V7 及已核对索引证据。 |
| 同一容器真实重启 | `verify-restart_passed`。版本仍为 0.2.4，持久仓仍已登记，载荷来源仍为 `local`，身份 revision 仍为 5，8 项指纹和安装收据保持。可信在线来源仍为 `third_party`，绑定市场仍为 0.2.2，现场未再次回退。 |

重启前后入口 SHA256 均为 `8734ff59eef7994bcbd83b08dcd6b715c79fe4272403e1bd6c63088f477b674b`，安装收据均为 `sha256:80e2596a4b559b840fccbc56f677db4886b01dfbb4d127638981e4a994dd2c6e`。从原候选 ZIP 离线复算的两个摘要与现场报告一致。重启后 `plugin_sync_started=false`、`pt115_sync_completed=false`，符合本地仓阻止在线恢复的预期。判定以版本、来源、载荷收据、登记状态及身份 revision 的正向证据为准。

V7 仍为 27 张表，两项 SQLite 检查通过。任务 #1 至 #9、C2/C3、两个根的公开和增强索引均保留。可信摘要 `native_sha1=[202,202]`，重复候选成员数 `duplicate_member_counts=[2]`。16 张云端索引表通过旧行保留检查，9 张历史表通过原键保留检查。现场共 913 条上传事件、279 次上传尝试、0 条来源缺口记录、9 条来源流记录。P115StrmHelper 的 `enabled`、`has_client`、`running` 均为 true。

首次 `verify-restart` 的 `GET /api/v1/plugin/runtime` 返回 401 和 `authentication_required`。现场确认重启后仍输入了旧管理员令牌，换用当前令牌后验收通过，归为重启后的凭据失效。**今后重启后先获取当前管理员令牌。** 遇到此 401，在同一状态目录用新令牌重试 `verify-restart` 即可，避免重复执行恢复或重启。未来 NAS 工具在此阶段遇到 401 时应直接提示该路径。

## 日志游标差异

现场结果为 `unchanged=4`、`advanced=1`、`generation_changed=0`、`other_changed=1`。r2 的 `compare_snapshot()` 先检查备份中的所有 `source_streams.name` 仍存在，再由 `cursor_compare()` 针对备份中匹配 `115:%` 的键比较原始游标值，因此这四个计数合计 6 与全表 9 条是不同口径。该摘要不枚举新键，也不输出字段值或 115 文件路径。 [恢复工具实现](https://github.com/laijunquan216/MoviePilot-PT115/releases/download/pt115-v024-recovery-r2/pt115-nas-v024-recover.py)

- `other_changed` 说明一条原有 115 来源键仍在，其游标文本发生变化，且至少一侧无法解析为同时具有整数 `generation` 和 `offset` 的 JSON 字典。它可以是当前日志身份、`:pass` 批次标记、`:request` 回放状态或 `:reconcile` 关联进度等辅助记录，也可以是格式异常的值。汇总无法判定具体是哪条记录。离线脱敏样本复现了普通批次标记变化触发该分类。
- `advanced` 只说明两侧的整数代际一致，且偏移没有减小。同一偏移下的其他元数据变化也会计入这一项。`generation_changed=0` 仅说明未检测到可按该结构比较的代际增加，不能据此推断辅助状态或整个日志系统没有轮转。
- 对本次现场，旧来源键和历史关键键已通过保留核对，来源缺口为 0。现有证据无需重扫或回放。为下次排查补充只读、字段级脱敏诊断，优先归类主游标和辅助状态，区分解析失败、缺字段、错误类型、偏移相等或增加、代际变化及回放阶段。可输出固定类别、白名单字段名、变化方向或匿名序号，保留原始键、路径、文件身份、摘要锚点和请求 ID 在 NAS。本轮仅记录需求。若后续明确为主游标结构异常，再与现场快照核对实际偏移及日志事件。

## 验收边界与后续

普通 MoviePilot 容器重启的版本回退 P0 关闭。NAS 整机重启、Docker 容器重新创建、MoviePilot 核心版本升级、候选仓换版及正式在线市场接管均待独立验收。后续候选必须核对持久来源及真实容器重启一致性。 [候选发布门槛](RELEASES.md)

以下为恢复时的预案，已执行任务 #10。优先利用本次已经完成的宿主重启，先读取增强索引诊断。若仍有精确客户端未初始化证据，直接执行原单文件增强扫描。若客户端已由其他组件初始化，则记录热启动，另择适当窗口再取得冷启动证据。 [冷启动步骤](NAS_INDEX_COMPREHENSIVE_V024.md#独立验收冷启动)

## V0.2.4 任务 #10 · 正式 NAS 用户操作层通过

2026-12-12 05:13:08，复用 P0 恢复后的进程。未打开文件管理、浏览目录或提交公开扫描。诊断从等待宿主初始化变为宿主可用。原单文件正式库测试根直接增强增量扫描，重扫 ID 留空。1 文件、1 目录、10.77 GiB、观察 1、待扫 0、1 批、5 次原生请求、0 异常，账号确认、C3。#1–9 正常，全局可信 SHA1 202/202，重复 1 组 2 成员，综合树 C3 和公开索引保持。

依据为用户操作与页面回报。扫描前 exact_configured、instance_present、精确原因码、内部公开调用次数及单文件 SHA1 原值未独立核对。保留只读取证项，无需重复重启。
