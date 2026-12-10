# V0.1.0 开发进度与测试报告

## Phase 01 基线

恢复了前一轮会话的技术决策，核对 10 份 Markdown 文档、相对文件链接、接口文档中显式标注的 MoviePilot 源文件路径和四个参考仓库的 HEAD。对初始提交文件扫描私钥头、常见令牌前缀和疑似凭据赋值，并人工复核文档中命中的安全术语。基线提交为 `02b0c1e`。

## V0.1.0 阶段 1

- 已建立插件入口、V3 索引、原生配置、只读状态页与状态 API，观察默认停用。API 声明需要宿主登录令牌及当前启用的管理员身份。
- `python3 -B -m unittest discover -s tests -v` 运行 4 个测试，全部通过。覆盖配置回读、非法配置、禁用、索引及路由声明、参考源码中的 SDK 符号。
- T01 部分验证。离线插件加载用 SDK 和 FastAPI 替身。固定参考版本为 MoviePilot 3.3.2，要求 Python 3.14。本次执行环境为 Python 3.13.5，真实宿主导入、插件发现、浏览器保存流程和实际 HTTP 权限待验证。`>=3.3.2,<4` 是初步声明，最低兼容版本尚未实测。

## V0.1.0 阶段 2

- 已实现插件私有 SQLite、版本迁移、采集进程所有权、事件幂等键、批次事务、游标和缺口记录。停用、重载和关闭释放所有权。后续阶段随采集模块增加其业务实体。
- 离线覆盖数据库重启、幂等、只读查询、并发读快照、第二写入器拒绝、批次失败回滚、迁移失败回滚及拒绝较新版本。磁盘满分支用模拟异常验证；宿主线程停止和真实宿主重载仍待实际采集接入及联调。
- 首次新增数据库测试时，替身加载结束会恢复模块表，测试随后找不到插件模块。改为从已加载插件实例的模块命名空间读取数据库类后重跑，共 8 项通过。

## V0.1.0 阶段 3

- 已接入下载受理和整理成功／失败事件、后台投影与回补。可确认的宿主历史 ID 用于合并，宿主事件键只存摘要。回补每来源每轮最多 10 页，每页 100 条，超过上限记录覆盖缺口。仅纳入显式配置的下载器。
- 11 个离线测试通过。T03 覆盖四种下载受理动作、携带历史 ID 的事件重放、历史重叠分页、缺 Hash 的整理记录、旧记录的未知字段和敏感字段排除。未携带历史 ID 的事件保留独立证据，未对相近记录强行合并。无下载器标识的整理仍需文件关联补充。
- 停用时通知采集器退出。旧线程超出等待时间时保持数据库写入锁并阻止下一代启动，待返回后释放。固定宿主下的阻塞和重载实测留待验证。

## V0.1.0 阶段 4

- 从 MoviePilot SDK 读取已启用的 qB 实例配置，单独构造只读客户端。检查固定宿主确认其下载器初始化／重连可能写入未完成文件后缀设置，因此采集不实例化宿主下载器。只查询有 MP 来源证据的 Hash、任务与文件清单。
- 保存任务代次、选中文件版本、容量、观察时间和 PT 计量区间。历史基线单列。只有同一选集、计数增量吻合、来源可归属且优惠有效的区间才给估算。宿主可能默认倍率为 1，单凭该字段保留未知。实际站点结算在本版为空。
- 15 个离线测试通过。T04/T05 覆盖多文件选集、同 Hash 不同下载器、任务缺失后重加、无效时间、查询失败不推进缺失、容量和倍率计算及大整数。连接、实际字段和站点口径需授权环境验证。

## V0.1.0 阶段 5

- 115 日志采集仅打开显式配置的常规文件和同名数字轮转副本，拒绝符号链接。事件、游标和缺口同事务保存。记录上传尝试、结果、方式和 STRM／元数据／源删除意图。仅凭文件名的模式证据不建立关联。
- 19 项离线测试通过。T06–T08 已覆盖两种底层模板、路径与关联号闭合、无归属日志、重命名轮转、重启、半行、截断、非法 UTF-8、超长行，以及失败事务不推进游标。
- 非零覆盖缺口由本地证据给出。高速轮转漏行、copytruncate 后副本去重、缺日志级别的独立诊断、多组同路径、迟到或乱序事件仍需补充验证。现有文件关联仅接受能用采集版本和全路径唯一证明的记录。

## V0.1.0 阶段 6

- 已加入管理员只读统计 API、任务与文件分页，以及宿主 Vue 数据页。可按影视名称或资源 ID、站点、业务日期和上传结果筛选。统计页展示观察覆盖、未归属日志、异常、成功率分母和上传结果图表。
- 固定宿主为配置和数据页共用渲染模式。随联邦资源同时提供 `Config` 和 `Page`；构建产物缺失时由宿主原生配置及基本状态页回退。配置保存仍使用宿主流程。
- 22 个离线测试通过。T09 覆盖同一读快照的汇总与分页、资源去重、四项筛选、文件下钻、空结果、零分母及错误参数。Node 20.19.2 下从锁文件依赖成功构建 Vue 联邦资源，`node --check` 通过。宿主浏览器和移动端插件壳待联调。

## V0.1.0 发布前复核

当前交付为本地候选版本，正式环境的验收尚未执行。

| 验收 | 本次可复核结果 | 后续验证 |
| --- | --- | --- |
| T01 | 固定 MoviePilot 3.3.2 测试装配中验证 V3 插件发现、SDK 导入、配置重载、索引版本和动态路由。真实宿主令牌验证及角色依赖通过管理员、普通用户、停用账号、匿名和仅 API Key 的 HTTP 用例。 | 用户读取端口和动态站点资源使用替身。最低兼容宿主版本及完整安装过程待确认。 |
| T02 | SQLite 真正触发 `SQLITE_FULL` 时游标和事件共同回滚。通过旧版迁移、迁移前备份完整性、回滚、拒绝更高版本、进程写入所有权和 WAL 快照并发。 | 未测试生产存储卷的锁语义和真实磁盘故障。 |
| T03 | 回放、带历史标识的合并、四种受理动作、分页与缺字段场景通过。MP 历史、qB 文件与上传结果到管理员查询有贯通测试。 | 旧广播缺持久标识且无法唯一关联时保留独立证据。高流量分页覆盖与实际跨容器路径待实测。 |
| T04–T05 | 使用固定 qB 客户端，拦截并验证只发出种子任务和文件列表查询。离线覆盖选集、任务代次、异常和估算口径。状态相同且计数不变时不新增采样。 | 目标 qB 部署版本、真实字段可用性和站点优惠证据待实测。仅有宿主默认倍率 1 的记录保持未知。 |
| T06–T08 | 模板、可证明前缀的 copytruncate、重命名轮转、重启、截断、超长行、事务回滚、完整路径关联、同一多文件任务只成功一个时的部分状态通过。无唯一关联证据时保留 UNKNOWN。 | 高速轮转期间不可观测缺口、日志级别抑制、多组同路径、真实并发／乱序和助手部署日志合同需在授权环境复核。 |
| T09 | SQLite 读快照的汇总与分页、四项筛选、文件下钻、未知值与比率分母通过。Chromium 已加载实际 Vue 联邦构建，验证筛选、分页、文件详情、配置初始值和保存事件。 | Chromium 用合成 API 验证页面。完整 MoviePilot 浏览器保存流程和移动插件壳待联调。 |
| T10 | 暂停、重复配置、旧采集器阻塞时拒绝双写、停机排空已接收事件和释放写入锁通过。动态 HTTP 路由为 GET。下载器合同测试只放行查询端点。 | 真实宿主的长时间积压、外部 I/O 和部署后的资源占用尚未测量。 |

- `python3 -B -m unittest discover -s tests -v` 在 Python 3.13.5、3.14.0 各运行 28 项，全部通过。使用参考仓库的锁定依赖，`tests/check_host_contract.py` 和 `tests/check_browser.py` 分别通过隔离宿主合同和本地 Chromium 联邦页面验证。
- 审核修复包括显式要求管理员登录的 Bearer 令牌、下载器凭据范围和 TLS 校验、旧广播合并顺序、停机事件排空、迁移前备份、日志轮转与筛选控件可访问名称。发布前检查未发现常见明文凭据格式。
- PT115 只写插件私有配置、SQLite 和迁移备份。采集库保留历史及诊断证据，目前没有自动清理历史的策略。启用高流量观察前需要按实际数据量复核保留周期。
- 未连接正式 NAS、实际下载器、115 或 Emby，未修改参考仓库、Docker 或现有服务。生产联调、发布和部署仍需授权。

## V0.1.1 候选版 · MoviePilot V3.3.0 兼容性

2026 年 12 月 10 日起以 V0.1.0 候选提交 `b8e6ca369f3338b885ec3f1a297b9ec149b348d1` 为基线，在独立 `release/v0.1.1-mp330` worktree 验证。各参考源由官方标签归档解压到独立目录。原有 V3.3.2 开发参考目录和 V0.2.0 开发工作区保持独立。

| 官方源码 | 标签 | 提交 |
| --- | --- | --- |
| [MoviePilot V3.3.0](https://github.com/jxxghp/MoviePilot/tree/v3.3.0) | `v3.3.0` | `39e6617a975078f17c1ab649cc6afdd6235f9e72` |
| [MoviePilot V3.3.2](https://github.com/jxxghp/MoviePilot/tree/v3.3.2) | `v3.3.2` | `f94db6ee8dc273ae8246083964e9017867e9b3ec` |
| [前端 V3.3.0](https://github.com/jxxghp/MoviePilot-Frontend/tree/v3.3.0) | `v3.3.0` | `c630c7992eebfd8cb74bf61084df6466aacae4e3` |
| [前端 V3.3.2](https://github.com/jxxghp/MoviePilot-Frontend/tree/v3.3.2) | `v3.3.2` | `dca773e386c7697beb4384769ff57109666c2021` |
| [前端 V3.3.3](https://github.com/jxxghp/MoviePilot-Frontend/tree/v3.3.3) | `v3.3.3` | `8eba5229205858af55d36334ea703006af0fc72e` |

后端发布源码的 `version.py` 将 V3.3.0 配对前端 V3.3.0，将 V3.3.2 配对前端 V3.3.3。依赖按各自官方 `uv.lock` 安装到独立 Python 3.14.0 虚拟环境。两套锁都使用 FastAPI 0.141.1、qBittorrent API 2026.6.0 和 Playwright 1.62.0。Rust 组件分别是 0.3.16 和 0.3.17。

| 核对项 | V3.3.0 与 V3.3.2 对比及复核 |
| --- | --- |
| SDK 与插件加载 | `app/sdk/{chain,events,queries,security,services}.py`、`app/sdk/plugin/base.py`、`app/runtime/extensions/plugin/{loader,projection}.py`、市场客户端与包安装器相同。核对了 V3 索引、类发现、`get_data_path()`、渲染模式和启停重载。 |
| 事件 | `app/schemas/event.py`、`app/runtime/events.py`、`app/runtime/event/{contracts,binding}.py` 相同。用真实事件管理器投递下载受理及整理成功、失败，确认事件键、历史 ID、下载器和任务 Hash 能被采集并归并。 |
| 历史查询 | `app/sdk/queries.py`、`app/schemas/query.py`、`app/application/query.py`、`app/db/adapters/query.py` 相同。新版下载历史 Oper 增加异步列表的归属过滤，PT115 使用的同步 `query()` 和分页合同相同。真实 SQLite 回补覆盖 `page/count/sort=date`、下载及整理快照，并与事件合并。 |
| 下载器 | `app/application/{downloader,service}.py` 相同。通过真实 `DownloaderHelper.get_config()` 检查名称和启用状态，验证实际锁定 qB 客户端仅请求任务、文件查询。服务配置和 HTTP 响应均为夹具。 |
| 管理员和路由 | `app/api/dependencies/auth.py`、`app/adapters/web/security/access.py`、`app/adapters/web/plugin/routes.py` 相同。使用真实 FastAPI 动态路由与宿主令牌编码，账户查询端口用夹具，覆盖匿名、普通用户、停用账号、仅实例 API Key、管理员、参数错误及方法限制。 |
| Vue 前端 | `federationLoader.ts`、桌面配置对话框及插件卡片页面入口合同一致。V3.3.2、V3.3.3 前端新增联邦样式管理及插件壳的样式租约，`Config`、`Page` 的 ESM 联邦接口保持一致。Chromium 以官方联邦运行时代码加载原始产物，验证样式、配置保存事件、筛选、分页和文件详情。 |

在保留旧版本门槛的情况下，V0.1.0 已通过 V3.3.0 的原有 28 项测试、宿主合同、浏览器测试和新增接口合同。因此 V0.1.1 不需要额外运行时兼容层，只更新版本、最低宿主要求和回归验证。候选版生产 Python 代码仅更新插件版本，所有 Vue 构建产物与 V0.1.0 一致。

### 候选版回归结果

| 测试 | MoviePilot V3.3.0 / 前端 V3.3.0 | MoviePilot V3.3.2 / 前端 V3.3.3 |
| --- | --- | --- |
| 现有离线测试 | 28 项通过，0 跳过 | 28 项通过，0 跳过 |
| 真实宿主合同 | 通过 | 通过 |
| 原有 Chromium 组件测试 | 通过 | 通过 |
| Chromium 加载官方联邦运行时 | 通过 | 通过 |

在两套宿主中，候选清单经实际宿主版本检查及默认市场安装计划判定可用，且宿主成功从本地仓安装候选内容。V3.3.0 下，用旧门槛进行对照的准入检查按预期拒绝。前端夹具验证实际联邦产物及其样式，完整 MoviePilot 页面壳、在线市场下载、真实 qB 登录和生产日志仍需现场验收。

V0.2.0 以提交 `75d97966d3b4b2e6663e35014396cb4a16ca35ec` 的临时快照做了独立复核。该提交的现有宿主合同在 V3.3.0 上通过，包含 115 存储读取投影夹具。V0.1.1 没有需要立即移植的运行时代码，避免整提交合并后覆盖 V0.2.0 的版本号、云端接口或前端产物。后续若 V0.2.0 也要支持 V3.3.0，应在该分支单独引入测试矩阵，并对新增云端能力完成回归后再决定版本门槛。本轮未合并开发分支、未推送 GitHub、未连接正式 NAS。

### 本地复跑

指向该版本官方源码根目录，在锁定依赖的 Python 3.14 环境执行以下命令。

```bash
export PT115_MOVIEPILOT_REFERENCE=/path/to/MoviePilot-v3.3.0
python -B -m unittest discover -s tests -v
python -B tests/check_host_contract.py
npm --prefix plugins.v3/pt115orchestrator ci
python -B tests/check_browser.py
```

为运行前端宿主联邦用例，另准备独立 npm 依赖目录，安装官方前端锁定的 `@module-federation/enhanced@2.9.3`，并准备匹配 Playwright 的 Chromium。以下命令可将官方联邦运行时接入测试。若 Chromium 或其系统库安装于非默认位置，按环境设置 `PLAYWRIGHT_BROWSERS_PATH` 或 `LD_LIBRARY_PATH`。

```bash
frontend=/path/to/MoviePilot-Frontend-v3.3.0
host_modules=/path/to/frontend-fixture/node_modules
NODE_PATH="$host_modules" plugins.v3/pt115orchestrator/node_modules/.bin/esbuild \
  tests/frontend_host.mjs --bundle --platform=browser --format=esm \
  "--alias:pt115-host-federation=$frontend/src/utils/federationRuntime.ts" \
  "--alias:@=$frontend/src" --outfile=/tmp/pt115-frontend-host.js
PT115_FRONTEND_HOST_BUNDLE=/tmp/pt115-frontend-host.js python -B tests/check_browser.py
```
