"""资源包相对路径线索，按文件、父目录、一级目录顺序取证。"""
from pathlib import Path
import re
import unicodedata

_HAN = r"[\u3400-\u9fff]"
_YEAR = re.compile(r"(?<!\d)(?:18|19|20)\d{2}(?!\d)")
_TMDB = re.compile(r"(?i)(?<![a-z])tmdb(?:id)?[ :=_-]*([1-9]\d{0,15})(?!\d)")
_IMDB = re.compile(r"(?i)(?<![a-z])tt\d{7,10}(?!\d)")
_SEASON = re.compile(r"(?i)(?<![a-z])s(?:eason)?[ ._-]*(\d{1,3})(?!\d)|第(\d{1,3})季")
_EPISODE = re.compile(r"(?i)(?<![a-z])ep?[ ._-]*(\d{1,4})(?!\d)|第(\d{1,4})集")
_TECH = re.compile(
    r"(?i)(?<![a-z0-9])(?:mnhd-frds|(?:720|1080|2160|4320)[pi]|[248]k|blu[ .-]?ray|"
    r"web[ .-]?(?:dl|rip)|remux|hdr(?:10)?\+?|dovi|hevc|avc|[hx][ .-]?26[45]|(?:8|10)bit|[1-9]\d?audio|ee|redux|dv|"
    r"uhd|imax|repack|proper|unrated|ddp?|e?ac-?3|aac|dts|truehd|flac|atmos|extended|director['’]?s[ .-]cut|"
    r"remastered|restored|theatrical[ .-]cut|special[ .-]edition)(?![a-z])|"
    r"国粤|双音轨|多音轨|国语|粤语|简繁|中英字幕|导演版|导演剪辑版|特别版|加长版|修复版|重制版|院线版")
_GROUP = re.compile(r"(?i)(?<![a-z0-9])MNHD-FRDS(?![a-z0-9])")
_TRIM = " ._:-[](){}【】"


_EDITIONS = {
    "director": r"director['’]?s[ ._-]cut|导演剪辑版|导演版",
    "extended": r"extended|ee|加长版",
    "redux": r"redux",
    "repack": r"repack",
    "theatrical": r"theatrical[ ._-]cut|院线版",
    "restored": r"restored|修复版",
    "remastered": r"remastered|重制版",
    "特别版": r"special[ ._-]edition|特别版",
    "IMAX": r"imax",
    "unrated": r"unrated",
}


def _title(text: str) -> tuple[str, str | None]:
    text = re.sub(r"^\s*(?:\[\d{3}\]|\d{3}(?!\d)[ ._、:-]*|[A-Z]\s+(?=" + _HAN + "))", "", text)
    # 季集标识紧接年份时保留年份，仍由后续规则核对技术标签和边界。
    text = re.sub(r"(?i)(?<![a-z0-9])s\d{1,3}e\d{1,4}[ ._-]+(?=(?:18|19|20)\d{2}(?!\d))", "", text)
    technical = _TECH.search(text)
    for pattern in (_TECH, _SEASON, _EPISODE, _TMDB, _IMDB):
        match = pattern.search(text)
        if match:
            text = text[:match.start()]
    text = re.split(r"(?i)[{\[( ]imdb", text)[0]
    year = None
    for match in reversed(list(_YEAR.finditer(text))):
        prefix = text[:match.start()].strip(_TRIM)
        tail = text[match.end():].strip(_TRIM)
        if prefix and (not tail or (technical and re.fullmatch("[a-zA-Z]+", tail))):
            text, year = prefix, match.group()
            break
    text = re.sub(r"[ ._]+", " ", text.strip(_TRIM))
    return text, year


def clues(relative: Path) -> dict:
    parts = [relative.stem]
    if len(relative.parts) > 1:
        parts.append(relative.parent.name)
    if len(relative.parts) > 2:
        parts.append(relative.parts[0])
    parts = [unicodedata.normalize("NFKC", part) for part in parts]
    cn = en = original = release = None
    numeric = None
    years = []
    version_years = set()
    for part in parts:
        title, year = _title(part)
        marker = _TECH.search(part)
        if marker and any(re.fullmatch(pattern, marker.group(), re.I) for pattern in _EDITIONS.values()):
            date = _YEAR.match(part[marker.end():].lstrip(_TRIM))
            if date:
                version_years.add(int(date.group()))
        if year and year not in years:
            years.append(year)
        if _GROUP.search(part):
            release = "MNHD-FRDS"
        elif not release and _TECH.search(part):
            suffix = re.search(r"-([a-zA-Z][a-zA-Z0-9]{1,19})$", part)
            if suffix and not _TECH.fullmatch(suffix[1]) and suffix[1].upper() not in ("DL", "HD"):
                release = suffix[1]
        if not title or re.fullmatch(r"(?i)season|movies?|tv|电影|电视剧|动漫|纪录片", title):
            continue
        if title.isdecimal():
            numeric = numeric or title
        elif re.search(r"[ぁ-ヿ가-힣]", title):
            original = original or title
        elif re.search(_HAN, title):
            split = re.split(r"(?<=" + _HAN + r")[ :(/-]*(?=[a-zA-Z]{2})", title, maxsplit=1)
            cn = cn or split[0].strip(_TRIM)
            if len(split) > 1:
                en = en or split[1]
        elif re.search("[a-zA-Z]", title):
            en = en or title
        else:
            original = original or title
    joined = " / ".join(parts)

    def numbers(pattern: re.Pattern) -> list[int]:
        return sorted({int(m[1] or m[2]) for m in pattern.finditer(joined)})

    return dict(cn_name=cn, en_name=en, original_title=original or en or numeric or cn,
                editions=[key for key, pattern in _EDITIONS.items()
                          if re.search(r"(?<![a-z0-9])(?:" + pattern + r")(?![a-z0-9])", joined, re.I)],
                version_years=sorted(version_years), years=[int(y) for y in years], seasons=numbers(_SEASON), episodes=numbers(_EPISODE),
                tmdb_ids=sorted(set(_TMDB.findall(joined))),
                imdb_ids=sorted(set(_IMDB.findall(joined.lower()))), release_group=release)
