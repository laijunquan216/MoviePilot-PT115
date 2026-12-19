"""VPS 等价通用测试配置夹具（多分类目录 + P1~P12 优先级规则组）。

仅用于离线单测与双宿主验收，不含任何正式 NAS 路径、私人片单或凭据。
"""
from __future__ import annotations

import re

# 通用多分类目录映射（等价于 MP 常见二级分类配置）
VPS_EQUIVALENT_CATEGORIES = {
    "movie": {
        "cn_movie": "电影/华语电影",
        "foreign_movie": "电影/外语电影",
        "animated_movie": "电影/动画电影",
        "documentary": "纪录片",
    },
    "tv": {
        "cn_tv": "电视剧/国产剧",
        "west_tv": "电视剧/欧美剧",
        "asia_tv": "电视剧/日韩剧",
        "anime": "动漫",
        "documentary": "纪录片",
    },
}

# 等价于 MP 优先级规则组（P1~P12）：排除蓝光原盘与杜比视界，按 中字 + 分辨率 + 来源 + 编码 阶梯排序
VPS_EQUIVALENT_RULE_GROUPS = [
    {
        "name": "通用影视洗版规则组",
        "media_type": "",
        "category": "",
        "exclude": [
            r"(?i)\b(?:bdmv|bd25|bd50|bd66|bd100|iso)\b|原盘",
            r"(?i)\b(?:dv|dovi)\b|dolby[ ._-]?vision|杜比视界",
        ],
        "tiers": [
            {"rank": 1, "label": "P1", "desc": "2160p + 中字 + REMUX", "require": [r"2160p|4k", r"中字|chs|cht|简繁|中英", r"remux"]},
            {"rank": 2, "label": "P2", "desc": "2160p + 中字 + BluRay + HEVC", "require": [r"2160p|4k", r"中字|chs|cht|简繁|中英", r"blu[ ._-]?ray", r"hevc|h\.?265|x265"]},
            {"rank": 3, "label": "P3", "desc": "2160p + 中字 + WEB-DL + HEVC", "require": [r"2160p|4k", r"中字|chs|cht|简繁|中英", r"web[ ._-]?dl", r"hevc|h\.?265|x265"]},
            {"rank": 4, "label": "P4", "desc": "2160p + 中字 + 其他编码", "require": [r"2160p|4k", r"中字|chs|cht|简繁|中英"]},
            {"rank": 5, "label": "P5", "desc": "1080p + 中字 + REMUX", "require": [r"1080p", r"中字|chs|cht|简繁|中英", r"remux"]},
            {"rank": 6, "label": "P6", "desc": "1080p + 中字 + BluRay + HEVC", "require": [r"1080p", r"中字|chs|cht|简繁|中英", r"blu[ ._-]?ray", r"hevc|h\.?265|x265"]},
            {"rank": 7, "label": "P7", "desc": "1080p + 中字 + WEB-DL + HEVC", "require": [r"1080p", r"中字|chs|cht|简繁|中英", r"web[ ._-]?dl", r"hevc|h\.?265|x265"]},
            {"rank": 8, "label": "P8", "desc": "1080p + 中字 + H.264/其他", "require": [r"1080p", r"中字|chs|cht|简繁|中英"]},
            {"rank": 9, "label": "P9", "desc": "2160p + 无中字 + BluRay/REMUX", "require": [r"2160p|4k", r"blu[ ._-]?ray|remux"]},
            {"rank": 10, "label": "P10", "desc": "2160p + 无中字 + WEB-DL", "require": [r"2160p|4k", r"web[ ._-]?dl"]},
            {"rank": 11, "label": "P11", "desc": "1080p + 无中字 + BluRay/REMUX", "require": [r"1080p", r"blu[ ._-]?ray|remux"]},
            {"rank": 12, "label": "P12", "desc": "1080p + 无中字 + WEB-DL", "require": [r"1080p", r"web[ ._-]?dl"]},
        ],
    },
    {
        "name": "轻量1080p优先规则组",
        "media_type": "",
        "category": "",
        "exclude": [
            r"(?i)\b(?:bdmv|iso)\b|原盘",
        ],
        "tiers": [
            {"rank": 1, "label": "P1", "desc": "1080p + 中字 + HEVC", "require": [r"1080p", r"中字|chs|cht|简繁|中英", r"hevc|h\.?265|x265"]},
            {"rank": 2, "label": "P2", "desc": "1080p + 中字", "require": [r"1080p", r"中字|chs|cht|简繁|中英"]},
        ],
    },
]

VPS_EQUIVALENT_CORE_CONFIG = {
    "u115_storage": "u115-test",
    "u115_library_roots": ["/测试媒体库/电影", "/测试媒体库/电视剧"],
    "u115_package_roots": ["/测试待处理/大包01"],
    "local_strm_root": "/tmp/pt115-test-strm",
    "u115_staging_root": "/测试暂存/洗版旧文件",
    "priority_rule_group": "通用影视洗版规则组",
    "strm_helper_origin": "http://127.0.0.1:3000",
    "strm_url_format": "pickcode",
    "real_115_write_enabled": False,
}


def evaluate_fixture_rule_group(title: str, group_name: str = "通用影视洗版规则组") -> dict | None:
    """按 MP FilterModule 同口径求值：pri_order = 100 - (rank - 1)，排除项优先拒绝。"""
    group = next((g for g in VPS_EQUIVALENT_RULE_GROUPS if g["name"] == group_name), None)
    if group is None:
        return None
    for pattern in group["exclude"]:
        if re.search(pattern, title, re.IGNORECASE):
            return None
    for tier in group["tiers"]:
        if all(re.search(req, title, re.IGNORECASE) for req in tier["require"]):
            rank = tier["rank"]
            return {
                "rule_group": group_name,
                "rank": rank,
                "label": tier["label"],
                "pri_order": 100 - (rank - 1),
                "desc": tier["desc"],
            }
    return None
