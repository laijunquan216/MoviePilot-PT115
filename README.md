# MoviePilot-PT115 · PT115 自动化管理中心

面向 **MoviePilot V3（>=3.3.0, <4）** 的独立 Python + Vue 3（Module Federation）插件，统一管理 115 云端资源库账本、大包智能筛选洗版、兼容 P115StrmHelper 的 STRM 生成与 MP 原生刮削，以及 PT 下载统计、上传监控、云端严格核验、本地安全清理与自动追片调度。

- 插件类名：`PT115Orchestrator`
- 插件目录：`plugins.v3/pt115orchestrator`
- 当前版本：**v0.9.84**（与 `package.v3.json` 保持同步）
- 持久化存储：独立 SQLite 数据库（WAL 模式，向后兼容增量迁移）

> 仅处理用户具有合法使用权限的资源，所有下载、保种与清理均须遵守对应 PT 站点规则。

---

## 核心功能

1. **115 资源库清单（统一账本 + 断点续扫 + 缺 STRM 补齐）**
   - 递归扫描已配置的 115 资源库根目录，支持增量同步与全量重扫。
   - 内置 SQLite 断点续扫（`core_scan_checkpoints`，24 小时 TTL、损坏自动降级、仅成功列举目录入 `seen`、`missing_roots` 保护不误删账本），中途失败或重启可从断点恢复。
   - 自动识别并清理历史剧集 `S00E00` 与重复 `cloud_path` 脏行；支持「缺 STRM」筛选与后台异步「一键补齐缺失 STRM 并刮削」（生成兼容 P115StrmHelper 的 `.strm` 并触发 MP 原生 `ScrapingChain` 刮削）。
2. **大包扫描、三态筛选与事务执行 / 逆序回滚**
   - 扫描待入库 115 资源大包，结合 MoviePilot 优先级规则组进行 `ADD`（新增入库）/ `UPGRADE`（高配洗版）/ `KEEP_IN_PACKAGE`（保留原包）三态筛选，支持按原因分组折叠、分区排序、免扫 115 极速重算与限速安全媒体探测。
   - 执行前落盘预写意图记录（intent log），移动中间态失败自动补偿回滚；洗版旧版本仅移入配置的 115 暂存目录（默认 `/PT115洗版暂存`），**绝不硬删或清空原包与回收站**；所有执行批次支持一键逆序回滚。
3. **PT 自动化（站点与流量 / 任务进度 / 空间清理 / 自动追片）**
   - **站点与流量**：统计各站点种子数、总下载、确认免费、计费下载、累计上传、分享率、保种时长与已腾出本地空间，支持 Tracker 域名合并与统计起点重置。
   - **任务进度**：按 `进行中`、`待核验`、`保种中·已完成`、`已清理`、`有异常` 分类展示四步进度；支持剧集逐集精确核验（防串集）、洗版归档中性提示、单条或一键忽略已删种/缺失异常。
   - **空间清理**：多道安全门禁预检、模拟预览（Dry-Run）与人工勾选二次确认后单阶段彻底释放（先删 qB 种子，再删下载源文件与经 `dev+ino` 校验的硬链及关联刮削目录）。
   - **自动追片**：支持豆瓣 Top250 / 热门剧集与手动 TMDB 片单导入，严格 fail-closed 去重，受磁盘剩余保护线、并发下载数、在途任务上限与近 30 天月度预算衰减共同背压保护。
4. **仿 P115StrmHelper 蓝白粉多主题固定弹窗界面**
   - 自适应宿主浅色、深色、紫色暗色与透明毛玻璃主题；弹窗采用固定视口尺寸与 `scrollbar-gutter: stable` 内部滚动，切换页签或刷新无高度/横向跳动；通用配置页提供左侧分组导航、模块状态卡片网格与路径拓扑映射。
5. **并发互斥与全局限流**
   - 跨类型后台写任务互斥（冲突返回 HTTP `409`）、任务取消（循环内真实响应 `cancel_event`）、插件停用写门禁保护、重启自动收敛遗留僵尸任务及统一 115 请求限流器。

---

## 空间清理门禁与策略语义

### 清理策略（`cleanup_timing_policy`）

| 策略 | 含义 | 自动清理约束 |
| --- | --- | --- |
| `manual_only` | 仅手动删 | 仅允许在「空间清理」页人工勾选并在二次确认弹窗确认后执行 |
| `after_seed` | 满保种时长与分享率后删（默认） | 需显式开启 `auto_cleanup_enabled=True` 且关闭 `cleanup_dry_run=False`，按 `auto_cleanup_interval_minutes` 节流触发 |
| `after_verified` | 核验完成后立即删 | 同样受 `auto_cleanup_interval_minutes` 节流与 `cleanup_dry_run` 总开关硬约束；`cleanup_dry_run=True` 时仅演练不真实删除 |

### 核心安全门禁

- **前置 strict 云端核验**：采集器执行自动清理前，必先对候选任务（含 `UPLOADED`、超期 `VERIFIED` 及存量 `local_fast` 记录）串行限速运行 `verify_pending_tasks(local_fast=False)`；核验触发风控熔断或存在失败时，本轮直接中止不执行清理。
- **调用意图显式区分（`preview` / `manual` / `auto`）**：
  - `preview`（模拟预览）：只评估门禁与预计腾出空间，零删种、零删文件。
  - `manual`（手动勾选确认）：需明确传入 `pipeline_ids` + `confirmed=True`；`manual_only` 策略放行手动确认清理，但完整性、SHA1、STRM 实时有效性、跨种子共享硬链与 qB 状态复核等门禁照常执行。
  - `auto`（自动清理）：仅当 `auto_cleanup_enabled=True`、`cleanup_dry_run=False` 且策略为 `after_verified` 或 `after_seed` 时才可触发；旧配置残留 `cleanup_dry_run=True` 升级后默认暂停自动删除，需在「空间清理」重新点击保存确认后再启用。
- **真实云端证据与 SHA1 强校验**：日常快检（`local_fast=True`）不写入 `core_library_ledger` 也不刷新 `verified_at`；strict 云端核验不采信历史账本替代远端查询、远端明确不存在立即阻断；云端未返回 SHA1 时单列 `size_only_unconfirmed`（`PENDING` 待确认），不自动放行删除；抽检跳过（`checked=False`）不置 `ok=True`；STRM `pickcode` 精确匹配且清理前实时复核磁盘文件非空可读。
- **逐文件、清单完整性与跨种子 inode 保护**：要求 `task_files` 选中视频集合与 `pt_pipeline_files` 完全一致（缺行即阻断）；删除前按路径与 `(dev, ino)` 双向核对其他活动种子共享硬链；qB 状态未知或整理路径文件大小变化时保留文件不标 `TORRENT_CLEANED`；洗版替代与孤立残留拒绝空 STRM 或无账本记录放行。

---

## 安全边界与自动清理开启前提

默认配置下所有高风险能力均处于关闭 / 模拟状态：

- `real_115_write_enabled = False`（默认 Dry-Run 模拟，不真实移动/重命名 115 文件）
- `auto_cleanup_enabled = False`、`cleanup_enabled = False`、`cleanup_dry_run = True`（默认不自动删除本地文件与种子）
- `schedule_enabled = False`、`schedule_paused = True`（默认不自动提交追片订阅）

**正式开启自动清理前，请务必确认已满足以下全部前提**：

1. 已在 MoviePilot 正确配置 115 存储、qBittorrent 下载器、P115StrmHelper 上传日志路径及本地 STRM 根目录，且路径映射准确。
2. 已在「任务进度」/「空间清理」对目标任务完成过 **strict 云端核验**（接口 `POST /pt/tasks/verify-pending` 传入 `cloud_verify: true` 或单任务「去核验」），确认云端文件存在、大小/SHA1 与本地 STRM 完全一致且未触发 115 风控。
3. 已先在 `cleanup_dry_run = True` 状态下运行至少一轮「模拟预览」或自动演练，核对清理记录中的预计删种对象、硬链路径与释放容量完全符合预期。
4. 已按所在 PT 站点规则设置合理的 `min_seed_hours`、`min_ratio`、`delay_cleanup_minutes` 与 `auto_cleanup_interval_minutes`。
5. 确认上述核对无误后，再显式关闭 `cleanup_dry_run = False` 并选择对应策略（`after_seed` + `auto_cleanup_enabled = True`，或 `after_verified`）。

---

## 本地验证与双宿主验收

```bash
# 1. 前端契约检查与 Module Federation 构建
cd plugins.v3/pt115orchestrator
npm test
npm run build

# 2. 全量 Python 单元测试（离线临时 SQLite + 脱敏替身）
cd ../..
python3 -m unittest discover -s tests -q

# 3. MoviePilot v3.3.0 / v3.3.2 双宿主合同验收
bash tools/lab/g1.sh
```

更多架构与设计文档见 `docs/` 目录（[需求](docs/REQUIREMENTS.md)、[架构](docs/ARCHITECTURE.md)、[数据库设计](docs/DATABASE_DESIGN.md)、[状态机](docs/STATE_MACHINE.md)、[资源包方案](docs/PACKAGE_INGEST.md)）。开发规范遵守 [AGENTS.md](AGENTS.md)。
