"""只通过本地 stdio 查询 Codex 额度，不记录账户信息。"""
import json
from pathlib import Path
import subprocess
import time
import sys

CODEX = str(Path.home() / ".local/bin/codex")


def metadata(path, field):
    # 只提取指定的非密钥字段，不解析令牌。
    pattern = '"' + field + '"[[:space:]]*:[[:space:]]*("[^"]+"|true|false)'
    line, = subprocess.check_output(["/usr/bin/grep", "-oE", pattern, str(path)],
                                    stderr=subprocess.DEVNULL, timeout=3).splitlines()
    return json.loads(line.split(b":", 1)[1])


def verify(account, data):
    home = Path.home()
    auth = home / ".codex/auth.json"
    # 只关联原生登录身份，不用 CPA 的启用数量判定额度是否有效。
    subject = metadata(auth, "account_id")
    def matches(f):
        try:
            return (metadata(f, "type") == "codex" and metadata(f, "account_id") == subject
                    and metadata(f, "email").casefold() == account["email"].casefold())
        except (ValueError, subprocess.SubprocessError):
            return False
    active, = [f for f in (home / "pt115-cpa/data/auth").glob("*.json") if matches(f)]
    if not (metadata(auth, "auth_mode") == "chatgpt"
            and metadata(active, "type") == "codex"
            and metadata(active, "plan_type") == "team"
            and metadata(active, "account_id") == metadata(auth, "account_id")
            and account["type"] == "chatgpt" and account["email"]
            and account["email"].casefold() == metadata(active, "email").casefold()
            and account["planType"] in ("team", "business")
            and data["planType"] == account["planType"]
            and data["limitId"] == "codex"
            and [data[k]["windowDurationMins"] for k in ("primary", "secondary")] == [300, 10080]):
        raise ValueError("unverified subject or quota")


def windows(verified=False):
    with subprocess.Popen([CODEX, "-c", 'model_provider="openai"', "app-server", "--listen", "stdio://"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True) as proc:
        def request(method, params, number=None):
            obj = dict(method=method, params=params)
            if number is not None:
                obj["id"] = number
            print(json.dumps(obj), file=proc.stdin, flush=True)
            if number is not None:
                for line in proc.stdout:
                    reply = json.loads(line)
                    if reply.get("id") == number:
                        return reply["result"]
                raise RuntimeError("no response")
        try:
            request("initialize", {"clientInfo": {"name": "pt115", "version": "1.0"}}, 1)
            request("initialized", {})
            data = request("account/rateLimits/read", {}, 2)["rateLimits"]
            if verified:
                account = request("account/read", {"refreshToken": False}, 3)["account"]
                verify(account, data)
            return [(data[k]["usedPercent"], data[k]["resetsAt"]) for k in ("primary", "secondary")]
        finally:
            proc.terminate()


def pause_until(values, now):
    if len(values) != 2 or any(not 0 <= used <= 100 or reset <= now for used, reset in values):
        raise ValueError("invalid limits")
    return max((reset for used, reset in values if used >= 98), default=0)


if __name__ == "__main__":
    values = windows("--verified" in sys.argv)
    print(json.dumps(values) if "--json" in sys.argv else (values, pause_until(values, time.time())))
