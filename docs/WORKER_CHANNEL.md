# PT115 后台调用通道 · 2026-12-15

2026-12-15 已恢复 VPS 隔离 Worker。G6 隔离审查及通道验收见下文。开发成果入口见 [G5 最终封账](G5_FINAL.md)。控制仓中的安全改动尚未应用到任何运行中服务。原专项 official 和 run.py 仅留作历史证据，禁止重新执行。Worker 调用 channel.command，原启动器给 w.CODEX 赋值不能改变执行程序。

## 运行条件

- 旧桌面对话在上次审计时实际选择 openai。新会话默认取创建时生效配置和客户端覆盖值，上次全局默认是 cpa。恢复历史会话应复核该线程的 Provider 和连接日志。保留登录 A、PT115-DE、App Server、SSH、用户配置和历史会话。未更改 CPA 服务。
- 通用 Worker 只接受单独审批和任务绑定。没有审批时禁止模型调用。回滚到官方模式也需要用户批准。受限文件 ~/.config/pt115-worker/approved.json 的字段是 provider、model、subject。官方回滚只接受 openai，subject 为当前 ChatGPT account_id 的 SHA256，任务目录 route.sha256 绑定整条通道指纹。二者必须本人所有、权限 0600。本次均未签发。此检查只能绑定本地登录元数据，不能代替服务端用户账单审计或同 UID 强隔离。
- 官方回滚使用白名单环境、显式 Provider 和模型、忽略用户配置并保留 ChatGPT 认证。执行前、执行中和结束前检查绑定。只有官方模式使用账号双窗口额度；任一剩余 ≤2% 时启动前等待重置。执行中达到阈值、异常中断、上游错误和身份变化均人工锁定。检查 state.json 中 reason、step、retry、保留工作树及测试状态，核实未完成部分后再审批，禁止从头重放。
- 正式 API 当前固定拒绝 api_pending，不接受个人 OAuth 或共享入口作为测试替代。api-pending.example.toml 仅展示约定，18318 为暂定回环端口，未开服务。取得授权后先用独立测试 CODEX_HOME、专用本地凭据与单一获准上游，确认不继承桌面认证。上游项目密钥仅由受限代理持有。需要上游身份与模型白名单、无跨主体重试、受限出站、独立预算及限额读数和真实验收凭证后才能另行实现正式放行。禁止把当前共享 CPA 直接当作已验证的后台。
- 每轮 channel.jsonl 只记任务内尝试标识、计划通道、模型、指纹、可用线程 ID、结果和 CLI 用量。原始 JSONL、stderr、工作副本都仅限本机私有目录，不要上传。CLI 用量是轮次汇总，不能证明每个上游请求归属。未来专用代理还需逐请求记录脱敏 ID、来源、上游响应 ID、HTTP 状态、SSE 最终状态、用量和 Retry-After，不记录原始正文和凭据。
- 新 TG 告警使用预设文案，按任务和最近原因去重。无签发或通道变化时仅报错，不切换。若错误明确给出退避秒数则记录最早复核时间，人工锁不因时间到期而消失。实测 CLI 可能丢弃上游退避头，不能自动推算。不得只看外层 200。

## 证据

CPA main.log 中 01:42:53 至 01:53:12 共 150 个 POST 500 的请求 ID 全部对应上游 TCP 443 connect permission denied。原 20261212T164621Z 备份启动器以 Landlock 禁止 TCP connect。现启动器 01:57:15 修改，01:57:55 起看到 200，保留日志中未见同类复发。未捕获内核拒绝审计，具体拒绝层仍是推断。现启动器未重建原 Landlock 限制，不应仅凭注释假定只放行了 443。旧备份直接还原可能重新阻断出站。20 条 200 中 6 条同 ID 关联上游 502 过载，14 条无关联错误不等于已验收。代理配置 request-retry 1、max-retry-credentials 3、max-retry-interval 0，不能据此证明上游尝试次数或严格退避。历史高频重复已发生，未证明无限循环。未修改这些设置。

临时 systemd 单元 pt115-protocol-fixture，调用标识 d113a46b71ba4f4995fa31d9173015cd。真实 CLI 在临时 HOME 使用合成 Responses 接口与无价值凭据，Landlock 仅准 TCP 连接替身端口。两次请求完成工具调用及文件内容核验，另一次恢复同一线程并验证历史标记。401、429、HTTP 200 内嵌 response.failed、缺少流终止事件各一次，均非零退出。无真实推理，模拟用量无计费意义。正式任务仍为 ephemeral，靠任务状态和工作树续接，临时持久会话测试单独进行。未验证真实模型、真实 CPA SSE、长上下文压缩、真实 API 预算、异常时真实 TG 端到端以及跨服务逐请求对账。

参考 [Codex 配置](https://developers.openai.com/codex/config-reference/)、[CLI JSON 事件](https://developers.openai.com/codex/noninteractive/)、[Responses 流事件](https://developers.openai.com/api/docs/guides/streaming-responses/)。

## 真实上游首次授权入口 · 2026-12-13

18318 仅是早期样例，取消默认使用它的计划。本机 8317 继续保留，不把个人 OAuth 池、管理密钥或本地访问密钥视为项目授权。现服务加权路由、最多 3 个重试凭据、用量统计关闭。仅凭前缀或客户端密钥尚无法证明专用主体隔离。若指定必须经 8317，先单独核实服务端强制绑定、无跨主体重试及独立计量，未批准不得改现有服务。

建议组织批准后先单次直连 https://api.openai.com/v1/responses 验证专用项目，不新增常驻服务。此项不证明 CPA 或 Codex exec 兼容。工具 project_probe.py 和 project-probe.service.example 未部署。仅准指定临时用户单元运行，复制受审的 project_probe.py、channel.py、limits.py 到独立库目录，状态目录新建且权限 0700。仅在授权后通过私有终端安全安装项目凭据及受限 approval.json（0600，绑定固定 host、model、key_sha256、scope=one-responses-request 和一小时内 expires）。不要在聊天或命令行传密钥。不得复用首次尝试目录重试。仅以假凭据测试过解析与次数上限，未验证实际联网和项目权限。

固定最小合成输入、64 输出上限、无工具、单个 POST、无自动重试。直接 HTTPS 客户端固定域名且验证证书，不跟随重定向、不读代理配置。Landlock 仅限本进程 TCP 出站 443，端口限制不等于域名限制。真实 DNS、TLS 和 systemd 凭据注入待验证。首测前复核价格和用户费用许可。核对请求 ID、SSE 最终状态、用量和平台项目记录，后续 Codex 测试需另行预算及授权。维持正式 API 锁。

## 2026-12-13 本地密钥轮换后的状态

停止之前提出的付费项目首测路线。18318 未启用。8317 仅轮换本地客户端密钥，登录脚本从权限受限的 ~/pt115-cpa/secrets/client 读取。旧进程环境不会自动更新，不能重新允许旧密钥。未更改后台认证批准或恢复锁。旧版 CPA 启动器与旧密钥均不可覆盖现网。

CPA 备份现在使用 .tar.gz.gpg，三份原备份在加密后已解密逐字节比对。原 .tar.gz.sha256 用于核实解密后的历史原件。新备份由 bin/backup.sh 流式加密。恢复时先在 ~/pt115-cpa 目录核验对应 .gpg.sha256，再用以下命令提取至新的私有目录，仅在人工复核后选择必要文件。务必将备份口令另存组织批准的安全保管库。只保存加密归档无法恢复。

```bash
set -euo pipefail
umask 077
cd "$HOME/pt115-cpa"
read -r digest archive < backups/index
sha256sum -c "$archive.sha256"
restore=$(mktemp -d)
vault="$HOME/.config/pt115-cpa-backup"
gpg --homedir "$vault" --batch --no-options --pinentry-mode loopback --passphrase-file "$vault/passphrase" --no-symkey-cache --decrypt "$archive" | tar -xzf - -C "$restore"
```

## 2026-12-13 最新授权：固定 CPA 8317

仅批准本地 cpa、http://127.0.0.1:8317/v1、gpt-6.3-astra。历史 API Project、18318 和原官方启动器均不用于 G6。后台配置绑定 CPA 入口和受限客户端密钥指纹，不能据此推断网关背后的账号。授权记录只写指纹，不保存密钥副本。每个新任务需独立 route.sha256，凭据变更会暂停；禁止解除旧队列的人工锁。Landlock 子进程仅准 TCP 8317，隔离 HOME、关闭 CLI 两类自动重试、禁用 WebSocket 以便审计 POST。无法由此证明网关内部没有重试。额度以实际限流和退避为准，没有跨账号使用量数据，不读桌面账号作为替代。

明确拒绝且尚未执行工具、没有结果、时间窗只观察到一个 POST 时，按上游退避加 3 秒再试，缺时间则等 360 秒加 3 秒，单步最多三次。结果不明、工具已启动、流中断或认证错误保留现场告警。多请求并发窗口日志不可作账号归属证明。不要在失败后直接重放工作树。

G6 检查点见 runtime/g6-cpa/work 的 3f9f54f 和 runtime/g6-cpa/g6.bundle。真实 exec 指标提取试点的请求、退避、用量、TG 回执时间见 runtime/g6-cpa/channel.jsonl。首轮和第二轮 502，第三轮 turn.completed。原 Lab 控制 socket 离线，所有测试只使用独立副本。不可回退到控制仓 HEAD 当作插件开发基线。

## 2026-12-13 单认证对照与后台验收

**真实只读调用和隔离审查通过，正式自主开发未放行。** 本节更新初装及早期未测结论。时间为上海时间，CLI 事件从 UTC 换算。依据本机 CPA main.log、对应 exec 事件、Worker channel.jsonl 与 result 事件核对。未发新请求。

| 时间 | CPA 请求 ID | 应用层结果 |
| --- | --- | --- |
| 04:41:34 | 88630e5a | HTTP 200，stream execution failed，gpt-6.3-astra 返回 server_is_overloaded，Retry-After 316 秒。CLI turn_aborted |
| 04:45:38–39 | — | 两条认证文件变更，对应用户报告停用另两个认证的时段 |
| 04:46:32、36、45 | d8bd3d74、41b5bd07、6fb1e707 | 三次本机 POST /v1/responses 均 200，逐秒对应 cpa 同模型 exec 的两次 Shell 调用返回和最终 task_complete。读到 Git 和 G6 文档 |

04:46:27 开始的独立 exec 累计输入 43912，缓存 35456，输出 538，扣除缓存为 8994。与用户报告 A 成功 1→4、失败 0 一致。时间和事件高度吻合，缺少贯穿 CLI、网关与上游主体的共同标识。未单独留存原始 response.completed 帧。04:41 的流失败可解释重连现象，无法逐次还原客户端重连。后一次独立调用开始时距错误仅 293 秒，主体可能不同，无法据此判定冷却失效。

### 归因及边界

- 当前三个认证的非敏感标记均为 codex/team，一启用两停用。未见显式 scope、模型清单或排除字段。用户报告另两者各成功/失败 1/5、3/2，缺模型及时间分组。A 有该模型实际成功证据，另两者的授权范围、模型可用性和容量池均待证。面板累计值不能证明单次路由。
- 直接证据指向上游流内过载。该次无明确权限拒绝。相同协议完成多轮工具调用，固定协议不兼容可能性低。认证组合与时间同时变化，可能是分配到不同主体或容量随时间恢复，无法断定全局容量不足、某个账号无权或调度缺陷。
- 当前 conf/config.yaml 与初装记录有差异。按随版 config.example.yaml，weighted-round-robin 下 request-retry=1 允许特定 HTTP 失败额外一轮，每轮 max-retry-credentials=3，max-retry-interval=0 不等待凭据冷却，仍允许无需等待的重试。流内错误能否触发该策略未证。请求明细、调试及 usage-statistics 配置关闭，缺逐尝试路由、冷却和重试轨迹。不能从 POST 数推断内部次数或认定重复请求。HTTP 200 可伴随流失败，须核对终态。保持单认证，不自动切换主体或 Provider。

### G6 实证与待验

- 5f35bb52 为指标提取试点。另核实 runtime/worker/1797105439843518959-g6review 对 3f9f54f 的真实只读审查。4698e161、eeb70b13 窗口完成工具取证后过载，turn.failed。保存证据并退避后只归纳，52fcaf76 返回 200、turn.completed、退出 0，无命令重放。复核见独立仓 e4f6e59。
- 1797105931102119354-g6scope 两轮过载后第三轮 d72292e2 完成，检查点 2b32a78，历史专项日志 14 项通过，manual-approval 保留。
- 正式放行前仍需隔离验证单主体持续稳定性、上游尝试次数和冷却、认证失败与限流传播、受控写入及中断后对账防重、长上下文压缩续接、无人值守多任务恢复及异常通知闭环。保留 8317 路由锁、检查点、退避、Telegram 和人工锁。正式恢复须另行确认。

## 上游过载自动续试

CPA 已确认的 502/503/504 或明确 over capacity 仅作为过载处理。每次失败后保存状态，180 秒后启动一轮新的 GPT 开发请求。同一工作副本和检查点不变，提示新会话先检查未提交差异及结果日志，不重放上一会话已执行的命令。

每轮首次请求后最多重试三次。第三次重试仍过载时，标记自动暂停并将本轮计数归零。此次等待仍为 180 秒，到期后由调度器在下一次轮询时启动新一轮。每轮暂停及恢复时各排入一次 Telegram 通知。该流程持续重试，不因过载次数自动停止。HTTP 429 等限额响应不混入过载策略。明确鉴权错误、路由错误、检查点不一致及其他安全失败仍按人工复核处理。上游 Retry-After 不覆盖本地三分钟间隔。
