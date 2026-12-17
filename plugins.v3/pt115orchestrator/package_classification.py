"""只消费已校验详情的结构化字段。分类不参与身份识别或外部查询。"""
import re

DEFAULTS = dict(documentary="纪录片", animated_movie="电影/动画电影",
                cn_animation="动漫/国漫", jp_animation="动漫/日番", west_animation="动漫/欧美动漫",
                cn_movie="电影/华语电影", foreign_movie="电影/外语电影",
                cn_tv="电视剧/国产剧", west_tv="电视剧/欧美剧", asia_tv="电视剧/日韩剧")
GROUPS = ("movie", "tv", "animation", "animated_movie", "documentary")
PRIORITY = ["documentary", "animation", "region"]
CHINA = {"CN", "TW", "HK", "MO"}
WEST = set("US CA GB IE FR DE ES IT PT AT BE NL LU CH DK SE NO FI IS PL CZ SK HU GR RO BG HR SI "
           "EE LT LV UA RS RU".split())
CHINESE = {"zh", "cn", "yue", "cmn"}
# 未知或占位语言码不能作为外语证据。
FOREIGN = set("aa ab ae af ak am an ar as av ay az ba be bg bh bi bm bn bo br bs ca ce ch co cr cs cu cv cy "
              "da de dv dz ee el en eo es et eu fa ff fi fj fo fr fy ga gd gl gn gu gv ha he hi ho hr ht hu hy hz "
              "ia id ie ig ii ik io is it iu ja jv ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln lo "
              "lt lu lv mg mh mi mk ml mn mr ms mt my na nb nd ne ng nl nn no nr nv ny oc oj om or os pa pi pl ps "
              "pt qu rm rn ro ru rw sa sc sd se sg si sk sl sm sn so sq sr ss st su sv sw ta te tg th ti tk tl tn "
              "to tr ts tt tw ty ug uk ur uz ve vi vo wa wo xh yi yo za zu".split())


def codes(values: object, key: str = "") -> list[str]:
    if not isinstance(values, list):
        return []
    if key:
        values = [v.get(key) for v in values if isinstance(v, dict)]
    return sorted({v.upper() for v in values if isinstance(v, str) and re.fullmatch("[a-zA-Z]{2}", v)})


def facts(detail: dict) -> dict:
    lang = detail.get("original_language")
    genres = detail.get("genres")
    ids = detail.get("genre_ids")
    values = [g.get("id") for g in genres if isinstance(g, dict)] if isinstance(genres, list) else []
    if isinstance(ids, list):
        values.extend(ids)
    return dict(language=lang.lower() if isinstance(lang, str) and re.fullmatch("[A-Za-z]{2,3}", lang) else "",
                production=codes(detail.get("production_countries"), "iso_3166_1"),
                origin=codes(detail.get("origin_country")),
                genres=sorted({i for i in values if type(i) is int and 0 < i < 100000}))


def regional(kind: str, regions: set[str], lang: str) -> str | None:
    if kind == "movie":
        if lang in CHINESE:
            return "cn_movie"
        if lang in FOREIGN:
            return "foreign_movie"
        if not lang and regions and regions <= CHINA:
            return "cn_movie"
        return None
    if not regions:
        return None
    if regions <= CHINA:
        return "cn_" + kind
    if regions <= WEST:
        return "west_" + kind
    if kind == "tv" and regions <= {"JP", "KR"}:
        return "asia_tv"
    if kind == "animation" and regions == {"JP"}:
        return "jp_animation"
    return None


def rules(raw: list) -> list:
    """按顺序匹配，规则只能指向同一媒体类型的已配置目录。"""
    if not isinstance(raw, list) or len(raw) > 32:
        raise ValueError
    for item in raw:
        if (type(item) is not dict or item.keys() - {"target", "country", "language", "genre"}
                or not isinstance(item.get("target"), str) or item["target"] not in DEFAULTS or len(item) < 2):
            raise ValueError
        for key, pattern in (("country", "[A-Z]{2}"), ("language", "[a-z]{2,3}")):
            if key in item and (not isinstance(item[key], str) or not re.fullmatch(pattern, item[key])):
                raise ValueError
        if "genre" in item and (type(item["genre"]) is not int or not 0 < item["genre"] < 100000):
            raise ValueError
    return raw


def classify(row: dict, config: dict) -> dict:
    kind = row["media_type"]
    basis = []
    result = dict(rule=None, folder=None, basis=basis, conflicts=[])
    if not row["identity_confirmed"] or kind not in ("movie", "tv") or not row["tmdb_id"]:
        basis.append("身份待确认")
        return result
    candidate = row.get("selected_candidate") or row.get("recommendation") or {}
    data = {}
    if candidate.get("verified") and all(candidate.get(k) == row[k] for k in ("media_type", "tmdb_id", "year")):
        data = candidate.get("classification_facts") or {}
    genres = set(data.get("genres", []))
    lang = data.get("language", "")
    production, origin = data.get("production", []), data.get("origin", [])
    regions = set((origin or production) if kind == "tv" else (production or origin))
    if data:
        basis.append("TMDB 详情身份一致")
        for label, values in (("原语言", [lang] if lang else []), ("制片地区", production),
                              ("原产地区", origin), ("类型编号", sorted(genres))):
            if values:
                basis.append(label + " " + ",".join(map(str, values)))
    if row.get("nfo_status") == "consistent":
        basis.append("NFO 本地核验一致")
        local = set(row.get("nfo_genres", []))
        if genres and local - genres:
            result["conflicts"].append("NFO 与详情类型冲突")
        else:
            genres.update(local)
            if local:
                basis.append("NFO 类型编号 " + ",".join(map(str, sorted(local))))
    selected = kind
    if row.get("source") == "manual" and not row.get("selected_candidate") and row.get("category"):
        selected = row["category"]
        basis.append("人工指定类型")
    else:
        for rule in config["priority"]:
            if (rule == "documentary" and 99 in genres) or (rule == "animation" and 16 in genres):
                selected = rule
                break
            if rule == "region" and not genres.intersection({16, 99}):
                break
    if selected == "animation" and kind == "movie":
        selected = "animated_movie"
    key = selected if selected in DEFAULTS else regional(selected, regions, lang)
    for index, rule in enumerate(config["rules"]):
        target = rule["target"]
        group = target if target in GROUPS else target.rsplit("_", 1)[-1]
        if group == selected and (
                "country" not in rule or rule["country"] in regions) and (
                "language" not in rule or rule["language"] == lang) and (
                "genre" not in rule or rule["genre"] in genres):
            result.update(rule=target, folder=config["mapping"][target])
            basis.append(f"自定义规则 {index + 1}")
            return result
    if selected in config:
        result.update(rule=selected, folder=config[selected])
        basis.append("自定义类型目录")
    elif key:
        result.update(rule=key, folder=config["mapping"][key])
        basis.append("命中 " + key)
    else:
        basis.append("分类证据不足或地区不明确")
    return result
