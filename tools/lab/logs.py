"""仅输出实验室日志计数，不转存日志正文。"""
import sys
from collections import Counter
from pathlib import Path

counts = Counter()
with Path(sys.argv[1]).open(errors="replace") as stream:
    for line in stream:
        if "Traceback (most recent call last)" in line:
            counts["traceback"] += 1
        if "【ERROR】" in line or "【CRITICAL】" in line:
            if "tmdbapi.py" in line and "无法连接TheMovieDb" in line:
                counts["offline_tmdb"] += 1
            elif "pt115" in line.lower():
                counts["plugin"] += 1
            else:
                counts["other"] += 1
print(dict(counts))
if counts["plugin"] or counts["traceback"]:
    sys.exit(1)
