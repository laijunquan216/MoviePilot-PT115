# Antigravity CLI 快速接手

```bash
cd /home/codexdev/mp-dev/pt115-workspace/MoviePilot-PT115
pwd
git branch --show-current
git rev-parse HEAD
git status --short --branch
git worktree list
cat runtime/project-state.json
tail -50 runtime/worker/blocked.jsonl
python3 -m unittest discover -s tests -q
```

创建业务任务时使用目标仓库或明确可合并副本，并记录task_id、绝对路径、分支、起始HEAD、输入、输出和验收标准。业务完成必须有`plugins.v3/pt115orchestrator/`源代码修改、专项测试、全回归和Git提交。

检查Worker：
```bash
runuser -u codexdev -- env XDG_RUNTIME_DIR=/run/user/1002 systemctl --user status pt115-worker.service --no-pager
find runtime/worker -name state.json -print
```

候选包与校验：
```bash
find runtime/deliveries -maxdepth 1 -type f -print
sha256sum runtime/deliveries/<包名>.zip
```

不得输出或提交密钥、Cookie、OAuth、Token或认证文件内容。
