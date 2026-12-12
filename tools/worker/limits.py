"""只通过本地 stdio 查询 Codex 额度，不记录账户信息。"""
import json
from pathlib import Path
import subprocess
import time
import sys

CODEX = str(Path.home() / ".local/bin/codex")


def windows():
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
            return [(data[k]["usedPercent"], data[k]["resetsAt"]) for k in ("primary", "secondary")]
        finally:
            proc.terminate()


def pause_until(values, now):
    if len(values) != 2 or any(not 0 <= used <= 100 or reset <= now for used, reset in values):
        raise ValueError("invalid limits")
    return max((reset for used, reset in values if used >= 98), default=0)


if __name__ == "__main__":
    values = windows()
    print(json.dumps(values) if "--json" in sys.argv else (values, pause_until(values, time.time())))
