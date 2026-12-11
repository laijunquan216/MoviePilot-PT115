# 飞牛 NAS V0.2.4 候选验收

工具 `tools/pt115-nas-v024.sh` 适用于 0.2.2/V5 或 0.2.3/V6 直升。先将候选 ZIP 与 SHA256SUMS 保存在同一私有目录并核验。将原始 ZIP 解包到宿主一个独立的本地仓目录，例如容器内 `/config/pt115-v024-candidate.acceptance`。通过 MoviePilot 的本地仓设置明确登记，保留原仓配置并排除其他同名本地候选。工具核对该目录与校验过的候选 ZIP 内容完全一致。现场仅由管理员执行。

```bash
sudo bash ./pt115-nas-v024.sh backup
sudo bash ./pt115-nas-v024.sh upgrade "$backup_dir" /config/pt115-v024-candidate.acceptance "$bundle_dir"
sudo bash ./pt115-nas-v024.sh enable "$backup_dir"
sudo bash ./pt115-nas-v024.sh verify
```

备份路径使用 `backup` 输出。备份包含配置、旧插件安装文件、日志轮转记录和 SQLite 一致性快照，快照中包含源日志游标。V5 或 V6 与旧插件版本须匹配。继续前确认存在 BACKUP_COMPLETE。停用观察之后工具核实写锁释放。恢复观察配置时公开索引、增强索引和主动 STRM 校验均保持关闭，管理员随后按验收阶段启用。

1. 核对 V7、旧任务与云对象、已观察记录及 115 日志游标和历史数据保留。先做只读观察，保持索引关闭。
2. 只启用一个已知小测试目录。分别提交公开扫描和增强扫描，验证冷启动、版本、账号校验与独立空间。核对列表 SHA1 与手动按 ID 校验，确认字节数和文件身份。少量请求验证暂停、复验与异常结果。
3. 单独批准后选择一个条目数明确且能跨页的测试树，记录目录数、文件数、请求预算、C2/C3 及波动结果。大目录模拟表现只用于容量规划。
4. 新版本异常时停止观察，执行下方回滚。继续保留升级期间的数据库文件组和插件目录，先核实恢复后的旧 schema 再启用旧观察。旧插件直接打开 V7 禁止执行。

```bash
sudo bash ./pt115-nas-v024.sh rollback "$backup_dir"
sudo bash ./pt115-nas-v024.sh verify
sudo bash ./pt115-nas-v024.sh enable "$backup_dir"
```

回滚成功后按验收前记录恢复本地仓设置。验收期间保持 MT、下载器、P115StrmHelper、MoviePilot 核心、共享授权和所有网盘文件原状。
