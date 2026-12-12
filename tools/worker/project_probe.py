"""一次性项目 API 首次验收。只接受 systemd 凭据及单次授权，绝不导入 Codex 登录。"""
import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import time
from uuid import uuid4

from channel import private

HOST = "api.openai.com"
MODEL = "gpt-5.4-mini"
BODY = dict(model=MODEL, input="Reply with exactly PT115_OK", max_output_tokens=64,
            stream=True, store=False, reasoning={"effort": "none"})


def consume(lines, report):
    completed = False
    output = []
    for line in lines:
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            break
        item = json.loads(data)
        kind = item["type"]
        if kind in ("response.incomplete", "response.failed", "error"):
            report["failure"] = kind
            raise ValueError()
        if completed:
            raise ValueError()
        if kind == "response.output_text.delta":
            output.append(item["delta"])
        if kind == "response.completed":
            response = item["response"]
            if response["status"] != "completed" or not re.fullmatch(
                    r"gpt-5\.4-mini(?:-\d{4}-\d{2}-\d{2})?", response["model"]):
                raise ValueError()
            usage = response["usage"]
            for field in ("input_tokens", "output_tokens"):
                if type(usage[field]) is not int or usage[field] < 0:
                    raise ValueError()
                report[field] = usage[field]
            report["model"] = response["model"]
            completed = True
    if not completed or "".join(output).strip() != "PT115_OK":
        raise ValueError()


def restrict_tcp():
    # Debian amd64 Landlock ABI >= 4。仅限制本进程，允许 TCP 443 连接，禁止 TCP 绑定。
    libc = ctypes.CDLL(None, use_errno=True)
    rules = (ctypes.c_uint64 * 2)(0, 3)
    allow = (ctypes.c_uint64 * 2)(2, 443)
    fd = libc.syscall(444, ctypes.byref(rules), ctypes.sizeof(rules), 0)
    if (fd < 0 or libc.syscall(445, fd, 2, ctypes.byref(allow), 0) != 0
            or libc.prctl(38, 1, 0, 0, 0) != 0 or libc.syscall(446, fd, 0) != 0):
        raise OSError()
    os.close(fd)


def main():
    os.umask(0o077)
    cwd = Path.cwd()
    if cwd.stat().st_mode & 0o077 or cwd.stat().st_uid != os.getuid():
        raise ValueError()
    secret = private(Path(os.environ["CREDENTIALS_DIRECTORY"]) / "probe-key")
    approval = json.loads(private(cwd / "approval.json"))
    if (not secret.isascii() or not secret.isprintable() or not secret.startswith("sk-")
            or approval["key_sha256"] != hashlib.sha256(secret.encode()).hexdigest()
            or approval["model"] != MODEL or approval["host"] != HOST
            or approval["scope"] != "one-responses-request"
            or not time.time() < approval["expires"] < time.time() + 3600):
        raise ValueError()
    restrict_tcp()
    # 每个私有目录只允许一次，包括连接失败和进程意外退出。
    report = dict(client_id=str(uuid4()), host=HOST, model=MODEL, start=int(time.time()), ok=False)
    with (cwd / "attempt.jsonl").open("x") as out:
        print(json.dumps(report), file=out, flush=True)
        os.fsync(out.fileno())
        conn = http.client.HTTPSConnection(HOST, timeout=30, context=ssl.create_default_context())
        try:
            conn.request("POST", "/v1/responses", json.dumps(BODY), {
                "Authorization": "Bearer " + secret, "Content-Type": "application/json",
                "X-Client-Request-Id": report["client_id"]})
            response = conn.getresponse()
            report["status"] = response.status
            for key in ("x-request-id", "retry-after", "retry-after-ms"):
                value = response.getheader(key)
                if value and re.fullmatch(r"[a-zA-Z0-9_, :.-]{1,120}", value):
                    report[key] = value
            if (response.status != 200 or "x-request-id" not in report
                    or response.headers.get_content_type() != "text/event-stream"):
                raise ValueError()
            consume(response, report)
            report["ok"] = True
        finally:
            conn.close()
            print(json.dumps(report), file=out, flush=True)
            os.fsync(out.fileno())


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("验收已停止。请检查授权与私有请求记录，不自动重试。") from None
