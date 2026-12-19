# PT115 项目需求

## 已确认能力
|需求|状态|当前证据|后续验收|
|---|---|---|---|
|115待处理目录扫描与只读索引|部分完成|RootProof、三目录、145文件、145 SHA1|新鲜受限目录回放|
|文件/目录ID、父链、路径历史、大小、SHA1、PickCode|部分完成|runtime/rootproof-20261218及索引结果|逐对象字段矩阵|
|版本识别、精确/疑似重复、版本共存|部分完成|package_duplicates.py、package_versions.py、da3e759|145项完整转换回放|
|分类与整理计划|部分完成|package_classification.py、package_preflight.py、e33070c|完整报告逐项一致性|
|STRM定位、PT候选关联|部分完成|cloud_verify、package_cross|PickCode/STRM契约回归|
|断点、事务、失败恢复、回滚|部分完成|package_plan、MemoryExecutor与回归测试|新鲜重启回读|
|MP 3.3.0/3.3.2兼容|部分完成|历史离线/合成证据|统一树新鲜双宿主验收|
|管理员页面、统计、安装升级回滚|部分完成|前端与发布脚本|发布矩阵和安装演练|

## 明确排除
生产NAS联调、正式媒体库写入、115真实移动/删除/覆盖、复制整套MP识别引擎、默认读取旧NFO、自动删除本地资源。
