# Phase 01 源码接口与证据

以下引用均相对于 [参考版本](REFERENCE_VERSIONS.md) 中对应的仓库根。四个本地 HEAD 与记录一致，行号对应这些提交。表中「SDK」指宿主提供的 V3 扩展入口，「适配」指需要版本隔离和合同测试的接口或数据来源，「待验证」指源码证据不足或需要运行环境确认。REST 路径使用 `/api/v1` 默认前缀，见 MoviePilot `app/runtime/config.py:257`、`app/api/routers.py:82–103`。

## MoviePilot 插件与数据页面

| 能力 | 源码位置 | 结论 |
| --- | --- | --- |
| 插件基类 | MoviePilot `app/sdk/plugin/base.py:32–188`，`_PluginBase.init_plugin/get_state/get_render_mode/get_api/get_form/get_page/get_service/get_dashboard` | SDK。配置页返回组件树和默认模型，数据页返回组件树，默认渲染为 Vuetify，可选择 Vue。周期服务可由宿主收集，见 `app/runtime/extensions/plugin/projection.py:113–129` 的 `PluginProjection.services`。 |
| 数据目录、配置和停机 | MoviePilot `app/sdk/plugin/base.py:319–395,483`，`_PluginBase.get_database_models/get_database_migrations/stop_service/update_config/get_config/get_data_path/get_database/close`。 `app/runtime/extensions/plugin/lifecycle.py:137–199,274–321,347–527,574`，`PluginLifecycle.start/initialize/stop/_quiesce_hooks/finalize/reload` | SDK。宿主负责装载、DB 准备、停用处理器、调用停止钩子及重载。配置可以重新进入 `init_plugin`。自有资源需在钩子中关闭。 |
| 宿主插件 DB | MoviePilot `app/sdk/database.py:5–15`、`app/db/plugin/registry.py:73–123,183–230` 的 `_build_handle/ensure_database`、`app/db/plugin/locator.py:28–44` 的 `sqlite_database_path`、`app/db/plugin/migration.py:27–65` 的 `_reject_unknown_revisions/run_migrations` | SDK。SQLite 宿主使用独立文件，PostgreSQL 宿主使用独立 schema。PT115 需要固定 SQLite，因此采用 SDK 数据目录和插件自管 SQLite。 |
| V3 索引与加载 | MoviePilot-Plugins `docs/Repository_Guide.md:65–137`、`docs/V3_Plugin_Adaptation.md:20–46`、`package.v3.json:56–68`、`plugins.v3/torrentblacklist/__init__.py:13–51` 的 `TorrentBlacklist`。MoviePilot `app/runtime/extensions/plugin/paths.py:129` 的 `PluginPathResolver.local_candidate`、`app/runtime/extensions/plugin/loader.py:157–264` 的 `PluginLoader.load/_load_plugin_directory`、`app/adapters/system/plugin/manifest.py:46–87` | 使用 `plugins.v3/pt115orchestrator/` 和 `package.v3.json` 中的 `PT115Orchestrator` 类名键。索引元数据包括 `name/description/labels/version/icon/author/level/system_version/history`，版本与类属性同步。实际最低版本由 V0.1.0 SDK 合同测试确定。 |
| 权限及宿主路由 | MoviePilot `app/api/endpoints/plugin.py:667–724,730–735,1036–1046` 的 `plugin_form/plugin_page/plugin_dashboard_meta/plugin_config/set_plugin_config`，`app/adapters/web/plugin/routes.py:134–172` 的 `FastAPIDynamicRouteRegistry._update`，`app/api/dependencies/auth.py:209–220` 的 `get_current_active_superuser` | 宿主表单和数据页要求管理员。插件路由默认 API Key，`auth: bear` 走令牌验证。PT115 每个查询路由还显式要求当前活跃管理员，验证完整路径在目标宿主能正确注册。 |
| 静态页、表格、卡片和图表 | MoviePilot-Frontend `src/components/dialog/PluginDataDialog.vue:98–139,170` 的 `loadPluginUIData/handleAction`，`src/components/render/PageRender.vue:36–86` 的 `commonAction` 和组件递归，`src/components/render/FormRender.vue:5–118` 的表单模型绑定，`src/main.ts:129–165` 注册 `VApexChart`。MoviePilot-Plugins `plugins.v3/seedstats/__init__.py:283–425,430–474` 的 `SeedStats.get_page/get_dashboard`，`plugins.v3/specialepisodeorder/__init__.py:226–295` 的 `SpecialEpisodeOrder.get_page` | 原生配置、卡片、图表与显式 `VTable` 可复用。声明式数据页动作只发送已声明参数并通知外层刷新，默认插槽也会干扰 `VDataTable` 自动行。动态筛选、服务端分页选用宿主管理的 Vue 数据页。 |
| Vue 交互页 | MoviePilot-Plugins `plugins.v3/torrentblacklist/__init__.py:38–49` 的 `get_api/get_form/get_page/get_render_mode`，`plugins.v3/torrentblacklist/src/components/Page.vue:38–85,124–130,208–241` 的 `loadRules/loadHistory/doSearch/changeHistoryPage`。MoviePilot-Frontend `src/plugin-shell/scopedApi.ts:24,158` 的 `normalizeScopedApiPath/createBridgeScopedApi` | 可用宿主注入的 API 客户端加载分页表格和筛选结果。实际浏览器、移动端插件壳、实例作用域、图表注册和失败状态须联调。 |

## 订阅、搜索和下载

| 能力 | 源码位置 | 结论 |
| --- | --- | --- |
| 订阅读取 | MoviePilot `app/sdk/queries.py:262–364` 的 `list_subscriptions/get_subscription/list_subscription_history/get_subscription_history` 及异步版本，`app/schemas/query.py:96–115,152–260,343–376` | SDK。V3 使用 `media_source/media_id` 及类型，TMDB 只接受已确认的 TMDB 身份。 |
| 新建订阅 | MoviePilot `app/api/endpoints/subscribe.py:325–397` 的 `create_subscribe`，`app/chain/subscribe/facade.py:33` 的 `SubscribeChain`，`app/chain/subscribe/create.py:704,760,854` 的 `SubscribeCreateOwner.add/async_add/async_add_batch` | 公开 `POST /subscribe/` 以当前用户创建并使用媒体身份。内部批量方法存在。V0.4 先评估公开入口及其权限，批量导入大小、逐条回执和重试由 PT115 管理。 |
| 搜索 | MoviePilot `app/api/endpoints/search.py:442–477,521–567,574–644` 的 `search_by_id_stream/search_by_id/search_by_title_stream/search_by_title`，`app/chain/search/facade.py:391–489,505–565` 的 `SearchChain.async_search_by_id/async_search_by_title/process` 等 | 公开 `GET /search/media/{media_id}` 和 `/search/title` 支持站点范围，另有流式变体。V0.4 复用 MP 优先级、筛选规则和搜索流程。规则调用点见 MoviePilot `app/chain/base.py:874–893` 的 `ChainBase.filter_torrents` 和 `app/chain/subscribe/match.py:896–915`。 |
| 提交下载 | MoviePilot `app/api/endpoints/download.py:421–461,531–585` 的 `download/add`，`app/chain/download/submission.py:762,1071–1137` 的 `download_torrent/DownloadSubmissionOwner.download_single` | 公开 `POST /download/` 接收媒体和种子，`POST /download/add` 可由宿主识别。返回 `download_id`。V0.4 才接入提交。 |
| 下载与整理历史 | MoviePilot `app/sdk/queries.py:366–468` 的 `list/get_download_history`、`list/get_transfer_history` 和异步版本，`app/db/adapters/query.py:116–164` 的 `SqlAlchemyDataQueryAdapter`，`app/schemas/query.py:62–95,261–341,378–426` 的查询页、快照和过滤器 | SDK。按历史 ID 幂等补录，支持时间和 Hash 等过滤。REST `GET /history/download` 和 `/history/transfer` 见 `app/api/endpoints/history.py:305–400` 的 `download_history/transfer_history`，两者返回体合同各自独立。 |
| 正在下载与文件清单 | MoviePilot `app/api/endpoints/download.py:401–418` 的 `current`，`app/chain/download/tasks.py:68–120` 的 `DownloadTaskOwner.downloading/_download_task_service`；`app/sdk/chain.py:5–7` 提供 `ChainBase`，`app/chain/base.py:996–1018,1297–1305` 的 `list_torrents/torrent_files` | REST `GET /download/` 面向正在下载视图。SDK 链可指定下载器和 Hash 查询并读取文件项。抽象任务字段见 `app/schemas/transfer.py:18–80` 的 `DownloaderTorrent/DownloaderFile`。 |
| 下载添加、开始及完成 | MoviePilot `app/schemas/types.py:280–295,400`，`app/schemas/event.py:1187–1205` 的 `DownloadAddedEventData`，`app/chain/download/history.py:60,190–239` 的 `DownloadHistoryOwner._settle_download_success`，`app/application/chain/events.py:250–279,364–384` 的快照和恢复 | SDK `EventType.DownloadAdded` 在受理后携带 `hash/context/username/downloader/episodes/source/task_action` 及可选幂等键。动作可能为新建、追加、恢复或复用。固定版本的公开事件枚举及下载链中未找到实际传输开始或种子完成广播。由 qB 轮询和首次观察记录补足。 |
| 下载前钩子 | MoviePilot `app/schemas/event.py:467–511,872` 的 `ResourceDownload*ContractData/ResourceDownloadEventData`、`app/chain/download/submission.py:974–989,1303–1315` 的派发路径 | 链事件可拦截和修改下载上下文，属于提交前证据。V0.1.0 监听受理后的广播。 |
| 整理完成或失败 | MoviePilot `app/schemas/types.py:280–290`、`app/schemas/event.py:1208–1220` 的 `TransferResultEventData`，`app/chain/transfer/settlement.py:226–272,387–406` 的 `TransferSettlementOwner._transfer_result_payload/_durable_transfer_event/_publish_transfer_result` | SDK `TransferComplete/TransferFailed` 携带源 `fileitem`、`meta/mediainfo/transferinfo`、可选 `downloader/download_hash/transfer_history_id/idempotency_key`。媒体、音频、字幕事件有各自类型。处理范围为对应整理记录。 |

### PT 字段与跨表关联

| 字段或关系 | 源码证据和采集策略 |
| --- | --- |
| 站点和优惠 | MoviePilot `app/domain/context.py:1639–1694,1796–1810,2443–2449` 的 `TorrentInfo/Context.to_dict`，`app/schemas/context.py:383–412` 的 REST `TorrentInfo`，`app/modules/indexer/__init__.py:503–534` 的 `IndexerModule.__parse_result`。采集 `site`、`site_name`、`title`、`size`（字节）、`downloadvolumefactor`、`freedate`。通用解析 `app/modules/indexer/spider/__init__.py:813–837` 的 `SiteSpider.__get_downloadvolumefactor` 会先赋 1，原始来源可能缺失。对目标站点确认优惠解析和降级口径，无法区分默认值时记 UNKNOWN。 |
| 提交后保留 | `DownloadAdded.context.torrent_info` 在即时事件和所查 outbox 快照保留这些字段。MP 下载历史持久化 `torrent_name/torrent_site`、`downloader/download_hash`、媒体身份和 `date`，历史没有结构化站点 ID、总大小或优惠倍率。依据 MoviePilot `app/chain/download/history.py:117–153,190–239`、`app/db/models/downloadhistory.py:26–89` 和 `app/schemas/query.py:261–293`。历史补录缺项允许为空。 |
| Hash → 文件 → 整理 | MoviePilot `app/chain/download/history.py:156–190` 的 `DownloadHistoryOwner._settle_download_success` 填写 `fullpath/savepath/filepath/downloader/download_hash`，只纳入选中媒体候选。 `app/db/models/downloadhistory.py:385–434` 的 `DownloadFiles` 和 `app/db/oper/downloadhistory.py:250–299` 提供内部查询。 `app/db/models/transferhistory.py:45–139,521–528` 的 `TransferHistory` 及 SDK 快照提供 `src/dest`、存储和文件项、成功状态及可选 `download_hash/downloader`。 `app/chain/transfer/records.py:131–210` 展示内部按源路径找历史的兼容流程。PT115 首选 SDK 整理历史和 qB 文件清单，历史无 Hash 时以完整路径和文件证据唯一关联。 |
| 选中文件与已整理 | MoviePilot `app/chain/transfer/settlement.py:818–912` 的 `_TransferChain__mark_torrent_completed_if_done/_TransferChain__is_torrent_download_completed` 会重查任务、核对选择并设置已整理标签。该标签是 MP 整理信号，整种上传/云端验证另行判定。 |

### qBittorrent

| 能力 | 源码位置 | 结论 |
| --- | --- | --- |
| 实例与任务 | MoviePilot `app/sdk/services.py:5–19` 导出 `DownloaderHelper`，`app/application/downloader.py:12`、`app/application/service.py:167–196` 的 `ServiceBaseHelper.get_services/get_service`。 `app/modules/qbittorrent/qbittorrent.py:289–323` 的 `Qbittorrent.get_torrents` 调用 `torrents_info` | 优先使用宿主实例与任务投影。需要原始数据时独立适配，明确传入下载器和 Hash，并保留查询失败与查询为空的区别。 |
| 容量与完成 | MoviePilot `app/modules/qbittorrent/__init__.py:622–729` 的 `QbittorrentModule.list_torrents`，`app/modules/qbittorrent/qbittorrent.py:324–364` 的 `get_completed_torrents` | `total_size` 是全种，`size` 是选中容量，`completed` 被宿主用作已完成字节计算剩余时间，未透传。检查进度、剩余量、异常状态及文件清单，按选择集修订识别完成。原始 `added_on/completion_on/downloaded/ratio/seeding_time` 是适配候选，参考实现未读取这些 qB 字段，字段可用性、哨兵值、单位和部署版本待确认。 |
| 文件清单 | MoviePilot `app/modules/qbittorrent/__init__.py:435–457,927–945` 的 `_existing_task_files/torrent_files` 和 `app/modules/qbittorrent/qbittorrent.py:673–698` 的 `get_files` → `torrents_files` | 可取文件相对路径、ID、大小、优先级、进度。结合映射后的保存路径和单/多文件实际布局，处理未选中与未完成文件。 |
| 标签与删除 | MoviePilot `app/modules/qbittorrent/qbittorrent.py:382–470,654–671` 的 `remove_torrents_tag/set_torrents_tag/delete_torrents`，底层 `torrents_add_tags/torrents_remove_tags/torrents_delete`。 `app/modules/qbittorrent/__init__.py:768–813` 的 `transfer_completed/remove_torrents`，`app/chain/base.py:1154–1178` 的 `remove_torrents`。REST `DELETE /download/{hashString}` 见 `app/api/endpoints/download.py:784–794` 的 `delete` | 标签可查询和修改，V0.1.0 只读。删除接口存在，MP 链默认 `delete_file=True`，REST 路由会请求删除文件。仅记录源码位置，禁止调用。 |

## P115StrmHelper 目录上传与远端证据

以下引用来自 DDSRem-Plugins，路径以 `plugins.v3/p115strmhelper/` 为基准，除非另有标注。仓库 `package.v3.json:20–29` 声明助手 3.1.0、MP >=3.2.12。助手的部署版本及所选存储模式需实测核对。

| 能力 | 源码位置及结论 |
| --- | --- |
| 目录处理 | `service/__init__.py:672–779` 的 `ServiceHelper.start_directory_upload` 注册监控、稳定检测和巡检，`helper/monitor/directory_upload_queue.py:12–88` 的 `DirectoryUploadTask/DirectoryUploadQueue._worker/enqueue` 在进程内消费。 `helper/monitor/__init__.py:78–110,200–230,292–778,781–1125,1129–1160,1224–1457` 的 `DirectoryStabilityTracker/DirectoryUploadRescan/process_file_change/handle_file` 按监控根和路径去重、按扩展名选择上传或复制。重启后借巡检找本地仍在且缺 STRM 的文件，进程内队列和去重记忆不可作为持久账本。 |
| 上传与后处理 | `handle_file` 根据配置用 `dest_remote / relative_path` 或 CloudDrive2 挂载前缀，经 `StorageChain.upload_file` 后反复按目标查询。目录成功行的条件是查到目标文件对象，未用作本次上传回执或内容校验。随后可生成 STRM，非上传扩展可复制到 `dest_local`，启用组内 `delete` 才尝试删源。见 `helper/monitor/__init__.py:1283–1457`。 |
| 底层上传 | `core/p115disk.py:27,57–104,219–321,454–637` 的 `P115DiskCore.upload/_recheck_secupload` 与 `core/u115_open.py:58,279–492,689–925` 的 `U115OpenHelper.upload` 提供秒传、普通上传、分片中定时复判秒传和最终结果。`patch/p115disk_upload.py:20–61` 的 `P115DiskPatcher._patch_upload/enable` 与 `patch/u115_open.py:14,43–57,103–114` 的 `U115Patcher._patch_upload/enable` 将相应上传实现接入存储调用。目标名可能同时出现在其他入口。CloudDrive2 走另一存储后端，只有目录层结果时上传方式为 UNKNOWN。 |
| 状态 API | `P115StrmHelper.get_api`（`__init__.py:322–346,459–464,627–631`）注册 `GET /get_status`、`GET /transfer_postprocess_list`、`GET /transfer_postprocess_status?key=…` 与离线任务接口。 `Api.get_status_api/offline_tasks_api/transfer_postprocess_list_api/transfer_postprocess_status_api`（`api.py:1385–1395,1434,1720–1759`）分别提供插件健康、离线任务及**整理后处理**状态。未发现目录上传按文件查询终态或稳定任务 ID 的公开 API，禁止将整理后处理或离线任务当目录上传回执。 |
| 云端大小、SHA1 和 ID | `handle_file` 按完整路径用 `get_id_to_path/get_attr`，读取 `id/pickcode/size`（`helper/monitor/__init__.py:1351–1384`）。 `TransferStrmHelper._effect` 用 `get_attr(id=pickcode, skim=True)` 读取 `sha1/size`（`helper/strm/transfer/__init__.py:327,366–375`）。 `DurableBatchTransfer._digests` 用 `client.fs_file_skim` 返回按 `file_id` 索引的 `sha1`（`helper/transfer/durable.py:25,325–332`）。源码确认助手内部有此能力。跨插件可配置的只读访问、帐号/存储实例隔离、真实响应和 SHA1 一致性待 V0.2.0 联调。 |
| STRM 定位及读取 | `MonitorStrmHelper.generate_strm_after_upload`（`helper/strm/monitor.py:17–74`）按监控根相对路径生成本地文件，使用远端文件对象和 pickcode。 `StrmUrlGetter.get_strm_url/get_share_strm_url`（`utils/strm.py:386–501`）默认 URL 为 `/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=…`，可带 `file_name`，也支持模板、FUSE、分享。 `P115StrmHelper.get_api` 注册 GET/POST/HEAD 与路径变体（`__init__.py:348–394`），`Api._redirect_url_impl/redirect_url_get_path` 使用文件标识和用户代理取得直链、返回 302（`api.py:778–873,983–1005`）。验证时先解析身份，再跟随授权跳转验证正确文件的 Range/长度与可读取性，另做媒体探测。 |

### 实际日志模板

模板取自固定源码，花括号代表字段。路径、文件名、异常内容均使用模拟数据构造测试样本。

| 事件 | 消息模板 | 位置与含义 |
| --- | --- | --- |
| 开始 | `【P115Disk】开始上传: {local_path} -> {target_path}`；`【P115Disk】开始分片上传，分片大小: {part_size // 1024 // 1024}MB`；`【P115Open】开始上传: {local_path} -> {target_path}，分片大小：{formatted_part_size}` | `P115DiskCore.upload` `core/p115disk.py:233,454` 的第一条覆盖初始化，分片行缺文件身份。 `U115OpenHelper.upload` `core/u115_open.py:689` 在分片分支，直接秒传可无此前导行。 |
| 直接秒传 | `【P115Disk】{target_name} 秒传成功`；`【P115Open】{target_name} 秒传成功` | `P115DiskCore.upload` `core/p115disk.py:319–324`、`U115OpenHelper.upload` `core/u115_open.py:484–492`。同名时可能无法关联。 |
| 普通上传 | `【P115Disk】{target_name} 上传成功`；`【P115Open】{target_name} 上传成功` | 两个 `upload`，`core/p115disk.py:602–623`、`core/u115_open.py:854–875`。目录关联与远端校验须另取证。 |
| 普通转秒传 | `【P115Disk】{target_name} 分片上传期间命中秒传，中止剩余分片`；`【P115Open】{target_name} 分片上传期间命中秒传，中止剩余分片` | 两个 `upload`，`core/p115disk.py:570–586`、`core/u115_open.py:814–829`。后续中止分片告警属于分片清理，随后仍可按秒传收尾。用目录/远端证据确认可归属的最终结果。 |
| 上传失败 | `【P115Disk】{target_name} 上传失败，状态码: {status}`；`【P115Disk】上传失败: {local_path} - {error}`；`【P115Open】{target_name} 上传失败`；`【P115Open】{target_name} 上传失败，错误码: {status}`；`【P115Open】{target_name} 上传失败: {status}, 错误码: {code}, 详情: {message}` | 两个 `upload`，`core/p115disk.py:624–637`、`core/u115_open.py:854–898`。初始化重试、单分片失败和清理告警单独处理。 |
| 目录上传结果 | `【目录上传】{file_path} 上传到网盘 {target_file_path} 成功 `；`【目录上传】{file_path} 上传网盘失败` | `handle_file` `helper/monitor/__init__.py:1387–1419`，有源路径，成功行附目标。模式不确定时保留「上传已观察成功」和独立方式 UNKNOWN。 |
| STRM 成功 | `【目录上传】生成 STRM 成功: {strm_path}` | `MonitorStrmHelper.generate_strm_after_upload` `helper/strm/monitor.py:67`。属于本地写入证据。 |
| 元数据等文件复制 | `【目录上传】{file_path} 复制到 {target_file_path} 成功 `；`【目录上传】{file_path} 复制失败: {msg}` | `handle_file` `helper/monitor/__init__.py:1422–1438`。后缀按配置匹配，成功不等于逐字节校验。 |
| 源文件删除 | `【目录上传】删除源文件：{file_path}` | `handle_file` `helper/monitor/__init__.py:1443–1446`。日志在 `unlink(missing_ok=True)` 之前，语义是准备删除。 |

### 日志存储与查询

- MoviePilot `app/runtime/config.py:1441–1445` 的 `Settings.LOG_PATH` 为 `CONFIG_PATH/logs`。助手的 `helper/monitor/__init__.py:17`、`core/p115disk.py:18`、`core/u115_open.py:37` 导入宿主 logger。MoviePilot `app/runtime/log.py:957–1004,1134–1165` 的 `LoggerManager._get_caller/logger` 按实例模块名写 `logs/plugins/<运行时模块名>.log`，目录名回退，未识别来源时进 `moviepilot.log`。实际文件名、容器可见性和关联号传播待确认。关联号只作补强证据。
- MoviePilot `app/runtime/log.py:32–56,554–626` 的 `LogConfigModel/NonBlockingFileHandler._get_rotating_handler` 使用后台队列、UTF-8 和按大小滚动，常规默认 5 MiB、10 份，日志级别可配置。可能出现队列、保留或级别限制带来的证据缺口。行包含时间、日志级别、关联号、调用文件和消息。
- MoviePilot `app/api/endpoints/system.py:833–922` 的 `get_logging/download_logging` 提供管理员 `GET /system/logging?logfile=plugins/…&length=…`（SSE，`length=-1` 是完整文本）和 ZIP 下载。 `app/startup/composition/system.py:76–176` 的 `_FileLogAdapter.read/follow/_resolve_logfile/_follow_path/_log_chunk` 校验日志路径并用连接内游标。V0.1.0 将其作为人工排查接口，自动采集用同宿主只读文件和持久化游标。
