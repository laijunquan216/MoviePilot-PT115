## PT115 V0.2.2 候选验收版

候选提交 `55af425`，插件 ID `PT115Orchestrator`，最低兼容 MoviePilot 3.3.0。此版本用于验收。正式 NAS 与真实 115 环境验收尚未完成。

- 集成 115 助手日志兼容、旧游标历史回补、轮转续读、按日期重扫和重复请求保护。
- 保留 V5 统一索引和 Vuetify 工作台。日志诊断展示最近入库、历史进度和未归属证据。
- Python 3.13、3.14 各通过同一套 55 项离线测试。通过 V0.1.1、V0.1.2、V0.2.0、V0.2.1 升级矩阵，以及 MoviePilot 3.3.0、3.3.2 隔离宿主及 Chromium 回归。

升级前先保存 PT115 配置、原安装载荷及 SQLite 一致性 V4 备份。首次验收限于只读日志、历史回补及原数据保留。真实 115 索引、SHA1、STRM、Range 和 Emby 播放单独验收。

[升级及回滚](https://github.com/laijunquan216/MoviePilot-PT115/blob/v0.2.2-candidate/docs/NAS_ACCEPTANCE_V022.md) · [测试报告](https://github.com/laijunquan216/MoviePilot-PT115/blob/v0.2.2-candidate/docs/TEST_REPORT.md)
