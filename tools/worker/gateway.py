"""只向本地 CPA 提交。记录网关可见的结果，不能据此推断上游账号。"""
import hashlib
import json
from pathlib import Path
import re
import time

import channel
from fixture_exec import restrict

CPA = Path.home() / "pt115-cpa"
ENDPOINT = "http://127.0.0.1:8317/v1"
MODEL = "gpt-6.3-astra"


def route_and_key():
    key = channel.private(CPA / "secrets/client")
    if len(key) < 24 or not key.isascii() or not key.isprintable():
        raise channel.Halt("auth")
    subject = hashlib.sha256((ENDPOINT + "\n" + key).encode()).hexdigest()
    return channel.Route("cpa", MODEL, subject), key


def setup(job, route, result):
    actual, key = route_and_key()
    if actual != route:
        raise channel.Halt("route")
    home = job / (result.stem + "-home")
    (home / ".codex").mkdir(mode=0o700, parents=True)
    env = channel.environment(home)
    env["CPA_API_KEY"] = key
    settings = dict(name="cpa", base_url=ENDPOINT, env_key="CPA_API_KEY", wire_api="responses",
                    requires_openai_auth=False, request_max_retries=0, stream_max_retries=0,
                    supports_websockets=False)
    args = channel.command(route, result)
    args[1:1] = [value for k, v in settings.items()
                 for value in ("-c", f"model_providers.cpa.{k}={json.dumps(v)}")]
    args[1:1] = ["-c", 'shell_environment_policy.exclude=["CPA_API_KEY"]']
    return args, env


def restrict_client():
    restrict(8317)


def position():
    st = (CPA / "logs/main.log").stat()
    return st.st_ino, st.st_size


def observe(start, audit):
    """单条 POST 可按时间窗关联。并行请求无法可靠归属，绝不据此跨账号调度。"""
    logfile = CPA / "logs/main.log"
    for _ in range(8):
        inode, end = position()
        if inode != start[0] or end < start[1] or end - start[1] > 4_000_000:
            raise channel.Halt("audit_gap")
        with logfile.open("rb") as f:
            f.seek(start[1])
            rows = f.read(4_000_000).decode(errors="replace").splitlines()
        posts = [x for x in rows if re.search(r'POST\s+"/v1/responses"', x)]
        if posts:
            break
        time.sleep(0.25)
    audit["window_posts"] = len(posts)
    if not posts:
        return None
    ids = set()
    for x in posts:
        match = re.search(r'\] \[([a-f0-9]{8})\]', x)
        if match:
            ids.add(match[1])
    audit["window_ids"] = sorted(ids)[:64]
    if len(posts) == len(ids) == 1:
        audit["window_id"] = next(iter(ids))
    errors = [x for x in rows if "upstream execution failed" in x and x[23:31] in ids]
    if not errors:
        return None
    joined = "\n".join(errors)
    delays = [int(n) for n in re.findall(r'(?i)retry-after"\s*:\s*"?(\d{1,10})', joined)]
    delays.extend((int(n)+999)//1000 for n in re.findall(r'(?i)retry-after-ms"\s*:\s*"?(\d{1,13})', joined))
    codes = re.findall(r'\] (\d{3}) \|', joined)
    audit["window_errors"] = codes
    kind = channel.failure(" ".join(codes) + (" overloaded" if "server_is_overloaded" in joined else ""))
    return channel.Halt(kind.reason, max(delays, default=0))


class Retryable(channel.Halt):
    """仅在工具执行前、请求唯一、上游明确拒绝时允许退避重试。"""


def outcome(start, log, errors, result, code, audit):
    issue = observe(start, audit)
    try:
        answer = channel.outcome(log, errors, result, code, audit)
    except channel.Halt as exc:
        if issue and issue.reason in ("overload", "limited") and audit.get("window_id") and code:
            log.seek(0)
            if (exc.reason in ("overload", "limited", "upstream") and
                    not any(json.loads(line).get("type") in ("item.started", "turn.completed")
                            for line in log) and (not result.exists() or not result.stat().st_size)):
                raise Retryable(issue.reason, max(issue.delay, exc.delay) or 360) from None
        if (issue and audit.get("window_id") and issue.reason in ("auth", "limited")
                and exc.reason in ("stream", "upstream", "overload")):
            # 仅唯一请求时采用网关明确的鉴权或额度分类，仍禁止原地重放。
            raise channel.Halt(issue.reason, issue.delay) from None
        if issue and issue.delay > exc.delay:
            # 工具已执行的轮次不自动重放，但必须在检查点保留最长可见退避。
            raise channel.Halt(exc.reason, issue.delay) from None
        raise
    if not audit.get("window_posts"):
        raise channel.Halt("audit_gap")
    if issue:
        raise channel.Halt("audit_gap")
    return answer
