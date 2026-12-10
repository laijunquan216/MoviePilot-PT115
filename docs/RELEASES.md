# PT115 候选发布记录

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
