# MoviePilot-PT115 · PT115 自动化管理中心

面向 MoviePilot V3 的独立 Python 插件，计划复用 MoviePilot 的订阅、搜索与整理能力、qBittorrent 的下载任务信息，以及 P115StrmHelper 的上传与 STRM 功能。插件类名为 `PT115Orchestrator`，计划目录为 `plugins.v3/pt115orchestrator`，历史数据使用独立 SQLite。

Phase 01 源码分析与架构设计已提交，当前正在开发 **V0.1.0**。首版将只读观察下载、整理和 115 上传结果，并提供统计数据页。后续版本依次实现云端与 STRM 校验、清理模拟与人工确认、批量订阅与预算调度。自动下载和自动删除默认关闭。

| 文档 | 内容 |
| --- | --- |
| [需求](docs/REQUIREMENTS.md) | 版本范围、统计口径、安全条件和既有 NAS 证据 |
| [架构](docs/ARCHITECTURE.md) | 集成边界、文件关联、日志采集与生命周期 |
| [接口参考](docs/API_REFERENCE.md) | 固定版本源码、事件字段、实际日志格式和待验证接口 |
| [数据库](docs/DATABASE_DESIGN.md) | 表结构、约束、事务与迁移 |
| [状态机](docs/STATE_MACHINE.md) | 资源、下载任务、文件和上传尝试的推进规则 |
| [开发进度与测试报告](docs/TEST_REPORT.md) | 已实现范围、实际测试结果和待验证项 |
| [测试计划](docs/TEST_PLAN.md) | 离线合同测试、验收用例、未来 NAS 联调 |
| [开发计划](docs/DEVELOPMENT.md) | V0.1.0 实施顺序与发布门槛 |
| [参考版本](docs/REFERENCE_VERSIONS.md) | 四个本地参考版本和 Phase 01 核对记录 |

开发与测试遵守 [AGENTS.md](AGENTS.md)。仅处理用户具有合法使用权限的资源，下载及清理遵守相应 PT 站点规则。

## 本地验证

在仓库根执行 `python3 -B -m unittest discover -s tests -v`。离线测试使用临时 SQLite 和脱敏替身，不启动 MoviePilot。若修改 Vue 页面，在 `plugins.v3/pt115orchestrator` 使用 `npm ci` 和 `npm run build` 重新生成随插件打包的 `dist/assets`。
