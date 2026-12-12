"""只读当前 Codex 会话的最近额度事件。退出码 75 表示需暂停，2 表示未知。"""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import time
from zoneinfo import ZoneInfo


def latest():
    thread = os.environ.get("CODEX_THREAD_ID", "")
    if not re.fullmatch(r"[a-f0-9-]{36}", thread):
        return None
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    files = list((home / "sessions").rglob(f"*-{thread}.jsonl"))
    if len(files) != 1:
        return None
    with files[0].open("rb") as stream:
        stream.seek(max(0, files[0].stat().st_size - 4 * 1024**2))
        for line in reversed(stream.readlines()):
            if b'"rate_limits"' not in line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            data = item.get("payload", {})
            if item.get("type") == "event_msg" and data.get("type") == "token_count" and data.get("rate_limits"):
                return item["timestamp"], data["rate_limits"]


def check(sample, now):
    if not sample:
        return 2
    stamp, limits = sample
    age = now - datetime.fromisoformat(stamp).timestamp()
    unknown = not 0 <= age <= 300
    wait_until = 0
    for key in ("primary", "secondary"):
        window = limits.get(key)
        if not window or window.get("resets_at", 0) <= now:
            unknown = True
            continue
        remaining = 100 - window["used_percent"]
        reset = window["resets_at"]
        print(key, f"{remaining:g}%", datetime.fromtimestamp(reset, ZoneInfo("Asia/Shanghai")).isoformat())
        if remaining <= 2:
            wait_until = max(wait_until, reset)
    if wait_until:
        print("pause_until", wait_until)
        return 75
    return 2 if unknown else 0


if __name__ == "__main__":
    try:
        sys.exit(check(latest(), time.time()))
    except (OSError, KeyError, ValueError, TypeError):
        sys.exit(2)
