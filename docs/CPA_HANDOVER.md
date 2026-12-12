# PT115 封账与 CPA 部署验收记录

2026-12-13，上海时间，qaz-1。当前通过范围为离线封账、独立网关部署及认证方案评估。**组织 API 授权尚缺，未通过端到端验收。正式 Worker 保持停止，未经用户再次确认不得恢复。**

## 1–2 开发状态

详见 [G5 封账记录](G5_CLOSE.md)。控制仓 develop/pt115-v025-r2 的封账提交 9b46ca0，后台独立仓 89bc72a，标签 pt115-g5-close-20261213。后台自然结束本轮后停派，保留原任务、未完成路线、提交前工作树和最终工作树。未杀活动测试进程。手动锁优先于额度恢复。独立副本 518 项通过，九个历史候选和全新安装通过，控制仓 105 项通过。新增多包纠错比较不写计划。正式库推荐影响、完整路径并发、双宿主及网页压力仍待验。未开始 G6。

Lab 原 Docker 控制 socket 不可达。未启动、停止或重建 Lab，无法确认在线状态。两库只读备份、主机配置及依赖归档均留在本机，校验命令如下。每日 CPA 备份不是 Lab 归档。两类备份都在同机，不能覆盖整机丢失。

```bash
cd ~/mp-dev/pt115-workspace/MoviePilot-PT115
(cd runtime/close-20261213 && sha256sum --quiet -c SHA256SUMS)
python3 -B tools/worker/worker.py status
git -C runtime/worker/1797043422330728042-roadmap/work status -sb
```

## 3 CPA 独立网关

- [官方仓库](https://github.com/router-for-me/CLIProxyAPI)在核验时未归档，最近推送于 2026-12-12 UTC。[稳定版 v8.1.23](https://github.com/router-for-me/CLIProxyAPI/releases/tag/v8.1.23) 于 12 月 12 日发布，二进制自报 60c4f9a73。选择 Linux amd64 no-plugin 包，校验 GitHub Release 资产摘要及 checksums.txt。校验同源摘要不代表独立审计。参考[部署文档](https://help.router-for.me/introduction/quick-start)、[配置说明](https://help.router-for.me/configuration/basic)、[管理页面](https://help.router-for.me/management/webui)及固定版 config.example.yaml。v8 字段与旧教程有差异。
- 安装根 ~/pt115-cpa，独立于项目和 ~/.codex。current 指向 releases/8.1.23，管理面板来自[官方 v1.29.6](https://github.com/router-for-me/Cli-Proxy-API-Management-Center/releases/tag/v1.29.6)。每次启动验证 service/pinned.sha256。禁用面板自动升级，使用内置模型目录，无动态插件、局域网发现、外部上游、账号轮换或请求重试。
- conf/config.yaml 是运行配置，data/auth 是独立数据目录，logs/main.log 为轮转日志，总额配置 32 MB，关闭调试和请求日志。管理密钥和下游客户端密钥独立随机生成，仅在本机 secrets/admin 和 secrets/client。目录 0700，文件 0600。两者都不是 OpenAI API Key。凭据及备份未入 Git。
- 用户 systemd 服务 pt115-cpa，codexdev 已启用 linger。ProtectHome=tmpfs，仅绑定安装目录，遮蔽 secrets、backups、downloads 和用户运行目录，安装目录只读，data 和 logs 可写。配置不支持面板持久改写。PrivateTmp、NoNewPrivileges、内存 512 MB。子进程 Landlock 仅准在 8317 绑定 TCP，配置绑定 127.0.0.1，禁止向任何上游建立 TCP 连接。当前没有可计费模型。不是独立 OS 账号，主机 root 和同 UID 进程仍需信任。未来有密钥时应先确认这种信任边界，必要时改为独立服务用户及受控出站代理。
- 实测仅 127.0.0.1:8317 监听。/healthz 200，匿名 /v1/models 401，本地客户端 200 且 0 模型。v0 管理配置匿名 401，v8 普通客户端 401，两版管理员均 200。/management.html 为静态登录页，200 且逐字节匹配，不代表匿名管理权限。未实测 Windows 浏览器。未修改 SSH、BBR、EOS、防火墙或桌面端。
- 仅对无上游的 CPA 主进程做 TERM 演练，systemd 自动拉起，PID 改变，NRestarts=1，复验通过。异常重启间隔 8 秒，5 分钟最多启动 5 次。每分钟本机探活，连续三次异常时仅对仍活动的服务尝试重启，15 分钟内最多一次。手动停止不会自动唤醒。用户服务自启已启用，未重启 VPS 实测。
- 备份计时器每日北京时间 03:15 执行。程序、配置、本地密钥、固定面板、脚本及服务文件归档，内容相同复用已有校验副本。已测试备份、解包和文件比对。未自动归档访问日志、OAuth 文件或上游凭据。初始无上游缓存已停服保存，之后禁用持久 KV。备份为私有明文，不能外传。升级后检查磁盘余量。

### Windows 本地访问

在独立 PowerShell 窗口使用原有 SSH 主机别名，如名称不同只替换最后的目标。无需改原连接。保持隧道窗口打开，关掉即断开转发。

```powershell
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18317:127.0.0.1:8317 codexdev@qaz-1
```

访问 http://127.0.0.1:18317/management.html ，管理地址填 http://127.0.0.1:18317 。仅在自己的私密 SSH 终端运行 `cat ~/pt115-cpa/secrets/admin`，粘贴到本地面板。不要转发、截图、发到对话或勾选共享设备保存。不要导入账号、启用自动更新或填写上游 Key。

### 日常命令（VPS，codexdev）

```bash
cd ~/pt115-cpa
systemctl --user status pt115-cpa --no-pager
systemctl --user list-timers 'pt115-cpa*'
python3 -IB bin/check.py
journalctl --user -u pt115-cpa -n 25 --no-pager
systemctl --user start pt115-cpa-backup.service
sha256sum --quiet -c backups/*.sha256
```

按需单独执行 `systemctl --user stop pt115-cpa`、`systemctl --user start pt115-cpa` 或 `systemctl --user restart pt115-cpa`。升级前备份，将已核验的新版本放入新 releases 子目录，先在独立测试实例验证配置和协议。维护窗口仅停 CPA，原子切换 current 和相应 pinned.sha256，执行探活。回退时停 CPA，将旧包解到新的私有暂存目录，核对摘要和配置，再恢复原链接、程序、面板和校验清单；如修改服务文件需重新加载用户单元。未做跨版本升级演练。

只在明确要卸载 CPA 时执行以下命令，保留安装目录及备份，不关闭用户 linger。不要对通用 Docker 或其他用户服务执行清理。

```bash
systemctl --user disable --now pt115-cpa-health.timer pt115-cpa-backup.timer
systemctl --user disable --now pt115-cpa.service
systemctl --user disable pt115-cpa-health.service pt115-cpa-backup.service
systemctl --user daemon-reload
```

## 4 认证与费用

| 主体 | 凭据及权限 | 用量 |
| --- | --- | --- |
| A 的 Windows 桌面 | 保留原 ChatGPT 登录、PT115-DE、原 SSH 和 App Server，不变更历史、配置或 Provider | 仍按 A 所在工作区权益及管理策略 |
| B、C | 各自使用本人的席位，均无需交付密码、Cookie、Token 或私钥。需要参与 API 管理时由组织按个人身份授予项目角色 | 各自工作区策略，不用于后台共用或池化 |
| 原 Worker | 官方 CLI ChatGPT 登录保留，停止且有人工锁。不能从桌面 A 推定 VPS 登录主体 | 原 5 小时及周窗口，任一剩余 ≤2% 暂停。停服不执行后台模型任务 |
| 拟用 API Worker | 组织批准的独立 API Project 服务账号，仅单一项目，独立配置及凭据。尚未接入 | API 项目计费、模型与速率限制、预算和授权范围。桌面不自动使用该额度 |

[Business FAQ](https://help.openai.com/en/articles/8542115-chatgpt-business-general-faq)区分席位和 API 账单。席位不赋予 API Project 创建、计费或服务账号管理权。[服务协议第 3 节](https://openai.com/policies/services-agreement/)限制凭据共享、第三方密钥转让和绕过使用限制。须核实组织合同、代码传输、VPS 所在地区及第三方本地代理政策。

CPA 技术上提供 [Codex OAuth](https://help.router-for.me/configuration/provider/codex)、[Codex 兼容密钥](https://help.router-for.me/configuration/provider/codex-compatibility)及 [OpenAI 兼容上游](https://help.router-for.me/configuration/provider/openai-compatibility)。这不代表 OpenAI 为第三方接入背书，OAuth 登录能力不等于组织 API 授权。此次不走个人 OAuth。v8 以固定版示例 api-keys.codex 或 api-keys.openai-compatibility 为准。仅有 Chat Completions 转换不能证明原生 Responses 语义兼容。

1. 组织管理员确认允许德国 VPS 经自管 CPA 使用 API 处理项目代码。按 [OpenAI 项目管理](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform)在 [Platform](https://platform.openai.com/settings/organization/projects) 建立独立测试项目，核对 API 付费与组织权限。
2. 在 Limits 仅允许批准测试的模型与速率。设月预算、50%/80%/100% 告警，若界面提供 Enforce a hard limit 则启用，仍有执行延迟。未启用强制限制时告警不等于停费。未经预算确认不发起付费调用。
3. 有权限的管理员在 Members → + Service account 创建独立试验身份。密钥只显示一次，直接存入组织批准的密钥库。API Keys 中收窄默认权限，先仅允许读取模型和测试所需的 Responses 写入，后续按实际缺口审批。不给代理管理组织或账单的权限。
4. 只反馈授权范围、允许的模型和测试金额。不要发密钥。完成授权后再安排一次性受限注入和最小出站放行，禁止把项目 Key 发给第三方服务或写入 ~/.codex。若组织不允许 CPA，保持隔离并另行决定是否测试官方直连。

用量按项目和模型在 [Usage](https://platform.openai.com/usage) 核对，记录时间、成功率、请求 ID、输入/输出/缓存及推理 token、费用与失败类型，不记录正文或密钥。独立计量项目预算、令牌及请求限速，不用 ChatGPT 窗口代替。[限流说明](https://developers.openai.com/api/docs/guides/rate-limits)和[错误码](https://developers.openai.com/api/docs/guides/error-codes)区分临时 429 与余额/预算耗尽。临时错误尊重 Retry-After，有限退避加抖动；预算、认证及权限错误停止、保存并通知。有写入或响应不明时先对账，禁止盲重放。

## 5–8 放行条件和回滚

[Codex 认证](https://developers.openai.com/codex/auth/)、[高级配置](https://developers.openai.com/codex/config-advanced/)和[协议配置](https://developers.openai.com/codex/config-reference/)支持评估后台独立 CODEX_HOME 和自定义 Provider，当前 CLI 要求 responses。仅为可行性结论，尚未生成 Worker API 配置。桌面切换需单独授权，且不能预设 API 与 ChatGPT 功能相同。

| 验收组 | 当前结果 |
| --- | --- |
| 本地管理认证、模型路由、故障恢复、备份 | 通过；空模型，仅基础设施 |
| 上游模型、Responses、流式、函数工具、推理等级 | 待授权，未测 |
| 文件读写、Shell、长上下文、压缩、续接 | 未测；首测仅合成临时仓 |
| CLI exec、独立 App Server、认证故障、429/503、Worker 中断不重复 | 未测；需隔离测试队列，不用正式任务 |
| Worker 新 API 接入、回退及正式恢复 | 未放行。新旧认证不可自动互相回退，原配置和数据保留 |
| 桌面端 A | 未改动，无需重新登录；未操作 Windows 做端到端复验 |

测试顺序为官方最小请求、同输入经独立 CPA 比对、合成代码任务、模拟断点和恢复、人工审核报告。任何关键项失败均继续停止。尚无上游调用、API 账单或 Provider 切换需要回滚。可单独停 CPA，原 ChatGPT 认证保留。后续切换前另行备份新旧配置和队列；失败只回到暂停检查点，等待批准。

### 原模式恢复命令，仅供用户明确批准后使用，本轮未执行

仅适用于仍为本次封存 HEAD 和队列状态、决定恢复原 ChatGPT 模式的情况。先确认剩余权限、额度及历史任务。命令不会切换到 API。如要恢复新 API，须在通过独立验收后另外签发操作步骤。

```bash
set -eu
cd ~/mp-dev/pt115-workspace/MoviePilot-PT115
job=runtime/worker/1797043422330728042-roadmap
test "$(git -C "$job/work" rev-parse HEAD)" = 89bc72a5f5a19f4ee66d5fbfbd93381ef652e901
test -z "$(git -C "$job/work" status --porcelain)"
if systemctl --user is-active --quiet pt115-worker; then exit 1; fi
python3 -B - "$job" <<'PY'
import json, os, sys
from pathlib import Path
p=Path(sys.argv[1])/"state.json"
v=json.loads(p.read_bytes())
if v.get("hold")!="manual-approval" or v["status"]!="queued" or v["updated"]!=1797093466:
    raise SystemExit("队列已变化，停止")
del v["hold"],v["retry"]
os.umask(0o077)
tmp=p.with_suffix(".resume")
tmp.write_text(json.dumps(v))
tmp.replace(p)
PY
systemctl --user enable --now "$PWD/tools/worker/pt115-worker.service"
```
