# SQLite 数据库设计

每个 PT115 实例在 SDK 数据目录下维护 `pt115.sqlite3`，使用插件自管连接。表及索引是实施合同。初版迁移创建核心观察表，验证和清理表可在对应版本补充。宿主 SQLite/PostgreSQL 差异见 [接口参考](API_REFERENCE.md)。

## 实体与约束

默认主键为 SQLite INTEGER，时间保存 UTC 整数毫秒，字节以非负 INTEGER 保存，未知用 NULL 并带原因。外部文本 ID 保留来源命名空间，映射字段用枚举或白名单。

| 表 | 核心字段与约束 |
| --- | --- |
| `resources` | `id, media_type, identity_source, identity_id, tmdb_id, title, year, scope_state, created_at, updated_at`。已知身份按 `(media_type, identity_source, identity_id)` 唯一，电影与电视剧分开。临时缺 ID 的身份待对账，按明确外部引用去重。订阅的季与范围独立于影视作品身份。 |
| `torrent_tasks` | `id, downloader_id, info_hash, generation, torrent_name, scope_state, lifecycle_state, total_bytes, current_selection_id, accepted_at, first_active_at, completion_at, completion_observed_at, timestamps_source, last_seen_at`。`(downloader_id, info_hash, generation)` 唯一，每个实例和 Hash 同时最多一条当前代次。外部任务标识按下载器实际返回保存。 |
| `resource_tasks` | `resource_id, task_id, scope, evidence_id`。关系键覆盖季集范围，资源与任务多对多，允许观察到尚未识别作品的任务。 |
| `task_submissions` | `id, task_id, mp_history_id, event_key, action, site_id, site_name, search_size_bytes, multiplier_ppm, multiplier_source, promotion_expires_at, observed_at, identity_state`。事件键或可确认的源记录去重；回补与实时记录随后合并证据。每次添加或追加保留快照，历史缺字段可空。 |
| `task_selections` | `id, task_id, revision, selected_bytes, manifest_state, completion_state, observed_at`。`(task_id, revision)` 唯一，明确文件清单完整性与观测来源。 |
| `task_files`、`selection_files` | 文件含 `task_id, provider_file_id, relative_path, size_bytes, identity_revision, role`，按任务代次及确认文件 ID 或规范相对路径唯一。选择关系含 `selection_id, task_file_id, selected, required, file_progress, download_state`，两外键需属于同任务。 |
| `file_objects`、`file_links` | 文件对象含 `storage_scope, role, normalized_path, provider_file_id, size_bytes, sha1, identity_revision`，可记录实际文件设备号和 inode。云端按存储作用域、已确认 file ID 和版本唯一，路径未确认时只登记候选。关系记录 `task_file_id, file_object_id, relation, confidence, evidence_id`，允许共享文件，并区分原始文件、整理目标、临时入口、云端、STRM 和元数据。 |
| `transfer_records` | `mp_history_id, task_id, task_file_id, src_object_id, dest_object_id, result, occurred_at, correlation_state`。MP 历史 ID 唯一，事件缺 ID 时用宿主事件键，待历史补录再补关联。保留失败和冲突证据。 |
| `upload_attempts`、`upload_events` | 尝试包含文件版本、助手实例、监控组、标准化源/目标、开始/结束、结果、方式、证据强度。事件外键可空，保留来源、流 ID、字节范围、时间、事件类型、模板版本、身份候选和脱敏字段。使用 `(stream_id, byte_start)` 唯一；跨实例文件版本和多次重试均可追溯。 |
| `download_samples`、`pt_usage` | 样本记录任务、选择版本、全种/选中/完成原始字节、状态与时点。计量记录 `task_id, submission_id, sample_interval_key, counted_bytes, multiplier_ppm, estimated_bytes, actual_billed_bytes, attribution_state`。区间键唯一，金额精度用百万分率（0、1,000,000、500,000），按基数分配后乘法，按展示精度汇总取整，避免逐样本重复和浮点漂移。提交归属不确定时保留未知。 |
| `source_streams`、`source_gaps` | 分别记录宿主历史重叠窗口或日志世代、文件锚点、偏移、来源最后成功时点，以及不可补洞的区间、原因、影响和修复结果。 |
| `verification_records` | `task_file_id, file_object_id, selection_id, check_kind, result, observed_at, evidence_ref, identity_revision`。记录大小、SHA1、STRM 目标、范围读取、媒体和元数据的独立证据，失效不覆盖旧结果。 |
| `cleanup_runs`、`cleanup_items` | 记录计划 ID、任务及选择集、模式和审核、检查清单、目标身份、结果、逻辑删除及独立的实际释放字节。保留检查失败和未知原因。早期模拟记录与观察到的第三方删除意图分开。 |

按下载器/Hash、任务及文件关联、MP 历史 ID、日志流字节偏移、站点/时间、资源/时间、文件结果/时间建立索引。列表和统计针对一致的快照，外键避免悬空；资源及事件历史删除使用显式保留策略，禁止因为下载器查不到就删历史。查询字段显式绑定参数，分页排序使用时间和唯一键，限制页大小。

## 数据流与迁移

单写入器、有界事务，读接口使用独立连接及短事务。启用外键和合理的 busy timeout。在支持锁语义的本地卷使用 WAL，运行环境无法保障 SQLite 锁语义时停用采集并报告。数据库或 SQLite 在线备份作为备份单元，恢复时同时校验结构版本与数据完整性。

每批事件规范化、幂等 upsert、关联投影和游标一起提交。历史重叠分页按 MP 主键更新资料，事件处理按宿主幂等键。重放或存储临时失败可重跑批次。派生统计与状态可按任务重建。持久化前只提取允许字段，凭据、带签名 URL、令牌、Cookie、Passkey、完整未知日志和完整宿主事件对象均不进入数据库。管理员界面按需显示路径，日志只记录脱敏摘要。

用连续版本和 `PRAGMA user_version` 跟踪迁移。迁移前停止写入并核对备份，事务内升级和检查，失败回滚并保留旧库，发现较新结构时拒绝写入。迁移、启动与重载共用实例锁，跨进程限制同一数据库的写者，进行中断恢复、旧版升级、重复启动和有限空间测试。

## V0.1.0 实际基线与云端索引增量

前面的实体表是 Phase 01 的逻辑模型。候选版本 `b8e6ca3` 的实际迁移为 SQLite `user_version=4`，已落地 `source_streams/source_gaps/evidence`、`mp_observations`、`torrent_tasks/task_files/download_samples/pt_usage`、`upload_events/upload_attempts`。`task_files` 按 `(task_id,file_key,revision)` 标识。旧证据中没有可靠云端 ID 或 SHA1 的保持原样。以下为拟新增的结构。

| 表及拟实施阶段 | 主键、索引和职责 |
| --- | --- |
| `cloud_scopes`、`cloud_roots` · V0.2 | PT115 内部账号作用域、已确认的宿主存储实例映射、授权根目录 ID、用途、配置版本及覆盖状态。存储别名、实际账号、挂载路径分别记录。只存引用，不存 Cookie、Token、签名直链。无法证明账号相同的配置保持独立。 |
| `cloud_objects`、`cloud_object_revisions`、`cloud_paths` · V0.2 | 对象以 `(scope_id, provider_object_id)` 唯一，目录也作为对象并记录父目录 ID。保存初见、当前、历史路径、精确大小、更新时间、PickCode、完整 SHA1 和来源。摘要索引为 `(sha1,size)`，仅已验证值参与筛选。同一文件移动写新位置和证据；内容发生变化则新建内容修订并撤销受影响校验。路径域内冲突不合并，无 ID 原始证据可进入待关联队列。PickCode 受限显示，不能取代对象或内容身份。 |
| `cloud_scan_epochs`、`cloud_scan_queue` · V0.2 | 保存授权根、目录 ID、当前页/游标、路径代次、上次完成及局部缺口。目录页 upsert 与游标同事务。需完整代次与再次严格查询才能确认不存在，并保留历史。支持分批扫描、恢复、取消与多根覆盖查询。 |
| `cloud_links`、`verification_records` · V0.2 | 关联云对象修订和既有 PT 文件或整理证据，可带 STRM 路径和验证项。上传与 STRM 共用对象关联和验证记录。历史通过只追加的映射访问，禁止将相同路径推定为已验证。分别保存文件身份、大小、SHA1、STRM 内容、Range、媒体、元数据、Emby 等验收证据。 |
| `asset_groups`、`asset_members`、`asset_observations` · V0.3 | 分组保存媒体、剪辑、季集、版本角色和分组修订，引用云对象修订。成员角色含主媒体、轨道、字幕、附属文件和光盘结构。分辨率、编码、码率、来源、HDR/DV/SDR、音轨、字幕、NFO 线索分别带来源、置信度、状态和时间。索引覆盖确认的媒体身份、内容摘要及版本组。 |
| `ingest_packages`、`package_revisions`、`package_members` · V0.3 | `(scope_id,root_dir_id,package_dir_id)` 唯一。记录任务名的当前展示、原始根路径、完整与稳定证据、清单摘要、成员、发现和确认时间。移动出包的历史成员保留，可分别统计初始、已入库和当前剩余容量。 |
| `quality_policies`、`ingest_plans`、`ingest_plan_items` · V0.3 | 冻结策略版本、识别和覆盖证据、资产版本、分值、计划源／目标、选中或保留理由、用户例外、前置状态与预览报告。更新生成新修订或明确失效；保留原方案供审计。 |
| `ingest_claims`、`ingest_steps`、`ingest_artifacts` · V0.4 | 按账号和有效的对象、内容／版本组及目标路径建立活跃唯一占用，步骤使用 `(plan_item_id,step_kind)` 幂等键并记录尝试和外部证据。产物保存实际路径、角色、绑定、发布签名和所有权。用户审核、重试、状态变更和释放保留审计事件。 |

字节采用 SQLite INTEGER 和 API 十进制字符串，未知统计同时显示覆盖。字段值未知以 NULL 和原因表达。数据模型区分文件标识、内容修订、路径位置、版本组和用户是否批准，分别有唯一性与有效性约束。V0.2 只增 `SCHEMA_V5` 所需的索引、关联和校验表，后续阶段仅追加对应迁移；具体迁移编号在实施提交时跟随已有版本顺序。所有消费者共用一个实例库的 115 索引。

迁移复用 `Store.start/_backup/_migrate` 的进程锁、备份、`BEGIN IMMEDIATE`、`foreign_key_check` 和 `PRAGMA user_version`。一次增量只涉及 DDL 和少量初始化，不在启动中扫描 160 TB 或做外部 I/O。旧上传日志待关联可后台分批回填，只增加关联证据。现有表结构、列义、主键和查询合同维持兼容。升级副本测试必须含旧版事件、游标和历史。旧二进制会拒绝打开更高 schema，回退需停扩展、归档新库和新的动作账本，并从校验过的升级前备份恢复；云端移动或元数据状态需独立对账。降级不会还原外部副作用。

## V0.2.3 增量 V6

增加摘要来源及采集时间、扫描读取批次及异常、目录文件数与已知容量累积，以及独立的账号证据表。既存 V5 记录和 NULL 语义保持。V5 已有摘要缺可信来源，完整去重不使用该摘要。只有受信读适配器可以提供账号声明，检测变化后将原范围证据设为失效并停止合并；未取得可验证身份的适配器不得声称账号一致。扫描实际使用的宿主整目录 DTO 保持非权威覆盖。

V6 作业容量以十进制文本累计，避免合计时溢出。V5 中途扫描作业即使续读，旧前缀缺失的文件容量统计仍为未知。手动远程校验与自动本地定位共享对象及版本边界。媒体校验状态和时间不暴露签名地址或 PickCode。回补最近任务继续通过现有 `source_streams` 键保存，独立记录本次指标。

## V7 原生索引证据

V7 使用独立增强空间映射现有存储实例，账号绑定保留在 `cloud_scope_accounts`。新增 `cloud_native_pages` 保存分页回执，`cloud_native_checks` 保存详情校验，`cloud_native_diagnostics` 保存固定原因。扫描增加 `coverage_level`、`native_requests` 和 `paused`。版本迁移由单个立即事务保证，V5/V6 迁移前保留 SQLite 一致性快照。
