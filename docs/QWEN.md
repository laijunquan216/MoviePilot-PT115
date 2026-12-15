# G6 资源包审查与测试建议

在控制仓根目录运行。工具读取隔离任务 1797112306143939212-g6auto 的 HEAD 与第一父提交之间的指定差异，忽略未提交内容。只允许 package_*.py 及 test_package_*.py 对应模块。仅支持本机回环地址，使用已确认指向 Qwen 的 SSH 转发端口，示例为 18080。

```bash
files=(plugins.v3/pt115orchestrator/package_{compare,plan}.py tests/test_package_{library,plan}.py)
python3 -IB tools/worker/qwen.py "${files[@]}"
python3 -IB tools/worker/qwen.py --port 18080 --check
python3 -IB tools/worker/qwen.py --port 18080 --send "${files[@]}"
```

第一条 Python 命令离线预览。敏感字段检查仅能识别常见模式，发送前核对差异及提交，确保只含可共享源码与合成样本。第二条仅查询模型别名，不能验证服务器身份。第三条合并请求审查和测试建议，提示每项最多两条，解析上限三条。每次最多 16,000 字节差异，输出上限 768 tokens。单槽串行，失败不重试，不调用 GPT。

同一提交和请求复用 runtime/qwen 下的报告。cached 为 true 时 usage 和 seconds 来自首次生成。报告仅作参考，核对行号并在隔离环境独立复现。不会执行模型输出、启动开发队列或修改插件。测试命令为 `python3 -B -m unittest discover -s tests -p test_qwen.py`。

## 调用和故障处理

由 GPT 主代理直接调用本工具并复核结论。远端 Qwen 单槽串行处理差异和测试建议，或对选定的 unittest 错误片段做初审。主代理负责运行测试、决定修改和验收。工具和隧道独立于 CPA 及后台开发队列。失败时工具返回非零，调用方单独记录 Qwen 不可用。不会把请求改发到 GPT。

本机用户服务 pt115-qwen-tunnel.service 仅将 127.0.0.1:18080 转发到远端 127.0.0.1:8080。目标、专用身份和主机公钥位于控制仓 runtime/qwen-ssh，禁止提交。首次使用先独立核实主机指纹并配置受限公钥。用户服务每 20 秒保活，连续 3 次无响应断开，退出 30 秒后重连。使用 systemctl --user status pt115-qwen-tunnel 查看状态。端口被其他进程占用时先排除冲突。无鉴权回环服务对本机其他用户可见。

日志模式只接收选定的脱敏离线测试片段，通过标准输入读取最多 64 KiB，仅向模型提供测试名、资源包栈帧和异常类型。使用 --log 预览，核实内容后用 --log --send 发送同一片段。报告的提交号记录调用时的 G6 HEAD，需核对测试来源。不要输入宿主、生产或认证日志。

## G6/G7 后台分工

GPT 主控在新一轮开发前最多请求一次 Qwen。仅处理固定隔离副本，使用回环隧道、串行锁和按提交与请求内容计算的缓存。单次子进程限时 45 秒。Qwen 不可用时记录 qwen_unavailable，GPT 按原任务继续工作。没有合格输入时跳过。

- 常规模式用 `--assist` 合并差异审查、合成测试设计、单行断言草稿、重复逻辑提取建议和变更说明草稿。最多检查前八个匹配的文件，逐个跳过超限或未通过过滤的差异。建议必须由 GPT 核对上下文后决定是否采纳。不要直接运行草稿，也不要将变更说明当成测试结果。
- 失败初审优先于常规模式。若控制层有待修复的测试，提取其测试名。否则在上一轮不超过 2 MB 的本地事件文件中，检查最后一条已完成的 unittest 命令。仅对退出码 1 且带 FAILED 标识的输出提取脱敏摘要。后续测试成功时不会再发送前面的失败。原始日志、命令、异常正文和完整路径不出本机。
- 查看任务目录 channel.jsonl 的 qwen_review 事件。mode 为 assist 或 triage，fields 表示实际交给 GPT 的非空字段。cached 为 true 时事件的 seconds 记为零，usage 沿用原报告，统计实际推理量时应排除。审查次数与采纳次数分别统计，不能直接换算成节省的 GPT Token。

手动复核可在上方差异命令增加 `--assist`。不加 `--send` 仍为离线预览。
