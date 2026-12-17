"""离线质量证据。各字段为候选值列表，缺项表示未知，不推断默认轨道。"""
import json
import re
import subprocess
from xml.etree import ElementTree

from .package_titles import _EDITIONS
from .presentation import CODEC, RESOLUTION
from .package_groups import GroupedMember

FIELDS = ("height", "source", "dynamic_range", "codec", "video_bps", "audio_codec",
          "audio", "audio_tracks", "channels", "bit_depth", "subtitles", "edition", "size_bytes")
PATTERNS = {
    "source": {"WEB-DL": r"web[ ._-]?dl", "WEBRip": r"web[ ._-]?rip",
               "BluRay": r"blu[ ._-]?ray|bdrip", "REMUX": "remux",
               "原盘": r"bdmv|bd25|bd50|bd66|bd100|原盘|complete[ ._-]blu[ ._-]?ray"},
    "dynamic_range": {"SDR": "sdr", "HDR": r"hdr(?![0-9])", "HDR10+": r"hdr10(?:\+|plus)",
                      "HDR10": r"hdr10(?!\+)", "Dolby Vision": r"dolby[ ._-]?vision|dv|dovi"},
    "audio_codec": {"AAC": "aac", "AC3": r"ac-?3|dd(?!\+)", "EAC3": r"e-?ac-?3|ddp|dd\+",
                    "DTS-HD MA": r"dts[ ._-]*hd[ ._-]*(?:ma|master[ ._-]*audio)",
                    "DTS": r"dts(?![ ._-]*hd)", "FLAC": "flac", "TrueHD": r"true[ ._-]?hd", "Atmos": "atmos"},
    "audio": {"国语": "国语|国粤|普通话|mandarin|cmn", "粤语": "粤语|国粤|cantonese|yue",
              "原声": "原声|原音|original audio", "多音轨": r"多音轨|双音轨|dual[ ._-]audio|multi[ ._-]audio"},
    "subtitles": {"简体": r"chs|zh-hans|简体|简中|简繁|简英", "繁体": "cht|zh-hant|繁体|繁中|简繁|繁英",
                  "双语": "双语|中英|简英|繁英|bilingual"},
    "edition": _EDITIONS,
}


def add(out: dict, key: str, *values) -> None:
    for value in values:
        if value is not None and value not in out.setdefault(key, []):
            out[key].append(value)


def integer(value) -> int | None:
    if re.fullmatch(r"[1-9][0-9]{0,15}", str(value)):
        return int(value)
    return None


def hints(text: str) -> dict:
    out = {}
    text = re.sub(r"(?i)(?<![a-z0-9])e-ac-?3", "EAC3", text)
    for key, patterns in PATTERNS.items():
        for label, pattern in patterns.items():
            if re.search(r"(?<![a-z0-9])(?:" + pattern + r")(?![a-z])", text, re.I):
                add(out, key, label)
    for count in re.findall(r"(?i)(?<![a-z0-9])([1-9]\d?)[ _-]*audio(?![a-z0-9])", text):
        add(out, "audio_tracks", int(count))
    for depth in re.findall(r"(?i)(?<![a-z0-9])(8|10|12)[ _-]*bit(?![a-z0-9])", text):
        add(out, "bit_depth", int(depth))
    for layout in re.findall(r"(?i)(?<!\d)([1257]\.[01](?:\.[24])?)(?:ch)?(?![a-z0-9])", text):
        add(out, "channels", layout)
    for match in RESOLUTION.finditer(text):
        token = match.group().lower()
        add(out, "height", int(token[:-1]) * (540 if token.endswith("k") else 1))
    for height in re.findall(r"(?i)(?<![a-z0-9])([1-9]\d{3,4})p(?![a-z0-9])", text):
        add(out, "height", int(height))
    for match in CODEC.finditer(text):
        token = match.group().lower()
        add(out, "codec", "H.264" if token.endswith("264") or token == "avc" else
            "H.265" if token.endswith("265") or token == "hevc" else token.upper())
    for rate, unit in re.findall(r"(?i)(?<!\d)(\d{1,6}(?:\.\d{1,3})?)\s*([km])bps", text):
        add(out, "video_bps", integer(round(float(rate) * (1000 if unit.lower() == "k" else 1000000))))
    for k in re.findall(r"(?i)(?<![a-z0-9])([1-9]\d?)k(?![a-z0-9])", text):
        if int(k) > 8:
            add(out, "height", int(k) * 540)
    if "REMUX" in out.get("source", []) or "原盘" in out.get("source", []):
        out["source"] = [s for s in out["source"] if s != "BluRay"]
    return out


def streams(rows: list[dict], *, metadata: bool = False) -> dict:
    out = {}
    count = 0
    for row in rows:
        kind = row.get("codec_type")
        tags = row.get("tags") or {}
        title = str(tags.get("title", "")) if metadata else ""
        language = str(tags.get("language", "")).lower()
        codec = str(row.get("codec_name", ""))
        if kind == "video" and not row.get("disposition", {}).get("attached_pic"):
            depth = integer(row.get("bits_per_raw_sample"))
            pixel = str(row.get("pix_fmt", ""))
            match = re.fullmatch(r"yuv(?:420|422|444)p(?:(10|12)(?:le|be))?", pixel)
            add(out, "bit_depth", depth or (int(match[1] or 8) if match else None))
            add(out, "height", integer(row.get("height")))
            add(out, "video_bps", integer(row.get("bit_rate")))
            add(out, "codec", *hints(codec).get("codec", []))
            side = " ".join(str(s.get("side_data_type", "")) for s in row.get("side_data_list", []))
            ranges = hints(side + " " + str(row.get("hdrtype", ""))).get("dynamic_range", [])
            if "Mastering display metadata" in side and row.get("color_transfer") == "smpte2084" and not ranges:
                ranges = ["HDR10"]
            if "2094-40" in side:
                add(out, "dynamic_range", "HDR10+")
            elif not ranges and row.get("color_transfer") == "smpte2084":
                add(out, "dynamic_range", "PQ")
            elif row.get("color_transfer") == "bt709":
                add(out, "dynamic_range", "SDR")
            add(out, "dynamic_range", *ranges)
        elif kind in ("audio", "subtitle"):
            key = "audio" if kind == "audio" else "subtitles"
            if kind == "audio":
                count += 1
                layout = str(row.get("channel_layout", "")).split("(")[0]
                layout = {"stereo": "2.0", "mono": "1.0"}.get(layout, layout)
                if re.fullmatch(r"[1-9]\.[01](?:\.[24])?", layout):
                    add(out, "channels", layout)
                elif integer(row.get("channels")):
                    add(out, "channels", str(row["channels"]) + "ch")
                labels = hints(f"{codec} {row.get('profile', '')} {title}")
                codecs = labels.get("audio_codec", [])
                if "DTS-HD MA" in codecs and "DTS" in codecs:
                    codecs.remove("DTS")
                add(out, "audio_codec", *codecs)
            labels = hints(language + " " + title).get(key, [])
            add(out, key, *labels)
            if not labels and re.fullmatch(r"[a-z]{2,3}", language) and language != "und":
                add(out, key, language)
    if count:
        add(out, "audio_tracks", count)
        if count > 1:
            add(out, "audio", "多音轨")
    return out


def nfo_quality(root: ElementTree.Element) -> dict:
    rows = []
    for track in root.findall("./fileinfo/streamdetails/*"):
        if track.tag in ("video", "audio", "subtitle"):
            rows.append(dict(codec_type=track.tag, height=track.findtext("height"),
                             codec_name=track.findtext("codec"), bit_rate=track.findtext("bitrate"),
                             hdrtype=track.findtext("hdrtype"), channels=track.findtext("channels"),
                             bits_per_raw_sample=track.findtext("bitdepth"), profile=track.findtext("profile"),
                             tags=dict(language=track.findtext("language") or "", title=track.findtext("title"))))
    out = streams(rows, metadata=True)
    edition = root.findtext("edition") or ""
    add(out, "edition", *hints(edition).get("edition", []))
    if re.search(r"director['’]?s[ ._-]cut|导演剪辑版|导演版", edition, re.I):
        add(out, "edition", "director")
    if "加长版" in edition:
        add(out, "edition", "extended")
    return out


def probe_sample(sample: bytes) -> dict:
    """仅供本地合成样本测试。限制输入为管道，不接收路径、URL 或管理员请求。"""
    if not isinstance(sample, bytes) or not 0 < len(sample) <= 16 * 1024**2:
        raise ValueError("样本无效")
    result = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "pipe",
                             "-format_whitelist", "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2",
                             "-show_streams", "-of", "json", "pipe:0"], input=sample,
                            capture_output=True, timeout=10, check=True)
    data = streams(json.loads(result.stdout)["streams"])
    add(data, "size_bytes", len(sample))
    return data


def analyze(group: GroupedMember, size: int | None, external: list, xml: str | None,
            mp: dict, measured: dict | None = None, *, directory: str = "") -> dict:
    filename = hints(group.assignment.member.name)
    version = group.movie_version_hint
    if version:
        add(filename, "edition", *version.cuts, *version.transfers)
    metadata = json.loads(ElementTree.fromstring(xml).findtext("quality") or "{}") if xml else {}
    sources = dict(filename=filename, directory=hints(directory), mp_path=mp, nfo=metadata, ffprobe=measured or {},
                   index={} if size is None else {"size_bytes": [size]})
    values, conflicts = {}, []
    for field in FIELDS:
        for source in sources.values():
            add(values, field, *source.get(field, []))
        options = values.get(field, [])
        if field in ("audio", "subtitles", "audio_codec", "channels", "edition"):
            continue
        if field == "dynamic_range" and "SDR" not in options:
            continue
        if len(options) > 1:
            conflicts.append(field)
    for field in ("audio", "subtitles", "audio_codec", "channels", "edition"):
        # 多轨可以并存，仅在两组陈述无交集时提示复核。
        sets = [set(src[field]) - {"多音轨"} for src in sources.values() if field in src]
        if any(a and b and a.isdisjoint(b) for i, a in enumerate(sets) for b in sets[:i]):
            conflicts.append(field)
    return dict(sources=sources, external_subtitles=external, conflicts=conflicts,
                unknown=[key for key in FIELDS if key not in values])
