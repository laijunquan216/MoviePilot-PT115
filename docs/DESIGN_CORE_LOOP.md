# PT115 核心闭环重构方案（V0.6 通用版）

- **基线提交**：`7e33b04`（`develop/pt115-v040-unified`）
- **目标平台**：MoviePilot V3（官方 `3.3.0` 与 `3.3.2` 双版本验证）
- **安全边界**：开发与离线/双宿主验收阶段，`real_115_writes = 0` 默认硬关闭；洗版旧文件仅移入用户配置的暂存目录，**绝不硬删除任何文件**；绝不触碰正式 NAS 或输出任何凭据。

---

## 一、参考源码摸底与原生复用矩阵

以下全部接口均经本机参考源码 `../references/pt115-compat/MoviePilot-v3.3.{0,2}` 与 `../references/DDSRem-Plugins/plugins.v2/p115strmhelper` 核实：

| 业务环节 | 复用的原生接口 / 规范 | 核实源码位置 | PT115 适配策略 |
|---|---|---|---|
| **影视识别** | `MetaInfoPath`、`MetaInfo`、`MediaChain.recognize_media` | `app/sdk/media.py`、`app/chain/_recognition.py` | 优先调用宿主原生识别，离线测试通过薄适配接口注入替身，不自建识别引擎 |
| **准入与洗版优先级** | `FilterModule.filter_torrents`、`RuleHelper`、`SystemConfigKey.UserFilterRuleGroups` | `app/modules/filter/__init__.py`、`app/application/rules/` | 按规则组 `P1 > P2 > ... > Pn` 顺序求值；`pri_order = 100 - (rank - 1)`（数值越大越优先，`P1=100` 优于 `P7=94`）；未命中任何档位即拒绝入库 |
| **分类与重命名** | `classify_media`、`TransferChain.recommend_name`、`settings.MOVIE_RENAME_FORMAT` / `TV_RENAME_FORMAT` | `app/sdk/classification.py`、`app/chain/transfer/format.py` | 复用 MP 生效分类策略与重命名模板，绝不硬编码特定用户目录结构 |
| **二次刮削** | `MediaChain.scrape_metadata` | `app/chain/scraping.py` | 仅在本地 `.strm` 生成落盘成功后触发 MP 原生刮削（生成 NFO/海报/背景图） |
| **115 移动/重命名** | `StorageChain.create_folder` / `rename_file` / `get_file_item` + 115 移动适配 | `app/chain/storage.py` | 经统一执行器与事务日志封装；开发测试期由 `REAL_115_WRITE_ENABLED=False` 硬门禁保护，离线全链路通过内存/沙箱存储替身验证 |
| **115网盘STRM助手兼容** | `StrmUrlGetter.get_strm_url` | `p115strmhelper/utils/strm.py` | 对齐默认格式 `{origin}/api/v1/plugin/P115StrmHelper/redirect_url?pickcode={pickcode}` 与 `pickname` 格式（追加 `&file_name={quote(name)}`），支持 17 位字母数字 `pickcode` 校验 |

---

## 二、高度通用的插件配置模型（零硬编码）

所有路径与规则组均由用户在配置页自由设置，不内置任何私库路径或硬编码规则名：

| 配置字段 | 类型 | 说明 |
|---|---|---|
| `u115_storage` | `str` | 绑定的 MoviePilot `u115` 存储实例 ID |
| `u115_library_roots` | `list[str]` | 115 资源库根目录列表（支持多根目录，如电影/剧集分库） |
| `u115_package_roots` | `list[str]` | 待扫描的 115 资源大包目录列表 |
| `local_strm_root` | `str` | 本地 `.strm` 输出根目录（按资源库相对路径映射） |
| `u115_staging_root` | `str` | 洗版旧文件暂存目录（洗版时先移入暂存区，**绝不硬删**） |
| `priority_rule_group` | `str` | 动态下拉选择的 MP 已配置「优先级规则组」名称 |
| `strm_helper_origin` | `str` | 「115网盘STRM助手」访问地址（如 `http://127.0.0.1:3000`） |
| `strm_url_format` | `"pickcode" \| "pickname"` | 与 `P115StrmHelper` 完全一致的 `.strm` 链接格式开关 |
| `real_115_write_enabled` | `bool` | 真实 115 写入开关，**默认恒为 `False`** |

---

## 三、核心闭环架构（M2 + M3）

### 1. 115 资源库账本（`core_library_ledger`）
- 按 `(media_type, tmdb_id, season, episode)` 维度记录正式资源库当前在库文件：`object_id`、`provider_id`、`pickcode`、`sha1`、`size`、`cloud_path`、**当前命中的优先级档位**（`rule_group`、`priority_rank` 如 `7`、`priority_label` 如 `P7`、`pri_order` 如 `94`）、以及 **本地 `.strm` 状态**（`strm_path`、`strm_status`）。
- 持久化于插件独立 SQLite，重启后无损回读。

### 2. 大包扫描三态筛选引擎（`core_screening.py`）
对资源大包中的每个媒体文件，依次执行：**MP 识别 → MP 优先级规则组求值 → 查库对比 → MP 分类重命名目标计算**：
- **`ADD`（新增入库）**：资源库账本中不存在同作品/同集，且命中当前优先级规则组某一档位（如 `P3`），且无精确 SHA1 重复。
- **`UPGRADE`（洗版替换）**：资源库账本中已存在同作品/同集（如 `P7`），且新文件 SHA1 不同并命中**严格更高优先级档位**（如 `P1`，即 `new.pri_order > old.pri_order` / `new.rank < old.rank`）；输出清晰的 `old_rank -> new_rank` 对比及旧文件暂存目标路径。
- **`KEEP_IN_PACKAGE`（留在原大包）**：精确 SHA1 重复、画质/档位不如或等于库内现有版本、未命中规则组（如被排除蓝光原盘/杜比视界）、或身份未确认——**绝不触碰原大包文件**。

### 3. 执行闭环与事务回滚（`core_executor.py`）
对管理员显式勾选的 `ADD` / `UPGRADE` 任务：
1. **事务日志落盘**（`core_execution_runs` / `core_execution_steps`）：每步前置记录原始路径、目标路径、暂存路径与旧账本快照。
2. **洗版保护**：若为 `UPGRADE`，先将资源库旧文件移入 `u115_staging_root/<run_id>/...`（绝不硬删），再移动新文件。
3. **115 移动与重命名**：按 MP 原生分类+重命名目标移动新文件（受 `REAL_115_WRITE_ENABLED` 门禁保护，测试阶段由沙箱存储执行器验证）。
4. **本地 `.strm` 生成**：按 `P115StrmHelper` 格式生成本地 `.strm` 文件（支持 `pickcode` 与 `pickname` 双模式）。
5. **触发 MP 原生刮削**：对新生成的 `.strm` 触发 `MediaChain.scrape_metadata`（离线测试通过回调/替身校验入参）。
6. **更新资源库账本**；若任一步骤失败，按已完成步骤**逆序回滚**（删除新 `.strm`、新文件退回原大包、旧文件从暂存区还原、恢复账本快照）。

---

## 四、前端四页精简重构（M4）

收敛为 4 个清晰直观的工作台视图（同步兼容既有路由）：
1. **资源库清单**：查看在库影视、命中优先级档位（`P1..Pn`）、`pickcode` 与 `.strm` 状态。
2. **大包扫描与筛选**：一键扫描大包，按「新增入库 / 洗版替换（含新旧档位对比）/ 留在原大包」三态筛选并勾选模拟执行。
3. **执行记录与回滚**：查看每次执行批次、逐项步骤状态、暂存区旧文件位置与一键逆序回滚。
4. **通用配置**：自由设置资源库根目录、大包目录、本地 STRM 根目录、洗版暂存目录、动态下拉选择 MP 优先级规则组与 STRM 助手格式。

---

## 五、VPS 等价测试配置（`tests/core_loop_fixture.py`）

为在无正式 NAS 配置的 VPS 上完整跑通端到端测试，提供等价通用夹具：
- **多分类目录**：电影（华语电影 / 外语电影 / 动画电影）、电视剧（国产剧 / 欧美剧 / 日韩剧）、动漫、纪录片。
- **P1–P12 多档优先级规则组**（`通用影视洗版规则组`）：
  - 统一排除：`蓝光原盘 (BDMV/ISO)` 与 `杜比视界 (DV/DoVi)`；
  - `P1`–`P4`：2160p + 中文字幕（REMUX > BluRay HEVC > WEB-DL HEVC > 其他 2160p）；
  - `P5`–`P8`：1080p + 中文字幕（REMUX > BluRay HEVC > WEB-DL HEVC > H.264）；
  - `P9`–`P12`：2160p/1080p 无中字兜底档位（按分辨率与编码排序）。
