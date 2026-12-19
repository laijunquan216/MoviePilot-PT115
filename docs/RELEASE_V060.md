# MoviePilot-PT115 v0.6.0 发布与实机联调验收报告

## 1. 版本信息与产物校验

- **版本号**：`0.6.0`（`package.v3.json` / `plugins.v3/pt115orchestrator/package.json` / `plugins.v3/pt115orchestrator/__init__.py` 三处完全一致）
- **目标平台**：MoviePilot V3（`>=3.3.0,<4`），已通过官方 `3.3.0` 与 `3.3.2` 双宿主验收
- **正式候选包**：`runtime/deliveries/MoviePilot-PT115-v0.6.0-candidate.zip`
- **包大小 / 文件数**：`398,217` 字节 / `70` 个文件
- **SHA256**：`037d5dd2c0da5904b08471a748ac65dfd26f4ee0e44d278d41a0acf1ee1b0b3d`（已通过 `sha256sum -c` 校验）

## 2. V0.6.0 核心能力与安全保护

1. **通用可配置、零硬编码**：用户可在「通用配置」自由设置 115 存储实例、115 资源库根目录、115 资源大包目录、本地 STRM 输出目录、洗版旧文件暂存区及动态下拉选择 MP 原生「优先级规则组」。
2. **最大化复用 MoviePilot 原生能力**：
   - 识别：`MediaChain.recognize_by_meta` + `MetaInfo`
   - 准入与洗版决策：`FilterModule.filter_torrents`（按规则组 `P1..Pn` 档位对比，输出【新增入库 / 洗版替换 / 留在原大包】）
   - 分类与重命名：`CategoryHelper` + `TransferChain` 命名规范
   - 二次刮削：优先调用 MP 3.3.2 原生 `ScrapingChain.scrape_metadata`（兼容旧版回退 `MediaChain.scrape_metadata`）
3. **兼容「115网盘STRM助手」**：支持 `pickcode` 与 `pickname` 两种 `.strm` 重定向格式（`/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=...`），并内置目录穿越边界校验与原子写入。
4. **默认安全的受控执行与事务回滚**：
   - `real_115_write_enabled` 默认为 `False`（仅允许 Dry-Run 模拟执行）；用户在配置页显式启用后，方可发起真实 115 移动重命名。
   - 洗版旧文件只移入暂存区、绝不硬删；执行任一步骤失败即自动原子回滚；已完成任务支持按 `run_id` 一键逆序回滚（云端文件还原 + 本地 `.strm` 清理 + 账本回滚）。

## 3. VPS 实机联调验收结果（`pt115-real-prep` + `PT115-Test`）

在 VPS 本地测试容器 `pt115-real-prep`（MoviePilot `3.3.2`）与专用 115 测试小号 `PT115-Test`（测试目录 `/PT115测试/...`）上完成真实读写端到端全链路实测：

| 验收环节 | 实测动作 | 实测结果 |
|---|---|---|
| 1. 通用测试配置 | 在 MP `3.3.2` 配置通用 12 档优先级规则组「通用影视洗版规则组」（`!BLU & !DOLBY` + 4K/1080P + CNSUB/REMUX/BLURAY/WEBDL/H265） | **通过**：`list_mp_rule_groups()` 正常读取 |
| 2. 账本扫描 | 真实扫描 `/PT115测试/媒体库/{电影,电视剧}`（39 个视频文件） | **通过**：入库 `36` 条独立作品（`unrecognized=0`），准确记录 TMDB ID、命中档位（如 `movie:155 -> P11`、`tv:250060:S01E01 -> P3`）、SHA1 与 PickCode |
| 3. 大包筛选 | 真实扫描 `/PT115测试/待处理/首包01`（51 个视频文件） | **通过**：`add=12, upgrade=0, keep_in_package=39`，准确输出 MP 分类与规范重命名目标路径 |
| 4. 真实执行（移动 + STRM + 刮削） | 选中 `movie:694`（《闪灵 (1980)》）执行真实写入（`mode=live, real_115_writes=1`） | **通过**：115 云端真实移动并重命名为 `/PT115测试/媒体库/电影/外语电影/闪灵 (1980)/闪灵 (1980) - 1080p.mkv`；本地生成兼容 `P115StrmHelper` 格式 `.strm`；真实调用 MP `ScrapingChain.scrape_metadata` 生成 `闪灵 (1980) - 1080p.nfo`（注：独立 CLI 环境下未装配图片下载 HTTP 端口，MP Web 宿主下完整可用） |
| 5. 留在原大包保护 | 检查被判定为 `KEEP_IN_PACKAGE` 的大包文件 | **通过**：`keep_file_untouched=True`，原文件丝毫未动 |
| 6. 真实一键回滚 | 对该次执行 `run_id` 调用 `rollback_execution_run`（`real_115_writes=1`） | **通过**：`status=rolled_back`，云端文件干净还原至原大包路径，本地 `.strm` 已删除，账本已恢复 |

## 4. 实机联调中发现并现场修复的真实缺陷

1. **115 存储名称与内部 UUID 映射不一致**：MP `3.3.2` 中 `U115Pan.get_existing_instance` 要求传入存储 UUID（如 `storage-...`）而非显示名称（如 `PT115-Test`）。已在 `MPStorageAdapter._resolve_storage_id()` 中自动兼容存储 ID 与显示名称。
2. **MP `FilterModule` 对父目录画质标签漏匹配**：部分资源包视频文件名不含完整压制/字幕标签（标签位于父目录名中）。已在 `core_ledger.py` 与 `core_mp_adapter.py` 中将父目录名作为 `TorrentInfo.description` 传入原生规则组引擎。
3. **115 非 VIP 账号连续调用 `U115Pan.move_item` 触发 QPS 风控**：`U115Pan.move_item` 内部无间隔连续发起 6 次 API 请求，易在 `/open/ufile/update` 阶段触发 115 限流。已在 `MPStorageAdapter` 中加入请求节流（默认 `1.5s`）、自底向上目录缓存，并将 `U115Pan` 的移动与改名拆步限速调用。
4. **MP `3.3.2` 刮削入口迁移**：MP `3.3.2` 将 `scrape_metadata` 从 `MediaChain` 迁移至 `ScrapingChain` 并返回 `(bool, str)`。已在 `core_mp_adapter._default_scrape_strm` 中优先适配 `ScrapingChain` 并保留旧版回退，同时校验返回值。

## 5. 自动化与双宿主验收矩阵

| 检查项 | 命令 / 环境 | 结果 |
|---|---|---|
| Python 全量回归 | `python3 -m unittest discover -s tests -q` | **209 tests OK**（4 skipped） |
| 前端单测与确定性双构建 | Node 22 (`npm run build` x2 + `diff -qr`) | **5/5 Node tests OK**，双构建产物字节一致 |
| 官方 MP 3.3.0 / 3.3.2 宿主合同 | `bash tools/lab/g1.sh` | **3.3.0 & 3.3.2 全通过** |
| Playwright 双宿主浏览器验收 | Chromium + MP 3.3.0 & 3.3.2 Frontend Host | **3.3.0 & 3.3.2 全通过**（Vue 联邦、双主题、移动端、页面断言） |

## 6. 安装、升级与回滚指引

- **全新安装 / 升级**：校验 `MoviePilot-PT115-v0.6.0-candidate.zip.sha256` 后，将 zip 解压覆盖至 MoviePilot V3 插件目录（`plugins.v3/pt115orchestrator/`），重启或重载插件即可；SQLite 数据库表采用向后兼容增量迁移，不破坏历史数据。
- **配置启用**：初次升级后 `real_115_write_enabled` 默认为关闭（Dry-Run 模式）。请在插件「通用配置」中核对 115 目录、本地 STRM 目录及 MP 优先级规则组并先执行一次模拟筛选，确认无误后再按需开启「启用真实执行」。
- **版本回滚**：如需回退至 `v0.4.0.0-rc1`，仅需停止插件、恢复旧版插件目录文件即可（SQLite 新增 `core_*` 表不影响旧版读取）。
