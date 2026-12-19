# MoviePilot-PT115 PT 自动化全链路代码审计与分阶段开发路线图

> **审计日期**：2026-12-19  
> **审计基线**：`main` 分支 `v0.8.10`（`ff30d56`）  
> **审计边界**：纯只读调研与架构规划；**严禁触碰**已稳定跑通的 115 网盘资源整理 `core_*` 模块（`core_config.py` / `core_mp_adapter.py` / `core_ledger.py` / `core_executor.py` / `core_jobs.py` / `core_probe.py`）与前端 4 个核心页签（资源库清单 / 大包扫描与筛选 / 执行记录与回滚 / 通用配置）。

---

## 1. 审计总览：7 大核心链路完成度矩阵

| # | 目标链路 | 完成度评级 | 估算进度 | 现有核心模块 | 核心缺口摘要 |
| :-: | :--- | :---: | :-: | :--- | :--- |
| **1** | 分批持续自动订阅与下载队列控制（豆瓣 Top / 高分影视分批下） | **缺失** | 0% | 无（可复用 `core_library_ledger` 查重） | 缺少批量片单池、豆瓣/TMDB 榜单导入、并发/磁盘/队列容量/PT 预算调度器 |
| **2** | MP 事件与整理历史采集 | **部分完成** | ~80% | `moviepilot.py`、`__init__.py`、`collector.py` | 缺少整理模式（`hardlink`/`move`/`copy`）字段、与统一配置及状态机未打通、`factor=1` 普通种默认记未知 |
| **3** | qBittorrent 采集（种子、站点、下载/上传、保种时长、分享率） | **部分完成** | ~60% | `qb.py`、`store.py` | **未采集** `uploaded`、`ratio`、`seeding_time`、`time_active`、`tracker`、`tags`、`category`；仅轮询 MP 已知 hash；无站点保种规则配置 |
| **4** | 115 上传完成校验与本地/115 文件一一对应（结合 P115StrmHelper） | **部分完成** | ~65% | `upload.py`、`cloud_verify.py`、`cloud_scan.py` | 缺少本地 SHA1 计算（`expected_sha1` 恒为 `None`）、上传成功后未自动触发云端+STRM+ffprobe 校验；需关闭助手自动删源 |
| **5** | 打通 MP + qB + 115 助手统一任务 ID 状态机 | **部分完成** | ~50% | `store.py`、`statistics.py`、`Page.vue` | 无显式 `pt_pipeline_tasks`/`pt_pipeline_files` 状态机表；刮削/入库阶段硬编码未采集；未联动 `core_library_ledger` |
| **6** | 上传确认后安全删本地临时文件 & 保种达标安全删种门禁 | **缺失** | 5% | `cloud_verify.py`（仅 `cleanup_eligible=False` 占位） | 缺少 13 项安全门禁评估器、硬链引用计数校验、Dry-Run 清理演练、两阶段受控清理执行器 |
| **7** | PT 站点贡献、流量消耗、释放本地空间及失败重试统计面板 | **部分完成** | ~45% | `statistics.py`、`Dashboard.vue`、`LogEvidence.vue` | 缺少按 PT 站点聚合排行、上传流量/分享率/贡献指标、实际释放 vs 逻辑删除空间统计、失败任务聚合与一键重试 |

---

## 2. 现有代码与参考源码深度盘点

### 2.1 本仓库 V0.1–V0.3 遗留资产盘点

1. **SQLite 持久化层（`plugins.v3/pt115orchestrator/store.py`）**
   - 已具备单写入器文件锁（`fcntl.flock`）、WAL 模式、自动迁移前完整备份与外键完整性校验（当前已演进至 `SCHEMA_V30`）。
   - **已有 PT 观察相关表**：
     - `source_streams` / `source_gaps` / `evidence`（游标、覆盖缺口、原始白名单证据）
     - `mp_observations`（`kind IN ('download', 'transfer')`，含 `downloader`、`info_hash`、`media_source`/`media_id`、`site_id`/`site_name`、`multiplier_ppm`、`promotion_expires`、`src`、`dest`、`success`）
     - `torrent_tasks`（支持多代 `generation` 防 hash 复用、`status`、`added_at`、`completed_at`、`first_active`、`first_complete`）
     - `task_files`（文件级 `file_key`、`revision`、`full_path`、`size`、`selected`、`complete`）
     - `download_samples` & `pt_usage`（按区间增量计算 `estimated_bytes`、`free_bytes`、`discounted_bytes`、`attribution`）
     - `upload_events` & `upload_attempts`（文件级上传起止事件、模式、失败/超时与 `task_id/file_key/revision` 绑定）
     - `cloud_revisions` / `cloud_links` / `cloud_verifications`（云端文件与 STRM/PT 上传候选的校验记录）

2. **MP 事件与历史回补（`moviepilot.py`、`__init__.py`、`collector.py`）**
   - 已在 `__init__.py` 注册 `EventType.DownloadAdded`、`EventType.TransferComplete`、`EventType.TransferFailed`，经 `Collector` 有界队列（maxsize=256）异步单线程落盘，不阻塞 MP 主线程。
   - 已调用官方 `app.sdk.queries.list_download_history` 与 `list_transfer_history` 做有界分页回补（最多 10 页 × 100 条）。
   - **缺口**：
     - `mp_observations` 未记录整理方式 `mode`（`hardlink` / `move` / `copy` / `softlink`），无法区分本地整理目标是否为硬链副本。
     - `DownloadAdded` 对普通种 `downloadvolumefactor == 1` 未计入 `1_000_000` ppm，导致非 Free/50% 种子在统计中归为 `unknown`。
     - 旧观察配置仍隐藏在旧 `Config.vue` 中，未与 V0.6–V0.8 新的 `CoreConfigTab.vue` 统一展示和引导。

3. **qBittorrent 只读采集（`qb.py`）**
   - `QbReader` 通过官方 `app.sdk.services.DownloaderHelper().get_config(downloader)` 获取实例配置，带短超时（2s/4s）与防环境变量凭据泄漏校验，安全规范程度高。
   - 已按文件级映射 `file_projection()` 处理选择性下载（`priority > 0`）与 `COMPLETE` / `SELECTION_COMPLETE` 区分。
   - **关键缺口**：
     - 未采集上传与保种核心字段：`uploaded`（总上传字节）、`ratio`（分享率）、`seeding_time`（累计保种秒数）、`time_active`、`tracker`、`tags`、`category`、`save_path`。
     - `poll()` 仅查询 `mp_observations` 中出现过的 `info_hash`，未覆盖 qB 内其他来源（如手动加种、RSS）的保种状态，也无法发现与其他种子共享同一路径/硬链的冲突风险。
     - 尚无受控删种/暂停/打标签操作接口（`torrents_delete` 等）。

4. **115 上传监控与校验（`upload.py`、`cloud_verify.py`）**
   - `upload.py` 工程质量扎实：已处理日志轮转（最多 20 代）、截断检测、字节锚点指纹（SHA256）、断电/重启续扫、手工区间回补（`offer_replay`）与 6 小时超时判定，且严格按 `task_files` + `mp_observations(transfer)` 唯一路径归属（绝不凭文件名猜高风险关联）。
   - `cloud_verify.py` 已实现云端大小/SHA1 对比（`compare_upload`）与 STRM 302 `pickcode` 定位校验（`verify_locator`），并显式将 `cleanup_eligible` 硬编码为 `False`。
   - **关键缺口**：
     - `link_upload()` 中 `compare_upload(item.size, item.sha1, attempt["size"], None)` 未传入本地计算出的 SHA1，导致云端 SHA1 一致性始终为 `unknown`。
     - 上传成功日志出现后，不会自动触发「115 云端存在性 + 大小 + SHA1 + STRM 可读 + ffprobe 抽检」的闭环验证，无法流转到 `VERIFIED` 状态。
     - 并发上传同名文件时，因助手日志的 `秒传成功` 行仅含文件名不含 attempt ID，`_mode()` 保守标为 `UNKNOWN`，导致仪表盘「秒传成功率」长期不可用。

5. **统计查询与前端观察页（`statistics.py`、`Dashboard.vue`、`LogEvidence.vue`、`Page.vue`）**
   - 已有单快照只读事务查询、按资源/站点/日期/上传结果筛选、下载任务详情生命周期抽屉（6 阶段）及日志证据诊断页。
   - **缺口**：
     - 无按 PT 站点维度的贡献排行（上传量/下载量/分享率/预计消耗/保种时长）。
     - 无本地空间释放统计（实际释放磁盘字节 vs 逻辑删除字节）。
     - `Page.vue` 生命周期抽屉中「刮削」与「媒体库入库」硬编码为 `未实现任务采集`。
     - 缺少失败任务聚合与一键安全重试视图。

---

### 2.2 MoviePilot V3 与 P115StrmHelper 可复用原生接口核查

所有以下接口均已直接核实 `../references/MoviePilot` 与 `../references/DDSRem-Plugins/plugins.v3/p115strmhelper` 源码：

| 能力域 | 源码位置 | 实际可用接口 / 事实 | 复用建议 |
| :--- | :--- | :--- | :--- |
| **榜单与高分片单发现** | `app/chain/douban.py`、`app/chain/recommend.py` | `DoubanChain`（豆瓣 Top250/高分片单/想看）、`RecommendChain`（TMDB/豆瓣推荐列表） | 直接调用作为「分批订阅片单池」来源，禁止自写爬虫 |
| **订阅写入与查重** | `app/chain/subscribe/create.py`、`search.py`、`app/db/oper/subscribe.py` | `SubscribeChain().add(...)`、`exists(...)`、`search(...)`；`SubscribeOper().list(...)`、`list_by_media_identity(...)` | 复用 MP 原生订阅与查重，同时叠加 PT115 `core_library_ledger` 防止重复订阅已在 115 的资源 |
| **下载与整理历史** | `app/sdk/queries.py`、`app/db/oper/transferhistory.py` | `queries.list_download_history`、`queries.list_transfer_history`、`TransferHistoryOper().query(TransferHistoryFilter, QueryPageRequest)` | 继续优先走 `app.sdk.queries`；补采 `TransferHistory.mode` 与 `TransferHistory.date` |
| **下载器配置与操作** | `app/sdk/services.py` | `DownloaderHelper().get_config(name)` + `qbittorrentapi.Client` | 在现有 `QbReader` 基础上扩展只读字段采集（`uploaded`/`ratio`/`seeding_time`/`tracker`/`tags`）；写操作（删种）单独封装受控门禁类 |
| **115 云端校验与直链** | `app/chain/storage.py`、`app/modules/filemanager/storages/u115.py` | `StorageChain().get_file_item_strict(sid, Path)`（取 `fileid`/`size`/`sha1`/`pickcode`）、`U115Pan.get_stream_url()` | 复用 V0.8 已验证的 115 只读查询与 `core_probe.py` 的 302+ffprobe 能力做轻量媒体抽检 |
| **P115StrmHelper 目录上传行为** | `plugins.v3/p115strmhelper/helper/monitor/__init__.py`（L1389–L1452）、`core/u115_open.py`、`core/p115disk.py` | ① 目录上传仅输出日志（`【目录上传】...上传到网盘...成功`、`【P115Open】...秒传成功`、`【目录上传】删除源文件：...`），**不广播 MP 自定义上传完成事件**；② 若开启其内置 `delete=True`，上传+生成 STRM 后会**立即 `unlink` 源文件**，不等保种也不校验云端 SHA1 | **强烈建议**：PT 自动化链路下关闭 P115StrmHelper 的「删除源文件」开关；继续通过 `upload.py` 监控其日志捕获上传完成，再由 PT115 执行 SHA1/STRM/ffprobe 核验与保种后清理 |

---

## 3. 分阶段后续开发路线图（不破坏现有 115 整理闭环）

所有阶段严格遵循**只增不破**原则：不修改 `core_*` 现有行为，数据库仅做向后兼容增量迁移（`SCHEMA_V31+`），清理与自动订阅调度**默认关闭且先走 Dry-Run**。

### Phase P1（推荐优先）：qB 完整指标 + 统一任务状态机 + PT 站点贡献统计面板（纯只读，零风险）
- **目标**：先把「看得清」做到位，补齐 PT 运营最核心的数据闭环。
- **核心改动**：
  1. **扩展 `qb.py` 与 `download_samples` / `torrent_tasks` 增量列**：补采 `uploaded_bytes`、`ratio`、`seeding_time_sec`、`time_active_sec`、`tracker_host`、`tags`、`category`、`save_path`，并支持按配置开启「全量 qB 种子保种观察」（不仅限于 MP 已知 hash）。
  2. **补齐 `moviepilot.py` 字段**：采集 `TransferHistory.mode`（识别 `hardlink`/`move`/`copy`），并允许配置将 `downloadvolumefactor == 1` 计入普通种 1x 估算（与 `UNKNOWN` 清晰区分）。
  3. **建立显式统一任务状态机表 `pt_pipeline_tasks` & `pt_pipeline_files`（`SCHEMA_V31`）**：
     - 统一任务 ID（`pipeline_id`）串联：`mp_download_history_id` ↔ `(downloader, info_hash)` ↔ `mp_transfer_history_id` ↔ `upload_attempt_id` ↔ `115 fileid/pickcode` ↔ `strm_path` ↔ `core_library_ledger.work_key`。
     - 显式状态流转：`DOWNLOADING → DOWNLOADED → TRANSFERRED → UPLOADING → UPLOADED → VERIFYING → VERIFIED → LOCAL_CLEANED → SEEDING → TORRENT_CLEANED`（含 `FAILED` / `BLOCKED`）。
  4. **升级「PT 统计与监控」面板**：新增按 PT 站点聚合排行表（任务数、下载量、上传量、贡献分享率、预计消耗、平均保种时长）、失败任务聚合与原因分类。
- **验收标准**：飞牛 NAS 真机只读运行 24h，所有 qB 活跃/保种任务、MP 整理记录与 115 上传日志自动汇聚至统一状态机，0 写入、0 删文件。

### Phase P2：115 上传后自动完整性校验流水线（云端 SHA1 + STRM + ffprobe 抽检）
- **目标**：打通「上传成功日志 ≠ 可删除」的真正校验闭环，将任务推进至可信 `VERIFIED` 状态。
- **核心改动**：
  1. **本地 SHA1 异步低优先级计算**：仅当 `upload_attempts` 出现 `SUCCESS` 且本地文件仍存在时，在后台工作线程分块计算本地文件 SHA1 并缓存至 `pt_pipeline_files.local_sha1`。
  2. **115 云端与 STRM 自动核验器**：
     - 调用 `StorageChain.get_file_item_strict` 核验 115 云端文件存在、大小一致、云端 `sha1 == local_sha1`。
     - 复用 `cloud_verify.verify_locator` 核验本地 `.strm` 存在且 `pickcode` 匹配。
     - 复用 `core_probe.py` 的限速 302 + `ffprobe` 对单个已上传视频执行轻量媒体流探测抽检（验证可读取视频/音频流）。
     - 核验必要附属文件（NFO / 海报 / 字幕）是否已落盘。
  3. **校验通过后自动同步入 `core_library_ledger`**：让 PT 下载入库的新片与大包整理共用同一份 115 资源库账本，彻底防止后续大包重复洗版。

### Phase P3：两阶段安全清理门禁与 Dry-Run 演练（先模拟，再受控授权真实清理）
- **目标**：在满足 `AGENTS.md` 第 8 节全部 13 条硬门禁的前提下，安全释放本地 NAS 空间。
- **核心改动**：
  1. **13 项安全门禁评估器（Cleanup Gate Engine）**：每条待清理记录逐项输出布尔与证据明细，任一项未知或失败即 `BLOCKED` 禁止清理。
  2. **阶段 A — 清理本地整理临时副本（不动 qB 做种文件）**：
     - 仅当 `pt_pipeline_files` 全部保留媒体文件均为 `VERIFIED`、达到延迟清理等待时间、且确认待删路径**不是** qB 仍在做种的原路径（通过 `st_dev:st_ino` 与 `task_files` 交叉比对硬链引用数）时，允许释放本地整理目录临时副本，记录**逻辑删除大小**与**实际释放磁盘空间（`st_nlink == 1` 时才计实际释放）**。
  3. **阶段 B — 满足保种规则后安全删种**：
     - 支持按站点配置保种门槛（如最低保种时长 72h / 168h、最低分享率、H&R 宽限缓冲）。
     - 校验同 inode / 同目录不被其他活跃种子共享后，按用户开关执行 `torrents_delete(delete_files=True)` 并记录审计日志。
  4. **独立 Dry-Run 面板与显式双开关**：默认 `dry_run=True` 且自动清理默认关闭，先在飞牛 NAS 跑通 Dry-Run 模拟清理清单确认无误后再开放受控开启。

### Phase P4：分批持续自动订阅与下载队列调度器（豆瓣 Top / 高分片单自动化）
- **目标**：实现「睡后自动慢慢下完豆瓣高分片单」且绝不撑爆本地磁盘、不刷爆 PT 下载量预算。
- **核心改动**：
  1. **批量片单资源池（`pt_batch_queue`）**：支持导入豆瓣 Top250 / 高分片单、TMDB 列表或批量 TMDB ID；入池时自动对照 `core_library_ledger` 与 MP `SubscribeOper` 去重。
  2. **背压感知调度器（Backpressure Scheduler）**：
     - 每次周期检查：本地下载盘剩余空间 ≥ 保护阈值、qB 当前活跃下载数 < 最大并发数、在途未上传/未校验队列容量 < 上限、当日/当月预计 PT 下载量消耗 < 预算上限。
     - 仅在所有水位均健康时，按优先级从片单池取 N 部提交至 MP `SubscribeChain.add(...)`（并绑定站点白名单与 MP 优先级规则组）。
     - 支持随时一键「暂停调度 / 恢复调度」，默认**关闭自动提交**，需用户显式启用。
  3. **异常通知与一键重试**：结合现有 TG 通知通道，仅在队列暂停（磁盘不足/预算触顶/115 连续失败）或阶段性汇总时推送，避免消息刷屏。

---

## 4. 建议实施顺序与待用户拍板事项

1. **推荐推进顺序**：`Phase P1（只读状态机 + qB 完整指标 + 站点面板）` → `Phase P2（上传后 SHA1/STRM/ffprobe 自动校验）` → `Phase P3（Dry-Run 门禁 + 两阶段安全清理）` → `Phase P4（豆瓣高分分批自动订阅调度）`。
   - **理由**：先把「监控 → 校验 → 释放空间」这条**排水管道**跑通并验证绝对安全，再打开「豆瓣高分分批订阅」的**进水龙头**，可从根本上避免 NAS 磁盘爆满或误删做种触发 PT H&R。
2. **请用户审阅后确认以下 3 点**：
   - 是否同意按 `P1 → P2 → P3 → P4` 顺序推进（或优先先做某个阶段）？
   - 飞牛 NAS 上 `P115StrmHelper` 目录上传的「删除源文件」是否可改为关闭，交由 PT115 在校验+保种门禁后统一清理？
   - 常用 PT 站点的默认保种时长（如 72h / 168h）与本地下载盘最低剩余空间保护阈值（如 100GB / 200GB）偏好是多少？
