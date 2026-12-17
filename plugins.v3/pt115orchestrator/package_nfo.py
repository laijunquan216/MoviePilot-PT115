"""只接受已绑定对象的离线内容，不解析外部引用，不打开路径。"""
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import BinaryIO
from xml.etree import ElementTree as ET
import json
import re

from . import package_quality
from .package_identity import title_key

LIMIT = 256 * 1024
TAGS = {"movie": "movie", "tvshow": "tv", "episodedetails": "tv"}
FORMATS = {"year": r"[1-9][0-9]{3}", "season": r"[0-9]{1,5}", "episode": r"[0-9]{1,5}",
           "tmdbid": r"[1-9][0-9]{0,17}", "imdbid": r"tt[0-9]{7,12}"}


def fields(xml: str) -> str:
    if (not isinstance(xml, str) or len(xml) > LIMIT or len(xml.encode()) > LIMIT
            or "<!" in xml or "\x00" in xml):
        raise ValueError
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        raise ValueError from None
    namespace = root.tag.rpartition("}")[0]
    if root.tag.rpartition("}")[2] not in TAGS:
        raise ValueError
    stack = [(root, 1)]
    count = 0
    while stack:
        node, depth = stack.pop()
        ns, _, tag = node.tag.rpartition("}")
        if ns != namespace:
            raise ValueError
        node.tag = tag
        count += 1
        if depth > 24 or count > 4096:
            raise ValueError
        stack.extend((child, depth + 1) for child in node)
    clean = ET.Element(root.tag)
    genres = set()
    for child in root:
        key = child.tag
        if key == "genre":
            genre = (child.text or "").strip().lower()
            if genre in {"动画", "动漫", "animation", "纪录", "纪录片", "documentary"}:
                genres.add(genre)
            continue
        if key == "uniqueid":
            provider = child.get("type", "").strip().lower()
            if provider not in ("tmdb", "imdb"):
                continue
            key = provider + "id"
        if key not in FORMATS and key not in ("title", "originaltitle", "showtitle"):
            continue
        value = (child.text or "").strip()
        if len(child) or len(value) > 512 or re.search(r"://|[/\\]|[?&]token=", value, re.I):
            raise ValueError
        if not value:
            continue
        if key in FORMATS and not re.fullmatch(FORMATS[key], value):
            raise ValueError
        if key in ("season", "episode"):
            value = str(int(value))
        if len(clean) >= 32:
            raise ValueError
        ET.SubElement(clean, key).text = value
    for genre in sorted(genres):
        ET.SubElement(clean, "genre").text = genre
    ET.SubElement(clean, "quality").text = json.dumps(package_quality.nfo_quality(root))
    result = ET.tostring(clean, encoding="unicode")
    if len(result.encode()) > LIMIT:
        raise ValueError
    return result


def read(stream: BinaryIO, size: int) -> str:
    """调用方拥有流。拒绝短读、尾随内容和未知大小。"""
    if type(size) is not int or not 0 < size <= LIMIT:
        raise ValueError
    data = bytearray()
    while len(data) <= size:
        chunk = stream.read(size + 1 - len(data))
        if not isinstance(chunk, bytes) or len(chunk) > size + 1 - len(data):
            raise ValueError
        if not chunk:
            break
        data.extend(chunk)
    if len(data) != size:
        raise ValueError
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16")
    else:
        encoding = "utf-8-sig"
        declared = re.match(rb"""\s*<\?xml\s+[^?]*encoding\s*=\s*["']([a-z0-9_-]+)["']""", data, re.I)
        if declared:
            name = declared[1].decode("ascii").lower()
            if name in {"gbk", "gb18030", "gb2312", "big5"}:
                encoding = name
            elif name not in {"utf8", "utf-8"}:
                raise ValueError
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            if declared or data.lstrip().startswith(b"<"):
                raise
            for codec in ("gb18030", "big5"):
                try:
                    diagnostic = data.decode(codec).strip()
                except UnicodeDecodeError:
                    continue
                if diagnostic and not diagnostic.startswith("<") and all(
                        c.isprintable() or c in "\r\n\t" for c in diagnostic):
                    raise ReleaseText("non_xml_text") from None
            raise
    if not text.lstrip().startswith("<") and text.strip() and "\x00" not in text:
        raise ReleaseText("non_xml_text")
    return fields(text)


class ReleaseText(ValueError):
    """文本型附件不具有 XML 身份证据，不能转换成确认结果。"""


def evidence(xml: str) -> dict:
    root = ET.fromstring(xml)
    values = defaultdict(list)
    for node in root:
        if node.tag not in ("quality", "genre"):
            values[node.tag].append(node.text)
    return dict(scope=root.tag, fields=dict(values))


def check(xml: str, result: dict) -> list[str]:
    try:
        item = evidence(fields(xml))
    except (ValueError, ET.ParseError):
        return ["nfo_invalid"]
    scope, values = item["scope"], item["fields"]
    episode = scope == "episodedetails"
    if not episode and values.keys() & {"season", "episode"}:
        return ["nfo_conflict"]
    if any(len(set(v)) > 1 for v in values.values()):
        return ["nfo_conflict"]
    kind = result.get("media_type")
    if kind and TAGS[scope] != kind:
        return ["nfo_conflict"]
    unknown = not kind
    keys = ({"season": "season", "episode": "episode"} if episode else
            {"tmdbid": "tmdb_id", "year": "year", "imdbid": "imdb_id"})
    for key, field in keys.items():
        if key not in values:
            continue
        actual = result.get(field)
        if actual is None:
            unknown = True
        elif str(actual) != values[key][0]:
            return ["nfo_conflict"]
    aliases = ("title", "cn_name", "en_name", "original_title")
    source = result.get("selected_candidate", result)
    if result.get("source") == "manual" and source is result:
        aliases = ("title",)
    names = {title_key(source.get(k)) for k in aliases} - {""}
    best = result.get("recommendation") or {}
    if best.get("verified") and all(best.get(k) == result.get(k) for k in ("tmdb_id", "media_type", "year")):
        names.update(title_key(best[k]) for k in ("title", "original_title", "en_title") if best.get(k))
    for key in (("showtitle",) if episode else ("title", "originaltitle")):
        if key in values and title_key(values[key][0]) not in names:
            if names and (key != "originaltitle" or result.get("original_title") or result.get("en_name")):
                return ["nfo_conflict"]
            unknown = True
    matched = ({"season", "episode"} <= values.keys() if episode else
               "tmdbid" in values or {"title", "year"} <= values.keys()
               or ("imdbid" in values and result.get("imdb_id")))
    return [] if matched and not unknown else ["nfo_incomplete"]


class Index:
    def __init__(self, files: dict, videos: dict, directories: Iterable[str] = ()):
        self.directories = Counter(Path(name.casefold()) for name in directories)
        self.paths = defaultdict(list)
        self.stems = Counter()
        self.parents = Counter()
        for oid, name in files.items():
            path = Path(name.casefold())
            self.paths[path].append(oid)
            if oid in videos:
                self.stems[path.with_suffix("")] += 1
                self.parents[path.parent] += 1

    def links(self, video: Path) -> tuple[dict, bool]:
        path = Path(str(video).casefold())
        parent = path.parent
        targets = {path.with_suffix(".nfo"): ("same", self.stems[path.with_suffix("")] != 1),
                   parent / "movie.nfo": ("movie", self.parents[parent] != 1),
                   parent / "tvshow.nfo": ("tvshow", False)}
        if re.fullmatch(r"(?:s(?:eason)?[ ._-]*[0-9]+|第[零一二三四五六七八九十0-9]+季|specials)", parent.name):
            targets[parent.parent / "tvshow.nfo"] = ("tvshow", False)
        links = {}
        ambiguous = (len(self.paths[path]) != 1 or path in self.directories
                     or any(self.directories[p] > 1 or p in self.paths for p in path.parents))
        for target, (role, multiple) in targets.items():
            ids = self.paths.get(target, [])
            if ids:
                ambiguous |= multiple or len(ids) != 1 or target in self.directories
                links.update(dict.fromkeys(ids, role))
        return links, ambiguous and bool(links)


class Bundle:
    """每个附件独立核验。剧级信息不参与单集画质判断。"""
    def __init__(self, links: dict, ambiguous: bool, saved: dict):
        self.ids = list(links)
        self.errors = set()
        self.docs = []
        self.items = []
        self.quality = None
        self.identity = None
        self.genres = set()
        seen = {}
        if ambiguous:
            self.errors.add("nfo_ambiguous")
            return
        for oid, role in links.items():
            xml = saved.get(oid)
            if xml is ReleaseText:
                self.errors.add("nfo_non_xml_text")
                continue
            if not xml:
                self.errors.add("nfo_invalid" if oid in saved else "nfo_pending")
                continue
            try:
                cleaned = fields(xml)
                item = evidence(cleaned)
            except ValueError:
                self.errors.add("nfo_invalid")
                continue
            scope = item["scope"]
            self.items.append(dict(item, object_id=oid))
            self.docs.append(xml)
            if (role != "same" and scope != role) or (role == "same" and scope == "tvshow"):
                self.errors.add("nfo_conflict")
            for key, values in item["fields"].items():
                slot = (scope, key)
                if set(values) != {seen.setdefault(slot, values[0])}:
                    self.errors.add("nfo_conflict")
            if scope != "tvshow" and (role == "same" or self.quality is None):
                self.quality = xml
            if scope != "episodedetails" and "tmdbid" in item["fields"]:
                self.identity = xml
                for node in ET.fromstring(cleaned).findall("genre"):
                    self.genres.add(16 if node.text in {"动画", "动漫", "animation"} else 99)
        show = seen.get(("tvshow", "title"))
        episode_show = seen.get(("episodedetails", "showtitle"))
        if show and episode_show and title_key(show) != title_key(episode_show):
            self.errors.add("nfo_conflict")
        if self.errors:
            self.identity = self.quality = None

    def apply(self, result: dict) -> dict:
        reasons = {r for r in result["reasons"] if not r.startswith("nfo_")}
        errors = self.errors.copy()
        for xml in self.docs:
            errors.update(check(xml, result))
        state = next((state for code, state in (
            ("nfo_conflict", "conflict"), ("nfo_ambiguous", "ambiguous"),
            ("nfo_invalid", "invalid"), ("nfo_non_xml_text", "non_xml_text"), ("nfo_pending", "unread"),
            ("nfo_incomplete", "unverified")) if code in errors), "consistent" if self.ids else "absent")
        result.pop("nfo_genres", None)
        if state == "consistent" and self.identity:
            result["nfo_genres"] = sorted(self.genres)
        result.update(nfo_status=state, nfo_evidence=self.items, reasons=sorted(reasons | (errors & {"nfo_conflict"})))
        if "nfo_conflict" in errors:
            result["status"] = "review"
            result["conflicts"] = sorted(set(result.get("conflicts", [])) | {"nfo_conflict"})
        return result
