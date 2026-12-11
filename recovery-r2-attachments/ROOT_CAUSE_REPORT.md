# PT115 V0.2.4 P0 启动回退根因报告

**发布阻塞仍有效。** 现场已观察到同一容器重启后，插件源码和前端资源被替换成 0.2.2，SQLite 保持 V7。现场入口大小 18,219 B，SHA256 为 `72b46603bd8a7da161d1327ca55e5545241b81eb459bcd50e44fa0fb39c8208c`。GitHub 正式索引标为 0.2.2，在线入口 blob `90f57398300e2076cbbee9c8c51c06da444353f1` 经核对与现场的大小和摘要一致。

## 调用链

1. 阶段 A r2 已发布脚本的 `start()` 热装候选后进入 `finally`，还原本地仓设置并移除临时仓。之后的版本、运行状态和数据库核对发生在同一宿主进程内。脚本未在重启后检查持久候选来源和载荷收据。
2. MoviePilot V3.3.0 的 `admit_plugin_install()` 在安装本地载荷时保留先前的可信在线来源。`PluginInstallAdmission.build_identity()` 写入本地载荷类型、声明版本和实际包收据。
3. 下次启动 `_collect_online_restore_plugins()` 选中「已安装、可信在线来源存在、当前为本地载荷」的插件。`PluginSyncService.sync()` 从该集合排除仍由已登记本地仓提供的插件。已撤仓的 PT115 继续走在线恢复分支，即使运行目录仍存在。
4. 在线恢复按已绑定来源解析载荷，当市场候选仍是 0.2.2 时会重装 0.2.2。该版对高于自身支持上限的数据库拒绝打开。现场 V7 还需以 `quick_check`、`foreign_key_check` 和原记录对照确认完整性。

对应文件为 [安装准入](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/application/plugin/admission.py)、[启动初始化](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/startup/initializers/plugins.py)、[启动同步](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/runtime/extensions/plugin/sync.py)、[选源规则](https://github.com/jxxghp/MoviePilot/blob/c286157b8da5623909ab807a18ac04071e74b371/app/application/plugin/source.py) 和 [正式市场](https://github.com/laijunquan216/MoviePilot-PT115/blob/main/package.v3.json)。

## 证据边界与恢复依据

核对镜像 `jxxghp/moviepilot@sha256:d5400e3a97ebbe7190c6e61ad90e96805e2273ae9cf29ab349757290944f230a` 应用层、后端修订 `c286157b8da5623909ab807a18ac04071e74b371`、发布快照 `3b36a1cabc9c3095092984f571bd39288be0cb39` 与官方 v3.3.0 标签。六个相关文件在应用层、后端修订和官方标签间逐字节一致。审阅了镜像构建、entrypoint、backend 和核心更新的路径，并通过实际宿主启动选源源码复现了两种结果：撤仓导致在线恢复，保留持久仓时现有本地载荷跳过在线恢复。

此次启动的现场收据与日志仍应在阶段一核对。工具读取主机版本和载荷摘要、已登记来源、载荷收据、当前候选库存和当前启动范围内的脱敏日志标记。若日志已轮转或缺少相应标记，记录日志证据缺失。现场的源类型和收据仍需与已知 0.2.2 在线回退状态一致，方可恢复。

恢复继续使用 `bd4c2974b6db21ad7b3707d2e339539534a3caf7` 及原候选 ZIP。只通过宿主设置接口持久登记仅含 PT115 的仓和调用宿主安装事务，保留当前 V7、原配置、WAL 及 SHM。正式市场及历史发布保持原有状态。

## 恢复 r1 的第二个故障

恢复 r1 在首次 `NAS.inspect()` 的 `health()` 中访问助手状态。r1 的 `unwrap()` 只要发现 success、message、data 中任一字段，就按 MoviePilot 包装处理。助手的正常响应带 data，但使用自己的 code 和 msg，因此请求在容器桥接层被拒绝，主流程中原有的助手 code=0 校验没有机会运行。使用已公开的 r1 文件和阶段 A r2 固定助手模型复现了现场提示。详见 [恢复 r2 API 合同](API_CONTRACT_REPORT.md)。

现场错误在所有仓变更和备份之前。r1 已创建状态目录并打开 `.lock`，报告、备份、日志游标或安装事务没有由这次调用写入。现场目录本身尚未读取。恢复 r2 建立独立下载和状态目录，保留 r1 现场目录。
