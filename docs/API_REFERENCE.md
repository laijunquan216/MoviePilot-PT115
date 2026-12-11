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
| 新建订阅 | MoviePilot `app/api/endpoints/subscribe.py:325–397` 的 `create_subscribe`，`app/chain/subscribe/facade.py:33` 的 `SubscribeChain`，`app/chain/subscribe/create.py:704,760,854` 的 `SubscribeCreateOwner.add/async_add/async_add_batch` | 公开 `POST /subscribe/` 以当前用户创建并使用媒体身份。内部批量方法存在。V0.6 先评估公开入口及其权限，批量导入大小、逐条回执和重试由 PT115 管理。 |
| 搜索 | MoviePilot `app/api/endpoints/search.py:442–477,521–567,574–644` 的 `search_by_id_stream/search_by_id/search_by_title_stream/search_by_title`，`app/chain/search/facade.py:391–489,505–565` 的 `SearchChain.async_search_by_id/async_search_by_title/process` 等 | 公开 `GET /search/media/{media_id}` 和 `/search/title` 支持站点范围，另有流式变体。V0.6 复用 MP 优先级、筛选规则和搜索流程。规则调用点见 MoviePilot `app/chain/base.py:874–893` 的 `ChainBase.filter_torrents` 和 `app/chain/subscribe/match.py:896–915`。 |
| 提交下载 | MoviePilot `app/api/endpoints/download.py:421–461,531–585` 的 `download/add`，`app/chain/download/submission.py:762,1071–1137` 的 `download_torrent/DownloadSubmissionOwner.download_single` | 公开 `POST /download/` 接收媒体和种子，`POST /download/add` 可由宿主识别。返回 `download_id`。V0.6 才接入提交。 |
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

## 115 资源包与统一索引的接口核对

下表针对 [固定参考版本](REFERENCE_VERSIONS.md) 的实际源码。「源码已验证」指入口和所列代码分支存在。「可复用」表示候选合同。新增业务的离线测试和 NAS 实测尚未执行。MP REST 路径省略默认 /api/v1。

| 能力与级别 | 已核实的行为与约束 | 参考位置 |
| --- | --- | --- |
| 存储身份与目录遍历（SDK 配置及宿主链） | `StorageHelper` 能将配置名称解析为稳定存储实例。该映射不能证明多个实例属于同一账号。宿主 `StorageChain.list_files` 与 `POST /storage/list` 适合目录级遍历。内置 115 `list` 从 `/open/ufile/files` 按目录读取 1000 项页，汇集成整目录列表。链/REST 不提供上游页游标，且个别缺失目录标识分支可返回空列表。须先核验根及目录 ID，区分空、查询失败和覆盖不完整。 | [SDK 服务](../../references/MoviePilot/app/sdk/services.py)、[StorageChain](../../references/MoviePilot/app/chain/storage.py#L39)、[存储 API](../../references/MoviePilot/app/api/endpoints/storage.py#L222)、[115 provider](../../references/MoviePilot/app/modules/filemanager/storages/u115.py#L999) |
| 文件 ID、父目录、精确大小、名称和 PickCode（宿主链） | 列表 `fid`、父 `cid`、`fs`、`fn`、`pc`、`upt` 映射到 `FileItem`，详情使用 `size_byte`。详情投影并非每次都带父目录字段。`get_file_item_strict` 能表达已查证的不存在，与不支持或失败分开。路径和账号范围仍须单独验证。 | [FileItem](../../references/MoviePilot/app/schemas/file.py#L67)、[严格查询](../../references/MoviePilot/app/chain/storage.py#L162)、[115 详情投影](../../references/MoviePilot/app/modules/filemanager/storages/u115.py#L2057) |
| SHA1 与原生分页（需版本适配） | 通用 `FileItem` 无 SHA1。内置 115 在部分上传核验读取原始 `sha1`；助手内部有 `fs_file_skim` 批量 ID 摘要、`get_attr(..., skim=True)` 和原生 `fs_files_iter`。当前未核实跨插件摘要或带页游标的通用合同。按账号、Open/Cookie 模式验证字段语义与异常，缺失记 UNKNOWN。 | [115 原始摘要读取](../../references/MoviePilot/app/modules/filemanager/storages/u115.py#L1669)、[助手 skim](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/helper/transfer/durable.py#L325)、[助手属性查询](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/helper/strm/transfer/__init__.py#L366)、[助手内部分页](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/helper/strm/increment.py#L347) |
| 手动转存完成（未找到通用合同） | 分享转存、离线任务、生活事件和整理后处理各有自己的来源。`/transfer_postprocess_status` 查询整理后处理。没有检出能为用户任意手动转存给出完整包终态的公开接口。包稳定扫描与明确确认是后续自己的业务信号。 | [助手路由](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/__init__.py#L322)、[手动整理启动](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/api.py#L1829) |
| MP 识别、TMDB、分类与命名（SDK 和宿主公开入口） | `app.sdk.media` 提供 MetaInfo、MetaInfoPath、NfoReader 和媒体身份规则。候选为 MediaChain 识别及 TMDB 查询和 `GET /media/recognize_file`；传云路径不代表能够读取远端 NFO。分类可用 `app.sdk.classification.classify_media`。`GET /transfer/name/preview` 可预览配置中的名称和目录；`ChainBase.plan_transfer` 为冻结规划，目录预览不冻结叶子。命名会发 `TransferRenameBuild/TransferRename`，须验证已启用第三方钩子的行为。 | [媒体 SDK](../../references/MoviePilot/app/sdk/media.py)、[媒体识别 REST](../../references/MoviePilot/app/api/endpoints/media.py#L522)、[分类 SDK](../../references/MoviePilot/app/sdk/classification.py#L28)、[名称预览](../../references/MoviePilot/app/api/endpoints/transfer.py#L759)、[冻结计划](../../references/MoviePilot/app/chain/base.py#L1075)、[命名事件](../../references/MoviePilot/app/modules/filemanager/transhandler.py#L3524) |
| 质量、字幕和原盘（部分可复用） | 名称解析提供标签线索。DDSRem 的 `ffprobenamingsupplement` 有超时的 ffprobe 及 STRM 输入，命名监听跳过非本地源和原盘。MP 有原盘目录识别及字幕重命名。助手的媒体信息批量下载给出小型附属文件传输候选，自动下载受全局扩展名策略影响。尚未核实覆盖 ISO、BDMV、多碟及所有音轨的单一公开合同。 | [ffprobe 示例](../../references/DDSRem-Plugins/plugins.v3/ffprobenamingsupplement/__init__.py#L995)、[MP 原盘识别](../../references/MoviePilot/app/chain/storage.py#L211)、[字幕重命名](../../references/MoviePilot/app/modules/filemanager/transhandler.py#L2995)、[助手媒体信息下载](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/helper/mediainfo_download/__init__.py#L474) |
| 同存储移动及改名（底层可行，执行路径待证） | 内置 `u115.move_item` 按文件 ID 调 `/open/ufile/move`，再通过 `rename` 调 `/open/ufile/update`，核对最终 ID、类型、大小。移动与改名不是原子操作；也须对账目标目录中移动后仍保留原名的位置。MP 通用 `execute_transfer_plan` 支持清理、覆盖及结算。资源包不能套用未经检查的写计划。助手内部持久批转有移动和改名步骤可作恢复参考，未证明为公开通用无删除的移动服务。 | [115 移动](../../references/MoviePilot/app/modules/filemanager/storages/u115.py#L2261)、[执行和清理路径](../../references/MoviePilot/app/modules/filemanager/module.py#L909)、[助手持久整理](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/helper/transfer/durable.py#L169) |
| 逐文件 STRM 与跳转（公开助手路由，条件复用） | `POST /api_strm_sync_creata` 为源码拼写，接收逐项 ID、PickCode、路径与大小，可显式关闭刮削、刷新及自动媒体信息下载。它以写模式打开目标，会覆盖已有文件，仅用于独占暂存，另行核验后发布。`POST /api_strm_sync_create_by_path` 是文件夹组任务，不能用于只选部分文件的包。`GET/HEAD /redirect_url` 提供跳转；文件身份、授权 Range、真实长度、媒体探测和 Emby 解码分别校验。 | [助手路由](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/__init__.py#L348)、[逐项模型](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/schemas/strm_api.py#L15)、[实际 STRM 写入](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/helper/strm/api.py#L263)、[URL 生成](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/utils/strm.py#L386) |
| 对已选 STRM 刮削（宿主可复用，发布约束由 PT115 管理） | 默认 `RMT_MEDIAEXT` 含 `.strm`，`ScrapingChain.scrape_metadata` 接受支持的单项 FileItem 和已核验的媒体身份。`POST /media/scrape/{storage}` 进入 `overwrite=True` 分支，宿主仍读取刮削选项，存在同目录图和别名。须隔离暂存并按三类产物白名单发布。MoviePilot-Plugins 的 `LibraryScraper` 可作按路径刮削示例，`get_api` 无可直接复用的单项接口。助手内部刮削发送宿主事件，缺少独立刮削回执。 | [扩展名配置](../../references/MoviePilot/app/runtime/config.py#L506)、[刮削 REST](../../references/MoviePilot/app/api/endpoints/media.py#L751)、[单项刮削](../../references/MoviePilot/app/chain/scraping.py#L1421)、[媒体元数据渲染](../../references/MoviePilot/app/domain/scraper.py#L154)、[LibraryScraper](../../references/MoviePilot-Plugins/plugins.v3/libraryscraper/__init__.py#L119)、[助手刮削事件](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/core/scrape.py#L36) |
| Emby 定向刷新与验收（候选适配） | SDK `MediaServerHelper` 用于选择已配置实例。MP 的 `refresh_library_by_items` 可能退回根库，对已存在同名电影可能跳过。助手 `notify_media_updated` 用文件变更提交，部分响应同样回退根库；`get_item_id_by_path` 可用于按 Path 复核。PT115 必须避开根库兜底，使用受控目标接口再验路径、媒体项身份和真实播放。Emby 锁字段、PlaybackInfo 与真实播放关系待实测。 | [MP Emby 刷新](../../references/MoviePilot/app/modules/emby/emby.py#L1210)、[助手 Emby 适配](../../references/DDSRem-Plugins/plugins.v3/p115strmhelper/helper/mediaserver/emby.py#L92) |
| 管理页（V0.1.0 已有承载） | MP V3 有 Vue 插件侧栏 `get_sidebar_nav`，按启用状态及管理权限投影。前端已有按实例作用域注入的 API 及原生 Bridge GET/POST，独立页可用侧栏 nav key 和 AppPage/AppPage{Pascal} 联邦入口，回退同联邦包数据弹窗内的独立视图。服务端命令继续使用管理员 Bearer 与当前活跃权限。 | [宿主侧栏投影](../../references/MoviePilot/app/runtime/extensions/plugin/projection.py#L327)、[全页宿主](../../references/MoviePilot-Frontend/src/pages/plugin/app.vue#L28)、[插件数据弹窗](../../references/MoviePilot-Frontend/src/components/dialog/PluginDataDialog.vue#L31)、[作用域 API](../../references/MoviePilot-Frontend/src/plugin-shell/scopedApi.ts#L158) |

生产连接前验证安装的具体助手版本、绑定账号和认证模式。Cookie、FUSE、CloudDrive2、其他存储实例及 Emby 版本的字段与副作用分别验证。

### 管理员数据源诊断

| HTTP | 路径 | 行为 |
| --- | --- | --- |
| GET | `/settings/discovery` | 返回启用的 qB 实例名、候选路径映射、日志路径、助手安装状态以及插件数据库状态。 |
| POST | `/settings/validate` | 接收插件配置对象，校验只读观察与云端索引配置。有效返回 `valid: true`，格式错误返回 422。 |
| POST | `/settings/test-log?path=...` | 验证日志是否为当前宿主用户可读的普通文件。路径须为绝对路径，整个路径拒绝符号链接。返回 `readable`。 |
| POST | `/settings/test-downloader?name=...` | 复用已启用的宿主 qB 实例配置，读取 Web API 版本。返回 `connected`。 |

以上路由要求当前有效管理员的 Bearer 会话。数据源发现不返回下载器连接配置或凭据。配置验证只检查格式与必填项，可读性和连接测试独立执行。

### 管理员助手日志诊断

| HTTP | 路径 | 行为 |
| --- | --- | --- |
| GET | `/sources` | 返回已配置日志的可读性、实时偏移、回补进度、最近入库和异常。 |
| GET | `/upload-events` | 按业务日期和是否归属筛选日志证据，支持分页。默认仅列出未归属证据。 |
| POST | `/sources/replay` | 给已启用的日志提交本地历史重扫。使用 `source`、可选 `from_day` 和 `to_day`。正在回补时返回 409。 |

沿用 V0.2.1 的 `/settings/discovery`、`/settings/validate`、`/settings/test-log` 和 `/settings/test-downloader`。配置新增 `log_timezone`，兼容 V0.1.2 的 `mp_history` 及 `logs_enabled`。

## V0.2.3 管理员云端接口

- `GET /cloud/storages` 返回已配置的 u115 实例、展示名称及账号验证状态。配置页面显式请求。
- `GET /cloud/browse?storage=...&path=...&offset=0` 读取一个目录的直接子目录，分页为插件本地切片。索引根仍需记录目录 ID 与路径，扫描时复验身份。
- `GET /cloud/items/{object_id}` 查询路径和版本历史、摘要证据以及逐项校验记录。仅返回是否存在 PickCode。
- `POST /cloud/items/{object_id}/verify?remote=false` 执行本地校验；远程需要管理员预先启用。批量入口 `POST /cloud/verify` 接收 `ids` 和 `remote`，上限三项。
- `POST /sources/replay/cancel?source=...` 请求停止已持久化的重扫，当前批次提交后生效。`GET /upload-events` 的 `search` 参数可筛选文件名及路径。

## V0.2.4 增强索引

- `GET /cloud/scans` 增加增强适配、覆盖等级、已提交 SHA1 覆盖、请求预算和暂停标记。
- `POST /cloud/scans/{scan_id}/control?paused=true|false` 保留提交断点的暂停与恢复。
- `GET /cloud/native/diagnostics?reason=&page=1` 查询脱敏诊断和当前兼容条件。
- `GET /cloud/native/duplicates?page=1` 返回账号空间内精确候选及部分成员，可按对象详情继续核对。
- `POST /cloud/native/items/{object_id}/detail` 受预算和同一账号校验约束，返回匹配、仅详情可用、未知或冲突。所有路由沿用管理员 Bearer 鉴权。
