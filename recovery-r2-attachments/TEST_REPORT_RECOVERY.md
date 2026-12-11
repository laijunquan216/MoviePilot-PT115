# PT115 V0.2.4 恢复 r2 回归报告

候选代码基线为 `bd4c2974b6db21ad7b3707d2e339539534a3caf7`。原候选 ZIP SHA256 为 `c40b38311e750fd4aa2950650fc3fb0dc76fdc61b5dd8bb3b6ccdb6540e16cee`。恢复 r2 仅修订恢复工具 HTTP 合同和分阶段诊断。

| 环境 | 实测结果 |
| --- | --- |
| 固定 MoviePilot 3.3.0 官方镜像应用层、提取的 Python 3.14.7 | HTTP 合同 7 项和 P0 恢复专项 5 项均通过 |
| 固定 MoviePilot 3.3.2、锁定 Python 3.14 | HTTP 合同 7 项和 P0 恢复专项 5 项均通过 |
| 独立 Python 3.11 | 合同 5 项通过，宿主装配和受限环境下的 HTTP 回环各跳过 1 项。P0 4 项通过，跳过 1 项宿主源码测试 |
| 原阶段 A r2 Python 3.11 | 接口合同 15 项、升级步骤 5 项通过 |
| Python 3.13、3.14 原插件回归 | 各 71 项通过 |

合同测试覆盖全部 11 条固定接口。以两版实际 MoviePilot ASGI 路由序列化及固定助手 ApiResponse 模型生成 HTTP 响应，对照阶段 A r2 在重叠端点的解码。助手正常原始包装 `p115:helper` 通过，r1 直接复现现场错误。另测原始及嵌套包装、错误 payload、HTTP 200 业务失败、401、403、429、HTTP 错误、非 JSON、重复 JSON 键、回环跳转保护及诊断脱敏。对 diagnose、recover、verify、verify-restart 逐一注入 HTTP 失败，确认报告保留而恢复未继续。

原 P0 专项覆盖撤去临时仓导致回退、保留持久仓时启动选择、当前 V7 的一致性快照与 WAL、版本不兼容、恢复中断和重复执行。固定宿主的启动源码部分离线运行，Docker 容器和真实 NAS 重启未执行，现场恢复与重启通过仍是 P0 关闭条件。
