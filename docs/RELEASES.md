# PT115 候选发布记录

## 候选发布门槛：持久来源与真实重启

所有候选必须确认宿主使用可在重启后解析的安装来源，并在已授权的实际 MoviePilot 环境完成同一容器真实重启一致性验收。热装成功、源码模拟和隔离回归分别记录，重启证据未完成时保持候选现场门槛未通过。

1. 记录候选提交、ZIP SHA256、运行目录后端和前端资源摘要、宿主安装收据、可信来源、实际载荷来源及身份 revision。若使用本地候选仓，确认只有目标插件、仓目录及登记都在持久化挂载内、设置与实际候选版本一致。记录在线候选版本，确认启动恢复不会意外以旧包覆盖候选。
2. 制作并验证对应 schema 的 SQLite 一致性快照，纳入 WAL 中已提交数据。记录 SQLite 完整性及外键、关键历史键、云端索引、任务、游标和相关插件状态。
3. 在维护窗口执行真实普通容器重启。比对容器身份及新启动时间、插件版本、前后端资源、安装收据、来源与登记、数据库及任务、采集器和相关插件状态。重启后使用当前管理员令牌。对重启校验的 401，先换当前令牌在同一状态目录重试验证。
4. 单独记录 NAS 整机重启、容器重新创建、MoviePilot 核心升级、候选仓换版及正式在线市场接管。未来涉及这些变更的发布，先完成对应场景演练，保留来源切换和数据库回滚证据。 [测试验收矩阵](TEST_PLAN.md#候选安装持久化验收)

## V0.2.4 候选验收版

候选提交 `bd4c297`，标签 `v0.2.4-candidate`。正式 NAS 使用独立持久候选仓。恢复 r2 通过只读诊断、V7 快照与源码恢复、同一 MoviePilot 容器真实重启，P0 版本回退关闭。正式在线市场仍为 0.2.2。单文件宿主冷启动自动初始化以及其他部署生命周期场景保持各自的待验状态。 [正式 NAS 重启记录](NAS_RECOVERY_V024_P0.md) · [恢复工具预发布](https://github.com/laijunquan216/MoviePilot-PT115/releases/tag/pt115-v024-recovery-r2)

## V0.2.2 候选验收版

候选提交 `55af425`，标签 `v0.2.2-candidate`。插件 ID 为 `PT115Orchestrator`，MoviePilot 最低兼容版本为 3.3.0。合入市场主分支时保留历史发布记录，安装载荷与候选提交一致。正式 NAS 与真实 115 环境验收待执行。

[测试报告](TEST_REPORT.md) · [NAS 直升与回滚](NAS_ACCEPTANCE_V022.md) · [维护修复集成清单](V022_INTEGRATION.md)

## V0.1.1 候选版 · 2026 年 12 月 10 日

- GitHub 市场索引版本为 `0.1.1`，与插件代码及前端包版本一致。宿主范围为 `>=3.3.0,<4`。版本历史包括 V0.1.1 与 V0.1.0。
- 官方 MoviePilot V3.3.0 和 V3.3.2 各通过 28 项现有离线测试、真实宿主合同以及其配对前端的 Chromium 联邦测试。实际宿主安装器已通过本地仓安装验证。详细范围与现场待验收项见 [测试报告](TEST_REPORT.md)。
- 候选提交从 V0.1.0 快进发布，保留旧标签与全部历史。发布前复扫候选可达的 9 个提交、97 个文件路径与 Git blob 组合，仅识别到合成测试账号，未发现真实凭据、生产配置或日志文件。
- 公开索引和插件目录的 21 个文件已逐字节核对，其中包括 7 个 Vue 构建产物。候选标签固定到实际测试的候选提交。远端 `main` 提供市场索引及后续文档更新。
- 本次状态为 GitHub 候选发布。正式 NAS 安装、真实业务源验证和生产验收待另行授权。[NAS 安装说明](NAS_ACCEPTANCE_V011.md)

[候选提交](https://github.com/laijunquan216/MoviePilot-PT115/commit/9ab81fcfe2d0ddbac3adf90db79b1f9969773118) · [候选标签](https://github.com/laijunquan216/MoviePilot-PT115/tree/v0.1.1-candidate) · [市场 V3 索引](https://github.com/laijunquan216/MoviePilot-PT115/blob/main/package.v3.json)

## V0.1.0 候选版

V0.1.0 提供下载、整理与 115 上传结果的只读观察及管理员统计，声明的宿主范围为 `>=3.3.2,<4`。该版本的源码及安装索引可通过原候选标签追溯。

[候选提交](https://github.com/laijunquan216/MoviePilot-PT115/commit/b8e6ca369f3338b885ec3f1a297b9ec149b348d1) · [候选标签](https://github.com/laijunquan216/MoviePilot-PT115/tree/v0.1.0-candidate)

## V0.2.5 本地候选 · 2026-12-12

`develop/pt115-v025-fixes`，继承 bd4c297，V7 直开。构建清单仅供独立候选仓。以下 SHA256 在两次构建中一致。

| 文件 | SHA256 |
|---|---|
| MoviePilot-PT115-v0.2.5-candidate.zip | `c90ae85ba021cb2dcbc95185a62124b0e08f43c20d6826cb9c6a49acf22acc69` |
| pt115-nas-v025.py | `167e1597343001b178e97afc3174d8f29e445d224e193e375481d9bcda98acb9` |

现场持久仓替换、真实同容器重启与功能复核仍为发布门槛。[统一验收手册](NAS_ACCEPTANCE_V025.md)
