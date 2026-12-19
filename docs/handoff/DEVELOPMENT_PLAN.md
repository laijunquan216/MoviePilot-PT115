# 开发计划

## P0 Worker与合并门槛
目标是确认任务入口、主仓库合并、业务差异门槛。模块为tools/worker和Git流程。前置是保留当前任务证据。验收要求是每个任务有业务源文件、专项测试、Git提交。

## P1 145项业务转换
修改package_identity、package_duplicates、package_versions、package_cross、package_preflight、package_plan。输入是145项只读索引和封存快照，输出是逐项version_advice、preflight、conflict_reason、manual_review、actual_eligible。测试覆盖精确重复、疑似重复、版本共存、冲突和禁止执行。

## P2 关联与恢复
完善PT候选、PickCode、STRM定位，补齐断点续扫、事务、回滚和重启回读。

## P3 双宿主验收
在MP3.3.0和3.3.2执行新鲜构建、页面截图、断言、重启回读。

## P4 发布
生成候选包、安装/升级/回滚说明、验收矩阵和SHA256。
