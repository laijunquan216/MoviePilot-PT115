# MoviePilot-PT115 V0.4.0.0 正式候选包发布说明与最终验收矩阵

- **插件标识**：`PT115Orchestrator`
- **发布版本**：`0.4.0.0`
- **目标平台**：MoviePilot V3（`>=3.3.0,<4`，已于官方 `3.3.0` 与 `3.3.2` 双宿主验证）
- **源码分支**：`develop/pt115-v040-unified`
- **候选产物**：`runtime/deliveries/MoviePilot-PT115-v0.4.0.0-candidate.zip`
- **产物 SHA256**：`2dd76058fdeb422c6279abfc891b2965450ff012b0894be1d35626f64ddde1ee`（69 个运行文件，382,756 字节）
- **安全边界**：本候选版全程保持只读预检与只读索引模式，**真实 115 写入 = 0**，**文件内容读取 = 0**，**正式 NAS 未访问**，不含任何 Cookie/Token/OAuth/Passkey/凭据文件。

---

## 一、安装说明（全新安装）

1. **校验候选包完整性**：
   ```bash
   cd runtime/deliveries
   sha256sum -c MoviePilot-PT115-v0.4.0.0-candidate.zip.sha256
   ```
   确认输出 `MoviePilot-PT115-v0.4.0.0-candidate.zip: OK`。
2. **检查包内结构**（确认无敏感文件或缓存产物）：
   仅包含 `package.v3.json`、`plugins.v3/pt115orchestrator/*.py` 与 `plugins.v3/pt115orchestrator/dist/assets/*`。
3. **部署到 MoviePilot V3 本地插件仓库**：
   - 将压缩包解压至 MoviePilot 配置的 `PLUGIN_LOCAL_REPO_PATHS` 目录，或在 MoviePilot 插件市场通过本地仓库安装 `PT115Orchestrator`。
   - 确认插件版本显示为 `0.4.0.0`，并在插件配置中默认保持只读观察开关，**不启用任何未授权写入或自动清理**。
4. **首启核验**：
   - 重启 MoviePilot 后进入插件配置页与云端索引页，确认 `GET /api/v1/plugin/PT115Orchestrator/status` 返回 HTTP 200，管理员权限门禁正常（未认证 401、非管理员 403）。

---

## 二、升级说明（从 V0.2.x / V0.3.x 升级）

1. **升级前备份（必须）**：
   - 停止 MoviePilot 或暂停 PT115 插件后台采集与扫描任务。
   - 备份插件独立 SQLite 数据库 `pt115.sqlite3`（含 `-wal` / `-shm` 同目录副本）及当前旧版插件目录。
2. **覆盖升级**：
   - 使用校验通过的 `MoviePilot-PT115-v0.4.0.0-candidate.zip` 覆盖本地插件仓库文件，通过 MoviePilot 插件管理页面触发升级或重启宿主。
3. **数据库向后兼容说明**：
   - V0.4.0.0 延续独立 SQLite 增量迁移策略，不破坏历史 `cloud_objects` / `cloud_paths` / `cloud_revisions` / `upload_attempts` 数据。
   - 新增计划检查点表 `pkg_plan_checkpoints` 采用惰性 `CREATE TABLE IF NOT EXISTS` 创建，不影响既有表结构与只读查询。
4. **升级后核验**：
   - 核对已有云端索引对象数、历史扫描记录与配置项在重启后完整回读。
   - 确认 `native_host.client_preflight` 默认离线执行（`verify_identity=False`），打开诊断页不会触发非预期外网 115 请求。

---

## 三、回滚说明

若升级后出现宿主兼容异常或需要退回上一已验证版本，按以下步骤安全回滚（**严禁删除任何源媒体文件或 115 云端对象**）：

1. 在 MoviePilot 中停用 `PT115Orchestrator` 插件并停止后台扫描。
2. 将本地插件仓库目录还原为备份的旧版本插件文件，并校验旧版包 SHA256。
3. 若需同步回退数据库状态，使用升级前备份的 `pt115.sqlite3` 快照替换当前文件（保留故障现场副本以便事后审计，切勿直接覆盖删除）。
4. 重启 MoviePilot，核对插件版本号、只读状态接口与历史记录回读正常。

---

## 四、最终验收矩阵

| 验收项 | 目标 / 范围 | 验证方式与命令 | 实测结果 | 状态 |
|---|---|---|---|---|
| **P1 · 145 项只读索引完整业务转换** | `package_identity` / `duplicates` / `cross` / `versions` / `preflight` / `plan` / `readonly_plan` | 专项单测 16 项 + `runtime/v040-business-reports.json`（91 包内文件 + 54 媒体库文件 = 145 文件 / 145 SHA1）离线回放 | 逐项产出 `version_advice`、`preflight`、`conflict_reason`、`manual_review`、`actual_eligible`；精确重复 39 视频/54 总对象、疑似重复 34、默认忽略旧元数据 40、`allowed=0`、`actual_eligible=0`、`writes=0` | **通过** |
| **P2 · PT 候选、PickCode 与 STRM 定位** | `cloud_verify.py`、`cloud_queries.py` | `test_p2_pt_strm_locator.py`、`test_cloud_verify.py`、`test_cloud_index.py` | 支持 `pickcode`/`pick_code` 双参数并拒绝歧义；PickCode 变更自动失效 STRM 并标记 `pickcode_changed`；`object_detail` 透出 `pt_candidates` 且恒定 `cleanup_eligible=False` | **通过** |
| **P2 · 断点续扫、事务回滚与重启回读** | `cloud_scan.py`、`package_preflight.py`（`PersistentExecutor`） | `test_p2_recovery_transactions.py`、`test_cloud_scan.py` | 暂停→重启→续扫完整恢复；错页触发 `CoverageError` 整页原子回滚；SQLite 检查点支持崩溃幂等续跑、逆序回滚、`unknown` 保留与重启回读；`allowed=False` 严守不执行 | **通过** |
| **P3 · 前端新鲜生产构建** | `plugins.v3/pt115orchestrator/` | Node 22 断网容器双构建 `npm run build` + `diff -qr first dist` + `check_feedback.mjs` + `check_package_preview.mjs` | 两次构建产物字节级完全一致，前端单测全通过 | **通过** |
| **P3 · MP 3.3.0 新鲜宿主验收** | 官方镜像 `moviepilot:3.3.0` (`sha256:83cb2473...`) + Playwright Chromium (`--network none`) | `tools/lab/g1.sh` + 容器内 P1/P2/P3 重启回读（7/7）+ `check_browser.py` | 断网宿主合同通过（0 网络调用）；重启回读 7/7 通过；Chromium 3.3.0 断言通过并产出 18 张新鲜截图（`runtime/p3-dual-host-20261219/screens-3.3.0/`） | **通过** |
| **P3 · MP 3.3.2 新鲜宿主验收** | 官方镜像 `moviepilot:3.3.2` (`sha256:62a519e8...`) + Playwright Chromium (`--network none`) | `tools/lab/g1.sh` + 容器内 P1/P2/P3 重启回读（7/7）+ `check_browser.py` | 断网宿主合同通过（0 网络调用）；重启回读 7/7 通过；Chromium 3.3.2 断言通过并产出 11 张新鲜截图（`runtime/p3-dual-host-20261219/screens-3.3.2/`） | **通过** |
| **P4 · 候选包与 SHA256 审查** | `tools/build-v040-candidate.py`、`tests/test_p4_release_bundle.py` | 确定性打包 + `sha256sum -c` + 禁包项扫描 | 69 文件 ZIP 完整、确定性 SHA256 一致、0 凭据/缓存/运行时泄露 | **通过** |
| **全项目回归** | `tests/` 全量测试集 | `python3 -m unittest discover -s tests -q` | 195 passed, 4 skipped（3 项旧 schema-7 历史迁移契约 + 1 项沙箱外参考源码检查），0 失败 | **通过** |
| **安全与只读边界** | 全流程 | 静态代码门禁 + 断网容器验证 | 真实 115 写入 = 0，文件内容读取 = 0，正式 NAS 未访问，未提交任何敏感凭据或 `codex-session-*.md` | **通过** |
