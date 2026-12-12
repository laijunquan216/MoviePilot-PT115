# qaz-1 隔离开发环境与续接记录

2026-12-12 上海时间。分支 develop/pt115-v025-r2，接管点 429e64b，候选 0.2.5.2，V7。V0.3.0 停留在 G0，业务进度沿用约 28%。本文件只授权范围内的实验室流程，正式环境继续冻结。

## 续接入口

在 MoviePilot-PT115 根目录执行。先读 AGENTS.md、本文、DEVELOPMENT.md 和本轮涉及的验收文档。参考目录为文件快照，不具备独立 Git HEAD 证据。

```bash
bash tools/lab/status.sh
bash tools/lab/run.sh
# 需要重演升级及回退时改用
bash tools/lab/run.sh drill
```

status 只读最近报告。run 会先跑 Python 和打包，再启动或复用专属引擎、检查基线、运行真实网页和两套浏览器夹具、复查数据库并分类日志。首次准备依赖需要网络和正常的用户命名空间，Codex 受限沙箱内需授权以 codexdev 在沙箱外执行。不要 sudo。引擎未注册为系统服务，重启后按需启动。无额外定时任务。

每次回归单独写 runtime/lab/reports，latest 记录路径。commit 记录当时 HEAD，progress 逐阶段追加，只有 complete exit=0 表示整个流程通过。额度耗尽后，下一次会话先运行 status，检查工作树、未完成阶段及对应日志。如果任务仍持锁则等原任务结束，非正常中断先检查容器，保留失败目录，再运行 run 重新验证。脚本没有额度查询或自行唤醒 Codex 的能力。缺少明确的新授权时不推进 G0。

## 隔离与接口

- 固定 qaz-1、codexdev 和项目路径。runtime/lab 为私有目录，含测试密码、配置、引擎、备份、截图及日志，禁止提交或原样分享。专属 socket 为 /run/user/1002/pt115/docker.sock。只在项目根通过 source tools/lab/env.sh 使用。只针对 pt115-mp 及本轮 pt115-drill 容器操作。
- Rootless Docker 29.10.2，禁用默认网桥。仅拉镜像和安装 npm、pip 依赖需要外网。依赖准备容器使用 Rootless 引擎的网络，未挂载测试配置。宿主与构建、夹具使用 none，真实浏览器只共享 pt115-mp 的断网命名空间。无端口发布。官方镜像绕过入口更新器，按 docker/backend.sh 启动 app/main.py。静态文件取镜像 /public，浏览器拦截本地资源，真实 API 经容器回环 3001 访问。未验证 Nginx、TLS 或公网代理。
- 对照 MoviePilot app/api/endpoints/login.py 的 initialization、access-token 和 app/schemas/initialization.py 生成测试用户。app/runtime/config.py 的 PLUGIN_LOCAL_REPO_PATHS 配合 app/api/endpoints/plugin.py 的 install、GET/PUT 配置。仅 lab-only 虚构下载器历史，关闭 qB、助手、云扫描及远程校验。插件 __init__.py 的 status 检查 disabled_unverified_redirect，store.py 对应 pt115.sqlite3。前端路由来自 MoviePilot-Frontend/src/router/index.ts 与 pages/plugin/app.vue。
- 首次安装只允许基线清单，更新工作树不会自动覆盖实验室。drill 短暂停止基线，复制 state 与 repo 并逐文件校验 SHA256。副本只改两个版本字段为 0.2.5.99，通过真实本地安装接口更新。检查预期版本不符后，用原快照在新目录及新容器重建，验证后停止，退出时启动原容器。绝不回退到有风险的旧候选。保留所有副本，演练前留意磁盘。中断后如有残留试验容器，按本次日志对应 ID 核实后仅停止该容器。不要全局清理。
- 若真实回归失败，查看报告内阶段名和日志。logs.py 汇总整个当前 moviepilot.log，断网 TMDB 报错单计，插件错误或 traceback 阻断，其余错误需审核。新装依赖的间接版本仍可能变化，两个镜像及宿主镜像均按摘要固定。

## 验收记录与待办

- [x] M5 官方镜像后端 v3.3.2、内置前端 v3.3.3，healthy，none，端口绑定为空。无管理员操作。
- [x] M6 重建候选包，清单 e4012c9f…，真实宿主安装、配置回读及重启通过。入口 1e63d1fa…、收据 fed15b88… 与 r2 记录一致。合成空库，未导入 NAS 数据。
- [x] M7 Python 90 项、Node 消息、双构建、Chromium 3.3.0 和 3.3.2 前端夹具、真实登录及云端索引刷新 HTTP 200。夹具 22 图，真实页面 1 图。两次构建一致，签入版和重建版仅 remoteEntry.js 不同，单字母标识符归一后文本相同。entry.sh 限定已验摘要对，不改签入产物。
- [x] M8 backup.xdIMCAMt，记录 runtime/lab/drill.log。宿主身份 revision 2 → 3 → 2，恢复版收据一致，V7、27 表、快检和外键通过。验证范围为版本及收据变更、快照恢复，不含业务迁移或整机灾难恢复。
- [x] M9 版本化操作说明、阶段日志、截图和续接入口。
- [ ] 后续可增加宿主 3.3.0 实例、非空合成库故障演练及依赖锁定。未经授权不连接 NAS、真实 PT 或助手，不恢复远程字节校验，不发布、不推送。

## Telegram 私聊通知

在 qaz-1 的 codexdev 交互终端执行一次 `python3 -IB tools/lab/notify.py pair`。使用专用 BotFather 机器人，隐藏输入令牌，在两分钟内向脚本显示的机器人私聊发送随机码。仅绑定成功收到测试消息的私聊。已有配置或机器人启用了 webhook 时拒绝配对。凭据保存在 runtime/telegram.json，权限 0600，不进 Git、容器和演练快照。禁止将令牌粘贴到会话或命令行。

后台按 docs/BACKGROUND_PROGRESS.md 的二级标题识别 G 阶段。进入新阶段时汇总上一阶段工作、可核对的离线测试数字、当前重点和验收范围。阶段切换不表示验收通过。每个任务的 telegram-stage 只在 Telegram 确认发送后更新，同阶段的小步与常规回归成功保持静默。任务结束、阻塞或异常单独提醒。run.sh 仅回归失败时通知。发送失败记入报告，不更改回归退出码。日常操作尽量在项目根直接使用 `bash tools/lab/run.sh`。需要用户介入时，从项目根运行 `python3 -IB tools/lab/notify.py blocked setup`，可将 blocked 换为 approval、decision、access，将 setup 换为实际阶段。只发送预设文案和数字，禁止转发工作副本原文、原始日志或凭据。通知依赖宿主网络权限，若恰好被权限阻断、会话暂停或额度耗尽，无法保证提醒送达。无常驻监听，不接收远程命令。

## G1 及额度续接

2026-12-12 用户批准 G1，未批准 G2。运行 `bash tools/lab/run.sh g1` 在常规回归中加入历史候选矩阵及官方双镜像断网合同。当前基线仍为 r2，未安装 V8。

- 依据 app/sdk/media.py、app/domain/metainfo.py、app/schemas/media.py 验证本地名称、年份、来源和无效身份。首次在未装配系统配置服务的测试宿主触发异常，按 app/application/recognition.py 与 configuration.py 注入空规则配置。HTTP 认证使用宿主路由与测试账号，单项和批量禁用路径保留 409，旧配置通过独立替身验证。宿主合同期间阻断并统计 Python connect 和 DNS，容器禁用外网。
- tests/test_g1_migration.py 调用候选 store.py 的备份和迁移代码，仅在测试进程追加两张临时合同表与一个索引。以 check_upgrade_matrix.seed 生成非空 V7，核对原 27 张表、快检及外键。覆盖三处语句错误、提交前子进程退出、重复打开、旧代码拒绝高版本、新路径恢复及保留高版本副本。没有冻结正式 V8 DDL，不代表完整业务迁移通过。
- `bash tools/lab/checkpoint.sh` 仅读取当前线程最近的额度事件。0 表示两窗口有余量，75 表示触线，2 表示未知。五分钟以前的数据不能用于确认恢复。正常额度暂停和恢复不另发消息。标记在 runtime/lab/quota.paused。脚本没有后台调度，等待依赖当前会话，关闭桌面端、断线或平台终止后不能保证自动唤醒。无权以其他账户或绕过审批方式续跑。

G1 本轮报告 runtime/lab/reports/20261212T023627Z.jWauYEd1，complete exit=0。两版各通过宿主合同及 7 个专项用例，8 个旧候选和全新安装通过，真实页面及双夹具共 23 张截图，Telegram 无发送失败记录。统一流程当时 96 项 Python 通过，新增额度边界两例后另跑全量 98 项通过。已完成本轮 G1 验证，下一步等待用户决定，禁止自行进入 G2。

## VPS 独立后台

2026-12-12 在 qaz-1 使用 codexdev 用户服务 pt115-worker.service，已启用 linger。系统用户管理器加载项目下 tools/worker/pt115-worker.service。与桌面会话独立，关闭电脑后仅处理已入队任务，不接管聊天记录。手动修改服务代码后在任务空闲时重启用户服务。任务队列不是 Telegram 命令接口。

在项目根以 codexdev 使用以下命令。仅将用户已批准的有限开发任务作为标准输入交给 enqueue，禁止输入凭据。已授权按路线从 G2 继续隔离开发。每项任务从入队时的本地 HEAD 独立克隆，不包含未提交工作，移除 origin。独立沙箱运行 codex exec，保留 work 和 result 文件供验收，禁止自动合并或推送。不同任务不会自动继承其他副本的改动。

```bash
systemctl --user status pt115-worker
python3 -B tools/worker/worker.py status
printf '%s\n' '仅运行 python3 -B tests/test_g1_migration.py 并报告结果' | python3 -B tools/worker/worker.py enqueue
systemctl --user stop pt115-worker
systemctl --user start pt115-worker
```

每 15 秒看队列，空闲不查询模型。任务前及运行中约每 30 秒经本地 app-server stdio 读取 account/rateLimits/read。任一窗口剩余 ≤2% 时停止模型进程组，保留磁盘修改，等触线窗口最晚重置时间后重新核实。未知时暂停并退避 5 分钟。采样存在延迟，不能保证永远保留 2%。续接用原任务和工作副本新开 CLI 会话，不保留模型内存，禁止队列承载外部不可逆操作。单次最长 30 分钟，异常转 blocked 等待处理，检查 runtime/worker 对应目录；私有日志不外发。Telegram 发送失败记录 undelivered，断网或主机停机无法即时提醒。

实测任务 1797043233065131543-3dcc5c 在独立用户服务完成 G1 迁移 3 项。模拟测试覆盖双窗口、运行中暂停、恢复和异常。没有真实耗尽额度、整机重启或物理关机实测。
