# 测试与验收

当前全项目命令：
```bash
python3 -m unittest discover -s tests -q
PYTHONPATH=tests python3 -m unittest tests.test_package_cross tests.test_package_preflight tests.test_package_preflight_eligibility -q
```
当前证据：180 passed、3 skipped。Skipped为旧schema-7迁移矩阵测试，不能作为新鲜双宿主通过。

验收门槛：业务源代码必须在目标分支，专项测试和全回归通过，MP3.3.0/3.3.2均有本轮截图、页面断言、重启回读，候选包重新计算SHA256。
