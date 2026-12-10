# MoviePilot-PT115 · PT115 自动化管理中心

面向 MoviePilot V3 的独立 Python 插件，计划复用 MoviePilot 的订阅、搜索与整理能力、qBittorrent 的下载任务信息，以及 P115StrmHelper 的上传与 STRM 功能。插件类名为 `PT115Orchestrator`，计划目录为 `plugins.v3/pt115orchestrator`，历史数据使用独立 SQLite。

Phase 01 源码分析与架构设计已提交，当前 **V0.1.1 候选版**验证了 MoviePilot V3.3.0 兼容性，并保留 V0.1.0 已提供的下载、整理和 115 上传结果的只读观察及管理员统计页。正式联调和部署状态见测试报告。后续版本依次实现云端与 STRM 校验、清理模拟与人工确认、批量订阅与预算调度。自动下载和自动删除默认关闭。

| 文档 | 内容 |
| --- | --- |
| [需求](docs/REQUIREMENTS.md) | 版本范围、统计口径、安全条件和既有 NAS 证据 |
| [架构](docs/ARCHITECTURE.md) | 集成边界、文件关联、日志采集与生命周期 |
| [接口参考](docs/API_REFERENCE.md) | 固定版本源码、事件字段、实际日志格式和待验证接口 |
| [数据库](docs/DATABASE_DESIGN.md) | 表结构、约束、事务与迁移 |
| [状态机](docs/STATE_MACHINE.md) | 资源、下载任务、文件和上传尝试的推进规则 |
| [开发进度与测试报告](docs/TEST_REPORT.md) | 已实现范围、实际测试结果和待验证项 |
| [测试计划](docs/TEST_PLAN.md) | 离线合同测试、宿主兼容性矩阵和 NAS 验收用例 |
| [发布记录](docs/RELEASES.md) | 候选版本、Git 标签、验证结果和安装入口 |
| [开发计划](docs/DEVELOPMENT.md) | V0.1.0 实施顺序与发布门槛 |
| [参考版本](docs/REFERENCE_VERSIONS.md) | 四个本地参考版本和 Phase 01 核对记录 |

V0.1.1 候选版的飞牛 NAS 操作步骤见 [安装与只读验收](docs/NAS_ACCEPTANCE_V011.md)。

开发与测试遵守 [AGENTS.md](AGENTS.md)。仅处理用户具有合法使用权限的资源，下载及清理遵守相应 PT 站点规则。

## 本地验证

在仓库根执行 `python3 -B -m unittest discover -s tests -v`。离线测试使用临时 SQLite 和脱敏替身，不启动 MoviePilot。若修改 Vue 页面，在 `plugins.v3/pt115orchestrator` 使用 `npm ci` 和 `npm run build` 重新生成随插件打包的 `dist/assets`。

固定宿主需准备 Python 3.14 及参考 MoviePilot 锁文件的运行依赖。使用该解释器运行 `tests/check_host_contract.py` 可验证真实宿主 SDK 和路由合同。另需 Playwright Chromium 与 Vue 构建依赖才能运行 `tests/check_browser.py`。两项测试均使用合成数据。
