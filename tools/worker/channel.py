"""后台专用通道。仅按独立审批选择通道，无隐式回退。"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import time
import stat

from limits import CODEX

BASE = Path.home() / ".config/pt115-worker"
PROVIDER = "pt115_api"


class Halt(RuntimeError):
    def __init__(self, reason, delay=0):
        super().__init__(reason)
        self.reason = reason
        self.delay = delay


def failure(message):
    text = message.lower()
    wait = re.search(r'retry[-_ ]after(-ms)?[^0-9]{0,10}(\d+)', text)
    delay = int(wait[2][:12]) if wait else 0
    if wait and wait[1]:
        delay = (delay + 999) // 1000
    # Retry-After 的数值可能恰好等于某个 HTTP 状态码。
    text = re.sub(r'retry[-_ ]after(?:-ms)?[^0-9]{0,10}\d+', '', text)
    codes = {"auth": (401, 403), "limited": (429,), "overload": (502, 503, 504), "stream": (408,)}
    for reason, words in (
        ("model", ("not supported", "model_not_found", "unsupported model")),
        ("auth", ("unauthorized", "forbidden", "authentication", "missing environment variable",
                  "invalid_api_key", "invalid api key")),
        ("limited", ("rate_limit", "rate limit", "quota", "usage limit", "usage_limit",
                     "usage cap", "out of credits", "credit balance", "too many requests")),
        ("overload", ("overloaded", "at capacity", "over capacity")),
        ("stream", ("stream disconnected", "response.failed", "response.incomplete", "timeout", "timed out",
                    "connection reset", "connection closed", "unexpected eof", "broken pipe",
                    "connection refused", "error sending request", "stream ended", "stream error",
                    "stream closed", "deadline exceeded")),
    ):
        if (any(word in text for word in words)
                or any(re.search(rf"(?<![a-z0-9]){code}(?![a-z0-9])", text) for code in codes.get(reason, ()))):
            return Halt(reason, delay)
    return Halt("upstream", delay)


def private(path):
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise Halt("permissions")
        return path.read_text().strip()
    except OSError:
        raise Halt("unapproved") from None


@dataclass(frozen=True)
class Route:
    provider: str
    model: str
    subject: str

    def stamp(self):
        return hashlib.sha256(f"{self.provider}/{self.model}/{self.subject}".encode()).hexdigest()


def approved():
    # 官方回滚必须另外批准，当前网关绑定入口和本地客户端密钥。
    try:
        route = Route(**json.loads(private(BASE / "approved.json")))
        if route.provider == "cpa":
            import gateway
            if gateway.route_and_key()[0] != route:
                raise Halt("route")
            return route
        if route.provider == PROVIDER:
            raise Halt("api_pending")
        if route.provider != "openai" or not re.fullmatch(r'[a-z0-9.-]{1,80}', route.model):
            raise Halt("route")
        auth = json.loads(private(Path.home() / ".codex/auth.json"))
        account = auth["tokens"]["account_id"]
        if (auth["auth_mode"] != "chatgpt" or not account or
                hashlib.sha256(account.encode()).hexdigest() != route.subject):
            raise Halt("subject")
        return route
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Halt("route") from None


def pin(job, route):
    path = job / "route.sha256"
    if not path.is_file() or private(path) != route.stamp():
        raise Halt("route")


def environment(home):
    return {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "TZ": "Asia/Shanghai",
            "HOME": str(home), "CODEX_HOME": str(home / ".codex")}


def command(route, result):
    return [CODEX, "-c", f'model_provider="{route.provider}"', "-c", f'model="{route.model}"',
            "-c", 'approval_policy="never"', "-c", 'approvals_reviewer="auto_review"',
            "exec", "--ignore-user-config", "--strict-config", "--sandbox", "workspace-write",
            "--ephemeral", "--json", "-o", str(result), "-"]


def fixture(home, port, result):
    """仅供离线协议替身，强制回环和无价值的固定测试凭据。"""
    if type(port) is not int or not 1024 <= port <= 65535 or port == 8317:
        raise Halt("route")
    env = environment(home)
    env["PT115_FIXTURE_KEY"] = "local-protocol-fixture"
    route = Route(PROVIDER, "pt115-fixture", "fixture")
    settings = {'name': PROVIDER, 'base_url': f'http://127.0.0.1:{port}/v1',
                'env_key': 'PT115_FIXTURE_KEY', 'wire_api': 'responses',
                'requires_openai_auth': False, 'request_max_retries': 0, 'stream_max_retries': 0}
    args = command(route, result)
    opts = [arg for key, value in settings.items()
            for arg in ("-c", f'model_providers.{PROVIDER}.{key}={json.dumps(value)}')]
    return args[:1] + opts + args[1:], env


def outcome(events, errors, result, code, audit):
    usage = None
    problem = None
    for raw in events:
        try:
            event = json.loads(raw)
        except ValueError:
            raise Halt("stream") from None
        kind = event.get("type")
        if kind == "thread.started" and re.fullmatch(r"[a-f0-9-]{36}", str(event.get("thread_id"))):
            audit["thread"] = event["thread_id"]
        if kind in ("error", "turn.failed", "response.incomplete", "response.failed"):
            current = failure(json.dumps(event, ensure_ascii=False))
            priority = {"model": 4, "auth": 4, "limited": 3, "overload": 2, "stream": 1}
            if problem is None or (priority.get(current.reason, 0), current.delay) > (
                    priority.get(problem.reason, 0), problem.delay):
                problem = current
        if kind == "turn.completed":
            usage = event.get("usage")
    audit["exit"] = code
    if isinstance(usage, dict):
        audit["usage"] = {k: v for k, v in usage.items() if k in
                          ("input_tokens", "cached_input_tokens", "output_tokens",
                           "reasoning_output_tokens") and type(v) is int and v >= 0}
    if problem:
        raise problem
    if code:
        raise failure(errors)
    if not isinstance(usage, dict):
        raise Halt("stream")
    first = result.read_text().splitlines()[:1] if result.is_file() else []
    if first == ["PT115_DONE"]:
        return 0
    if first == ["PT115_NEXT"]:
        return -2
    raise Halt("blocked_task" if first == ["PT115_BLOCKED"] else "marker")


def record(job, audit):
    with (job / "channel.jsonl").open("a") as out:
        print(json.dumps(dict(audit, at=int(time.time()))), file=out)
