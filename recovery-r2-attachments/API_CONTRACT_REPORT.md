# PT115 恢复 r2 API 合同

恢复 r1 的实际附件使用通用 `unwrap()`。当助手成功响应包含 `{"code":0,"msg":"success","data":{…}}` 时，字段 data 触发 MoviePilot 标准包装分支，缺少 success 导致「MoviePilot 响应包装不合法」。其调用方已经有 code 判断，但执行没有到达该处。

直接对照阶段 A r2 已发布的 `decode_api()` 和固定 P115StrmHelper 3.1.0 的响应模型。延续先检查 HTTP 状态、识别明确的 success 包装、按助手端点另外识别 code/msg/data、最后检查业务载荷的次序。恢复工具继续单文件分发。共享回归夹具让阶段 A r2 的原发布实现和恢复 r2 同时解码重叠端点的同一份数据及真实 HTTP 序列化响应，可供后续工具沿用。 [阶段 A r2 合同报告](https://github.com/laijunquan216/MoviePilot-PT115/releases/download/pt115-v024-stage-a-r2/API_CONTRACT_REPORT.md) · [助手响应模型](https://github.com/DDSRem-Dev/MoviePilot-Plugins/blob/8cc178621d4be638e46f9b78d574ec9fbf0bd3a7/plugins.v3/p115strmhelper/schemas/api.py#L8)

| 恢复工具端点 | 数据合同 |
| --- | --- |
| GET 插件 runtime | 就绪布尔值、未决和失败计数、活动操作、需重启列表 |
| GET installed | 字符串插件 ID 列表 |
| GET 单项设置 | 目标键、revision、字符串或空设置值 |
| POST 系统设置 | 目标设置对象、changed 布尔值、revision |
| GET 助手 get_status | enabled、has_client、running 三个布尔值。明确的助手包装必须 code 为整数 0 |
| GET PT115 配置 | 原始配置字段类型、云端配置及有效索引根 JSON |
| GET PT115 status | 状态、配置错误、采集器状态 |
| GET PT115 cloud/scans | 启用布尔值及含合法状态类型的任务列表 |
| GET PT115 来源身份 | 插件 ID、可信来源、载荷来源、来源键及 revision |
| GET PT115 来源候选 | 库存完整布尔值及候选来源类型 |
| GET 安装 PT115 | restart_required 布尔值 |

HTTP 200 的 MoviePilot `success=false`、助手非零整数 code、无效或缺失 data 以及不符合端点的载荷均失败。支持合法原始字典或列表、MoviePilot 标准包装、助手包装及标准包装包裹的助手响应。message、msg 和 detail 仅记录结构与类型。401、403、429、一般 HTTP 错误、连接失败、超时、超限、无效 JSON 分别给出固定脱敏原因。429 可用时保留数字形式的 Retry-After 秒数，无值时不生成等待时间。

所有恢复阶段使用相同合同表。容器桥接仅读写 MoviePilot 回环 HTTP，禁止跟随跳转，将受控状态与数据经临时管道交回外层进程。Bearer 通过 stdin 交付，不进入参数、诊断和状态文件。响应若回显 Bearer 会阻断。每阶段 `api-contract-<action>.json` 含请求方法、固定路径、HTTP 状态、预期合同、匹配合同、允许的字段名称和类型及固定失败码。查询参数、响应正文和未知字段名不进入报告。业务拒绝仍会停止原恢复流程。
