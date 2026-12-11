# V0.2.5 实施与验收计划

从 bd4c297 继承 V7。按以下顺序分批提交，每批验证相关接口和既有逻辑，最后执行双 Python、双宿主、生产联邦 Chromium、升级及候选包校验。

1. 两版 U115Pan.list 根 CID 合同与 StorageChain 单层列表，拒绝身份异常。
2. 统一 Vue 可见反馈、错误脱敏、请求互斥、成功与失败证据。
3. 任务优先布局、本地状态轮询、生命周期与旧请求隔离。
4. STRM 冷却、证据分离、跳转源人工批准。
5. 上传分母、类别、容量与回放证据审计，游标差异脱敏。
6. 按存储和对象对照两路观察，保留独立账号和查重空间。
7. 复用恢复 r2 端点合同，持久仓换版、快照和重启验证。
8. 汇总离线证据、遗留风险和一次性现场验收。真实重启为发布门槛。

## 候选版修复实录 · 2026-12-12

基线 `bd4c2974b6db21ad7b3707d2e339539534a3caf7`，独立分支 `develop/pt115-v025-fixes`。保留恢复 r2 及任务 #10 的[现场证据](NAS_ACCEPTANCE_V024.md)。以下文件相对 `plugins.v3/pt115orchestrator/`，工具和测试相对仓库根。版本元数据位于 `package.v3.json`、`__init__.py`、`package.json` 和 `package-lock.json`，联邦入口与依赖在 `dist/assets/`。

| 项目 | 依据和修改 | 离线复核与边界 |
|---|---|---|
| 根目录浏览 | `cloud_provider.py`、`__init__.py`。两版 `app/modules/filemanager/storages/u115.py` 的 `U115Pan.list` 在 3.3.0 第 591 行、3.3.2 第 1017 行将 `/` 映射为 CID `0`。原根详情路径可能丢失数字零或产生 `//`。按已配置 u115 实例构造宿主 `FileItem`，根使用 `/` 及字符串 `0`，经 `StorageChain.list_files` 单层列举。非根仍调 `get_file_item_strict`，核对存储、类型、路径、ID 和子目录父 ID | `test_v025.py`、`check_host_contract.py` 覆盖数字、字符串、空、布尔、路径和绑定冲突。详情与列表异常分别脱敏。宿主汇总列表后本地切页，保留十万条保护。原现场 503 的精确异常分支仍未知 |
| 可见反馈 | `src/Feedback.vue`、`feedback.js`、`Config.vue`、`Page.vue`、`LogEvidence.vue`、`CloudIndex.vue`。长页顶部提示不可见，旧解析漏读 message。统一 Snackbar、进度、错误保留、重复提交保护；兼容原始对象、标准 success/data 和助手 code/msg/data。显示安全原因、可用的重试秒数、鉴权与网络错误 | `check_feedback.mjs`、`check_browser.py`。设置通过校验后向宿主发出 save，以宿主回读为最终持久化证据。无法安全呈现的错误保留分类提示 |
| 扫描与诊断 | `src/CloudIndex.vue`。控制区前移。排除暂停任务后计算运行和排队数。活动时每 4 秒只读本地 `/cloud/scans`，异常时 15 秒重试，隐藏、卸载或无活动任务时停轮询。诊断与重复组分别记录成功时间，刷新无变化亦提示。保留手动刷新、长路径、请求预算和覆盖原因 | 浏览器检查扫描、暂停、续扫、轮询及相同结果通知。`test_native_index.py` 覆盖公开预热后复用精确客户端、检查点与账号隔离。历史 #10 内部请求次数仍未知 |
| STRM | `__init__.py`、`cloud_verify.py`、`media_probe.py`、`src/CloudIndex.vue`。保留实例全局 10 秒限制与互斥。时间限制返回向上取整的余秒及 Retry-After。只用本次 attempt 判断本次结果，历史校验按内容修订和引用保存最近成功 `last_range_success`。未批准跳转中止，仅向管理员提示待核实 HTTPS 源站 | `test_media_probe.py`、`test_v025.py` 覆盖未批准跳转、冷却恢复、其他引用旧成功及历史保留。请求拒绝的最近尝试只在当前页面显示。首次失败现场原因待实测。助手与增强索引账号一致性仍未知，Range 成功不能证明实际播放 |
| 上传及重扫 | `statistics.py`、`src/Dashboard.vue`、`src/LogEvidence.vue`。按时间窗口内有视频源路径的尝试计数。成功率分母为成功加失败，按有无任务 ID 分列终态。成功模式只接受明确普通证据，其余未知。秒传、转秒传和 302 为独立日志标记。重扫展示申请、执行、完成、去重与未归属信息 | `test_statistics.py` 证实 302 未增加尝试分母。确定秒传、全局唯一文件数及确定上传字节缺少稳定证据时保持未知。历史上传行原样保留，任务容量与实际上传量独立 |
| 双索引 | `cloud_queries.py`、`src/CloudIndex.vue`。两个来源分别建账导致重复观感。仅按存储、文件 ID、路径、大小对照，排除已知账号冲突、失效及摘要冲突。同页以增强行为主并提供公开详情，跨页保留来源提示。可信摘要优先展示 | `test_native_index.py`。分页总数按来源记录，展示对照不能证明账号相同。精确重复仍走独立增强分组，公开观察不扩充成员 |
| 持久仓与游标 | `tools/build-v025-candidate.py`、`tools/pt115-nas-v025.py`。旧临时仓撤销曾导致重启恢复旧市场包。保留原仓，按 settings revision 原位替换登记项，校验两仓、运行载荷、来源及安装收据。沿用恢复 r2 端点合同和 401 重试。游标报告增加固定类别、前后结构以及 offset 和 generation 的比较方向 | `check_v025_switch.py`、`check_nas_recovery_api.py`、`check_v024_startup_recovery.py`。`other_changed` 指两个值有差异且无法同时解析成含整数代次和偏移的对象。相同代次和偏移但其他字段变化仍可能归入 advanced，细项显示 same。旧现场差异的具体字段无法追溯，不能据此推断丢失 |

## 数据及构建

继续使用 V7 的 27 张表。新成功证据复用 `cloud_verifications` 的检查类别，已有记录在后续校验写入时保留上次有效成功。无需 DDL、数据库降级或历史全表重算。升级工具保留在线快照和旧载荷。现网切换前须按[统一验收手册](NAS_ACCEPTANCE_V025.md)核对来源和备份。

在仓库根使用已安装的锁定前端依赖运行 `npm --prefix plugins.v3/pt115orchestrator run build`，再用 `python3.13 tools/build-v025-candidate.py <新的输出目录>`。构建脚本生成仅含市场清单、运行 Python 和联邦资源的 ZIP，并将实际 ZIP 摘要写入独立工具。仓库模板包含占位符，仅使用输出目录中的工具。`PT115_V025_DIR` 指向该目录时，宿主启动和 API 回归会纳入新工具及载荷。详见[测试报告](TEST_REPORT.md)。
