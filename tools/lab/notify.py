"""专用 Telegram 私聊。仅发送固定文案，不接受远程命令。"""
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
STAGES = dict(worker="VPS 后台开发", contract="G1 双宿主合同及迁移", matrix="历史版本升级", quota="开发额度",
              setup="初始化", python="Python 回归", bundle="候选打包", baseline="隔离基线",
              dependencies="测试依赖", live="真实网页", browser="浏览器回归", recovery="恢复演练",
              database="数据库检查", logs="日志检查", complete="全部回归")
EVENTS = dict(alert="后台任务异常，请检查任务状态", drill="后台异常提醒演练，服务正常", done="后台任务完成，结果已保存", working="后台任务开始", pause="剩余额度达到暂停线，已保存进度", resume="额度已恢复，继续开发",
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


def main(args):
    os.umask(0o077)
    if args == ["pair"]:
        return pair()
    event, stage = args
    if not CONFIG.exists():
        print("Telegram 未配对", file=sys.stderr)
        return 2
    info = CONFIG.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError()
    send(**json.loads(CONFIG.read_text()), event=event, stage=stage)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:
        sys.exit("Telegram 配对或发送失败，请检查网络、专用机器人、配对码及配置权限。")
