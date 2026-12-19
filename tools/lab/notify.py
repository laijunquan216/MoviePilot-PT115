"""专用 Telegram 私聊。仅发送受限阶段摘要和固定文案，不接受远程命令。"""
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request

CONFIG = Path(__file__).resolve().parents[2] / "runtime/telegram.json"
STAGES = dict(close="G5 封账与 CPA 部署", worker="VPS 后台开发", contract="G1 双宿主合同及迁移", matrix="历史版本升级", quota="开发额度",
              setup="初始化", python="Python 回归", bundle="候选打包", baseline="隔离基线",
              dependencies="测试依赖", live="真实网页", browser="浏览器回归", recovery="恢复演练",
              database="数据库检查", logs="日志检查", complete="全部回归")
EVENTS = dict(g5final="G5 已独立提交 6a1e828，181 个文件恢复比对一致，恢复仓 528 项回归通过。\n"
                      "后台通道已加锁。真实 CLI 通过本机模拟接口完成工具和文件测试，未接入付费上游。\n"
                      "需要组织批准独立 API、模型与测试金额。G6 未启动，请勿发送密钥。",
              sealed="G5 电影纠错只读比较已封存，离线 518 项通过。正式开发已暂停。\n"
                     "CPA 本地管理认证、健康检查、自动恢复和备份通过，尚无上游模型。\n"
                     "需要组织批准 API 项目、测试模型与金额。请在 Codex 查看报告，不要发送密钥。",
              alert="后台任务异常，请检查任务状态", drill="后台异常提醒演练，服务正常", done="后台任务完成，结果已保存", working="后台任务开始", pause="剩余额度达到暂停线，已保存进度", resume="额度已恢复，继续开发",
              start="回归开始", passed="通过", failed="失败，将检查原因", test="通知通道已连接",
              approval="需要你在 Codex 中确认操作权限", decision="需要你在 Codex 中确认开发方案",
              access="需要你检查实验室访问权限", blocked="需要你介入，请查看 Codex 会话")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def call(token, method, **payload):
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token):
        raise ValueError()
    request = Request(f"https://api.telegram.org/bot{token}/{method}",
                      json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=8) as response:
        data = json.load(response)
    if data.get("ok") is not True:
        raise ValueError()
    return data["result"]


def recipient(updates, code):
    for update in updates:
        msg = update.get("message", {})
        chat = msg.get("chat", {})
        if (chat.get("type") == "private" and chat.get("id") == msg.get("from", {}).get("id")
                and msg.get("text") == code and isinstance(chat.get("id"), int) and chat["id"] > 0):
            return chat["id"]


def send(token, chat, event, stage):
    text = f"PT115 · {STAGES[stage]}\n{EVENTS[event]}"
    deliver(token, chat, text)


# 仅将预定义阶段、能力及汇总数字送出。工作副本里的自由文本不进入消息。
GATES = {
    "G1": "宿主合同与迁移",
    "G2": "资源包发现与清单快照",
    "G3": "影视识别与附件归组",
    "G4": "跨包查重、版本比较与模拟计划",
    "G5": "计划复核、冲突与失效处理",
    "G6": "兼容性与压力验证",
    "G7": "现场验收（需单独授权）",
}
FEATURES = {
    "G2": [("手动发现", "手动发现"), ("封存", "冻结清单"), ("多层树", "多层目录与断点恢复")],
    "G3": [("剧集", "剧集编号核对"), ("字幕", "字幕归属"), ("外音", "外音匹配"), ("原盘", "原盘保护")],
    "G4": [("跨页", "跨页查重"), ("正式库", "正式库覆盖核对"), ("占用", "并发冲突保护"),
           ("处置入库", "逐文件模拟去向"), ("父链", "授权范围留证")],
    "G5": [("复核", "人工复核"), ("失效", "计划失效"), ("冲突", "冲突处理"), ("回滚", "事务回滚")],
    "G6": [("浏览器", "网页回归"), ("压力", "压力测试"), ("兼容", "版本兼容")],
}
HEADING = re.compile(r"^## (?:\d{4}-\d{2}-\d{2} · )?(G[1-7])(?=\s|$).*", re.M)


def report(job, event):
    path = job / "work/docs/BACKGROUND_PROGRESS.md"
    content = path.read_text() if path.is_file() else ""
    sections = list(HEADING.finditer(content))
    gate = sections[-1][1] if sections else None
    if event in ("pause", "resume", "handoff"):
        state = json.loads((job / "state.json").read_text())
        data = json.loads((job.parent / "quota.json").read_text())
        short, week = data["windows"]
        head = (job / "checkpoint").read_text()[:8]
        if not re.fullmatch("[0-9a-f]{8}", head):
            raise ValueError()
        title = {"pause": "额度暂停", "resume": "开发恢复", "handoff": "后台任务已开始"}[event]
        text = f"【PT115 {title}】\n{gate or 'G6'} 隔离开发 · 检查点 {head}\n5小时剩余 {100-short[0]:g}% · 7天剩余 {100-week[0]:g}%"
        if event == "pause":
            text += "\n额度触及 2%，已停止派发。双窗口复核通过后自动继续。预计复核 " + time.strftime("%m-%d %H:%M UTC", time.gmtime(state["retry"]))
        return event + str(state.get("retry", 0)), text
    if event == "alert":
        state = json.loads((job / "state.json").read_text())
        problem = {
            "unknown": "额度暂时无法读取，系统将自动重试。连续失败时请检查 VPS 的 Codex 登录。",
            "blocked": "任务已停止，工作副本保留。请在 Codex 查看阻塞原因后决定如何继续。",
        }.get(state["status"], "后台服务异常，请检查 VPS 用户服务及任务状态。")
        if state.get("reason") == "TimeoutError":
            problem = "单轮超过 30 分钟，已停止。请检查耗时测试并拆分任务。"
        problems = {
            "unapproved": "后台通道未获批准或凭据缺失",
            "api_pending": "后台 API 尚未验收，禁止自动改用官方订阅",
            "permissions": "认证配置文件权限不符合要求",
            "route": "通道、模型或任务绑定不匹配",
            "audit_gap": "网关日志与任务结果无法可靠核对",
            "subject": "官方认证主体发生变化",
            "auth": "认证失败", "model": "模型不受支持", "limited": "上游限额",
            "overload": "上游过载", "stream": "响应流未正常结束",
            "marker": "任务完成标记缺失", "blocked_task": "开发任务报告阻塞",
            "quota_unknown": "额度检查失败", "interrupted": "上一轮异常中断，禁止自动重放",
            "step_limit": "已到阶段轮次上限", "upstream": "模型调用失败",
        }
        reason = state.get("reason")
        if reason == "scope_mismatch" and state.get("scope_paused") and state["status"] == "paused":
            head = (job / "checkpoint").read_text()[:8]
            if not re.fullmatch("[0-9a-f]{8}", head):
                raise ValueError()
            return f"scope:{head}", (f"PT115 · G6 暂停 · {head}\nA 的额度检查已通过，但 CPA 无法保证请求只使用任务已绑定的主体。"
                                    "需确认请求主体绑定。每 5 分钟复核，主体和额度通过后自动续接。")
        problems.update(no_progress="未检测到有效代码或测试进展", checkpoint="检查点与工作副本不一致",
                        scope_mismatch="在途认证范围改变")
        if reason in problems:
            problem = problems[reason] + "。已保留工作副本并锁定，未切换认证。请核对后人工恢复。"
            if type(state.get("retry")) is int:
                problem += "最早复核时间 " + time.strftime("%m-%d %H:%M UTC", time.gmtime(state["retry"]))
            return "alert:" + reason, f"PT115 · {gate or '后台'} 需要关注\n{problem}"
        return "alert:" + state["status"], f"PT115 · {gate or '后台'} 需要关注\n{problem}"
    if not gate:
        if event == "done":
            return "done", "PT115 · 后台任务已结束，结果保存在 VPS。未自动合并或发布。"
        return None
    current = [m for m in sections if m[1] == gate]
    prior = [m for m in sections if m[1] != gate]
    source = prior[-1][1] if prior and event == "passed" else gate
    records = [m for m in sections if m[1] == source]
    titles = " ".join(m[0] for m in records)
    labels = [label for keyword, label in FEATURES.get(source, []) if keyword in titles]
    lines = [f"PT115 · {gate} {GATES[gate]}" + ("｜任务已结束" if event == "done" else "｜开发中")]
    if source != gate:
        lines.append(f"上一阶段 {source} · {GATES[source]}")
    if event == "summary" and gate == "G4" and "401 个文件" in content and "30/30" in content and "20/20" in content:
        lines.extend(["G2 · 合成目录中 401 个文件已逐项核对，覆盖暂停和恢复。",
                      "G3 · 合成样本中明确可匹配的附件 30/30 命中，20 个歧义项留待人工复核。"])
    lines.append(f"{source} 已记录 {len(records)} 个开发步骤" + ("，涉及" + "、".join(labels) + "。" if labels else "。"))
    end = next((m.start() for m in sections if m.start() > records[-1].start()), len(content))
    body = content[records[0].start():end]
    counts = re.findall(r"(?<!\d)([1-9]\d{1,5}) 项全部通过", body)
    if counts:
        lines.append(f"最近记录的一轮离线回归通过 {int(counts[-1])} 项，后续新增改动另验。")
    else:
        lines.append("尚无可汇总的整轮回归通过数。")
    if event == "done":
        lines.append("下一步 · 复核副本和验收结果，未自动合并或发布。")
    elif gate == "G4" and "逐根存储与父链" in current[-1][0]:
        lines.append("下一步 · 复核历史模拟报告能否用原始证据重算。")
    else:
        lines.append(f"当前重点 · {GATES[gate]}。")
    if job.name.endswith("-g6auto"):
        head = (job / "checkpoint").read_text()[:8]
        short, week = json.loads((job.parent / "quota.json").read_text())["windows"]
        if not re.fullmatch("[0-9a-f]{8}", head):
            raise ValueError()
        lines.append(f"检查点 {head} · 最近额度 5小时 {100-short[0]:g}% / 7天 {100-week[0]:g}%")
    lines.append("仅限隔离副本，未在 NAS 验收。无需操作。")
    return ("done" if event == "done" else gate), "\n".join(lines)


def deliver_worker(job, event, credentials):
    import fcntl
    with (job / "telegram.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        item = report(job, event)
        if not item:
            return
        key, message = item
        receipt = job / ("telegram-quota" if event in ("pause", "resume", "handoff") else "telegram-alert" if event == "alert" else "telegram-stage")
        if receipt.exists() and receipt.read_text() == key:
            return
        deliver(**credentials, text=message)
        tmp = receipt.with_suffix(".tmp")
        tmp.write_text(key)
        tmp.replace(receipt)


def deliver(token, chat, text):
    result = call(token, "sendMessage", chat_id=chat, text=text)
    if result["chat"]["id"] != chat:
        raise ValueError()


def pair():
    if not sys.stdin.isatty() or CONFIG.exists():
        raise ValueError()
    token = getpass.getpass("专用 Bot Token（隐藏输入） ")
    bot = call(token, "getMe")
    if call(token, "getWebhookInfo").get("url"):
        raise ValueError()
    code = "PT115-" + secrets.token_hex(8)
    print(f"请在两分钟内私聊 @{bot['username']} 发送 {code}", flush=True)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        chat = recipient(call(token, "getUpdates", timeout=2), code)
        if chat:
            send(token, chat, "test", "setup")
            CONFIG.parent.mkdir(mode=0o700, exist_ok=True)
            with CONFIG.open("x") as out:
                json.dump(dict(token=token, chat=chat), out)
            print("私聊已绑定，测试消息已发送。")
            return
        time.sleep(2)
    raise TimeoutError()


SECRET_PATTERN = re.compile(
    r"(?i)passkey|password|cookie=|token=|bearer\s+|ghp_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}|"
    r"BEGIN [A-Z ]*PRIVATE KEY|[0-9]{8,}:[A-Za-z0-9_-]{25,}"
)


def format_milestone(title, body):
    title = str(title).strip()
    body = str(body).strip()
    if not title or len(title) > 120 or not body or len(body) > 1800:
        raise ValueError("里程碑标题或正文长度无效")
    if SECRET_PATTERN.search(title) or SECRET_PATTERN.search(body):
        raise ValueError("里程碑通知禁止包含敏感凭据字样")
    return f"【{title}】\n{body}"


def main(args):
    os.umask(0o077)
    if args == ["pair"]:
        return pair()
    if len(args) == 3 and args[0] == "milestone":
        text = format_milestone(args[1], args[2])
        if not CONFIG.exists():
            print("Telegram 未配对", file=sys.stderr)
            return 2
        info = CONFIG.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError()
        credentials = json.loads(CONFIG.read_text())
        return deliver(**credentials, text=text)
    event, stage, *extra = args
    if event in ("working", "start") or (event in ("passed", "pause", "resume") and (stage != "worker" or not extra)):
        return
    if not CONFIG.exists():
        print("Telegram 未配对", file=sys.stderr)
        return 2
    info = CONFIG.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError()
    credentials = json.loads(CONFIG.read_text())
    if stage == "worker" and event in ("passed", "summary", "done", "alert", "pause", "resume", "handoff"):
        queue = CONFIG.parent / "worker"
        if extra:
            if len(extra) != 1 or not re.fullmatch(r"[0-9]+-[a-z0-9]+", extra[0]):
                raise ValueError()
            return deliver_worker(queue / extra[0], event, credentials)
        # 兼容正在运行、尚未传入任务 ID 的旧服务。
        jobs = list(queue.glob("*-roadmap"))
        if len(jobs) == 1:
            return deliver_worker(jobs[0], event, credentials)
    send(**credentials, event=event, stage=stage)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:
        sys.exit("Telegram 配对或发送失败，请检查网络、专用机器人、配对码及配置权限。")
