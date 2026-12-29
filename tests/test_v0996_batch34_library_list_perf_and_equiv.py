"""第三十四批（v0.9.96）回归测试：资源库清单 SQL 聚合、缓存失效、payload 瘦身与 51k 性能验证。"""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
import time
import unittest

import support


def _legacy_reference_list_library_ledger(
    store,
    *,
    media_type: str = "",
    top_category: str = "",
    category: str = "",
    query: str = "",
    strm_filter: str = "",
    page: int = 1,
    page_size: int = 50,
    grouped: bool = False,
    library_roots: tuple[str, ...] | list[str] = (),
    core_ledger=None,
) -> dict:
    """原版全表读入 Python 聚合的参考基线，用于严格核验统计与排序完全等价。"""
    with store.read() as db:
        raw_rows = [
            dict(row)
            for row in db.execute(
                "SELECT * FROM core_library_ledger ORDER BY updated_at DESC, work_key ASC"
            ).fetchall()
        ]
    all_unfiltered: list[dict] = []
    seen_paths: set[str] = set()
    for row in raw_rows:
        if core_ledger.is_ghost_tv_entry(row):
            continue
        cpath = str(row.get("cloud_path") or "").strip()
        if cpath and cpath in seen_paths:
            continue
        if cpath:
            seen_paths.add(cpath)
        row["strm_status"] = core_ledger.normalize_strm_status(row.get("strm_status"))
        all_unfiltered.append(row)

    top_cats_set: set[str] = set()
    cats_by_top_sets: dict[str, set[str]] = {}
    cats_movie: set[str] = set()
    cats_tv: set[str] = set()
    for row in all_unfiltered:
        row.setdefault("top_category", "")
        row.setdefault("category", "")
        row.setdefault("poster_url", "")
        row.setdefault("original_name", "")
        inferred_top, inferred_sub = core_ledger.infer_directory_categories(
            str(row.get("cloud_path") or ""),
            library_roots,
            title=str(row.get("title") or ""),
        )
        top_val = str(inferred_top or row.get("top_category") or "").strip("/")
        if not top_val:
            top_val = "电影" if row.get("media_type") == "movie" else "电视剧"
        raw_cat = str(row.get("category") or "").strip("/")
        if inferred_top:
            sub_val = inferred_sub
        elif raw_cat and raw_cat != top_val and not core_ledger.looks_like_work_dir(raw_cat, str(row.get("title") or "")):
            sub_val = raw_cat
        else:
            sub_val = ""
        row["top_category"] = top_val
        row["category"] = sub_val
        top_cats_set.add(top_val)
        cats_by_top_sets.setdefault(top_val, set())
        if sub_val:
            cats_by_top_sets[top_val].add(sub_val)
            if row["media_type"] == "movie":
                cats_movie.add(sub_val)
            elif row["media_type"] == "tv":
                cats_tv.add(sub_val)

    known_order = {name: idx for idx, name in enumerate(core_ledger._KNOWN_TOP_CATEGORIES)}
    top_categories = sorted(top_cats_set, key=lambda name: (known_order.get(name, 999), name))
    categories_by_top = {k: sorted(cats_by_top_sets.get(k, set())) for k in top_categories}
    categories_by_type = {"movie": sorted(cats_movie), "tv": sorted(cats_tv)}

    q_lower = str(query or "").strip().lower()
    top_filter = str(top_category or "").strip("/")
    cat_filter = str(category or "").strip("/")
    all_rows = []
    for row in all_unfiltered:
        if media_type in ("movie", "tv") and row["media_type"] != media_type:
            continue
        if top_filter and str(row.get("top_category") or "").strip("/") != top_filter:
            continue
        if cat_filter and str(row.get("category") or "").strip("/") != cat_filter:
            continue
        if q_lower:
            hay_title = str(row.get("title") or "").lower()
            hay_path = str(row.get("cloud_path") or "").lower()
            hay_orig = str(row.get("original_name") or "").lower()
            if q_lower not in hay_title and q_lower not in hay_path and q_lower not in hay_orig and str(row.get("tmdb_id") or "") != query.strip():
                continue
        all_rows.append(row)

    total_movies = sum(1 for r in all_rows if r["media_type"] == "movie")
    total_tv_works = len({str(r["tmdb_id"]) for r in all_rows if r["media_type"] == "tv"})
    total_episodes = sum(1 for r in all_rows if r["media_type"] == "tv")
    distinct_works = len({(r["media_type"], r["tmdb_id"]) for r in all_rows})
    sf = str(strm_filter or "").strip().lower()

    if not grouped:
        total_missing_strm = sum(1 for r in all_rows if core_ledger.normalize_strm_status(r.get("strm_status")) != "present")
        if sf == "missing":
            all_rows = [r for r in all_rows if core_ledger.normalize_strm_status(r.get("strm_status")) != "present"]
        total = len(all_rows)
        total_pages = (total + page_size - 1) // page_size if total > 0 else 0
        start = (page - 1) * page_size
        return {
            "total": total, "total_works": distinct_works, "total_movies": total_movies,
            "total_tv_works": total_tv_works, "total_episodes": total_episodes,
            "total_missing_strm": total_missing_strm,
            "page": page, "page_size": page_size, "total_pages": total_pages, "grouped": False,
            "top_categories": top_categories, "categories_by_top": categories_by_top,
            "categories_by_type": categories_by_type,
            "items": [{**r, "total_size": int(r.get("size") or 0)} for r in all_rows[start:start + page_size]],
        }

    grouped_items: list[dict] = []
    tv_groups: dict[str, list[dict]] = {}
    tv_order: list[str] = []
    for row in all_rows:
        if row["media_type"] == "tv":
            tid = str(row["tmdb_id"])
            if tid not in tv_groups:
                tv_groups[tid] = []
                tv_order.append(tid)
            tv_groups[tid].append(row)
        else:
            grouped_items.append({
                **row, "is_series_group": False, "episode_count": 1, "total_size": int(row.get("size") or 0),
            })

    for tid in tv_order:
        eps = sorted(tv_groups[tid], key=lambda e: (int(e.get("season") or 0), int(e.get("episode") or 0), e["work_key"]))
        head = eps[0]
        seasons = sorted({int(e.get("season") or 0) for e in eps if e.get("season") is not None})
        present_cnt = sum(1 for e in eps if e.get("strm_status") == "present")
        missing_cnt = len(eps) - present_cnt
        strm_status = "present" if missing_cnt == 0 else ("missing" if present_cnt == 0 else "partial")
        matched_eps = [e for e in eps if int(e.get("pri_order") or 0) > 0]
        if not matched_eps:
            prio_summary = "未命中"
        else:
            best_ep = max(matched_eps, key=lambda e: (int(e.get("pri_order") or 0), -int(e.get("priority_rank") or 999)))
            prio_summary = str(best_ep.get("priority_label") or f"P{int(best_ep.get('priority_rank') or 999)}")
        series_size = sum(int(e.get("size") or 0) for e in eps)
        series_top = next((str(e.get("top_category") or "") for e in eps if e.get("top_category")), "")
        series_cat = next((str(e.get("category") or "") for e in eps if e.get("category")), "")
        series_poster = next((str(e.get("poster_url") or "") for e in eps if e.get("poster_url")), "")
        parent_parts = [PurePosixPath(e["cloud_path"]).parent.parts for e in eps if e.get("cloud_path")]
        common_dir = head["cloud_path"]
        if parent_parts:
            common = []
            for idx in range(min(len(p) for p in parent_parts)):
                seg = parent_parts[0][idx]
                if all(p[idx] == seg for p in parent_parts):
                    common.append(seg)
                else:
                    break
            if len(common) >= 2:
                common_dir = str(PurePosixPath(*common))
        grouped_items.append({
            "work_key": f"tv:{tid}", "media_type": "tv", "tmdb_id": tid,
            "title": head["title"], "year": head["year"],
            "top_category": series_top, "category": series_cat, "poster_url": series_poster,
            "is_series_group": True, "episode_count": len(eps), "seasons": seasons,
            "size": series_size, "total_size": series_size, "priority_label": prio_summary,
            "strm_status": strm_status, "strm_present_count": present_cnt,
            "strm_missing_count": missing_cnt, "cloud_path": common_dir,
            "updated_at": max(int(e.get("updated_at") or 0) for e in eps),
            "episodes": [
                {
                    "work_key": e["work_key"], "season": e.get("season"), "episode": e.get("episode"),
                    "size": int(e.get("size") or 0), "priority_label": e.get("priority_label", "未命中"),
                    "strm_status": e.get("strm_status", "missing"), "cloud_path": e.get("cloud_path", ""),
                }
                for e in eps
            ],
        })

    grouped_items.sort(key=lambda item: (-int(item.get("updated_at") or 0), str(item.get("work_key") or "")))
    total_missing_strm = sum(
        1 for item in grouped_items
        if core_ledger.normalize_strm_status(item.get("strm_status")) in ("missing", "partial")
    )
    if sf == "missing":
        grouped_items = [
            item for item in grouped_items
            if core_ledger.normalize_strm_status(item.get("strm_status")) in ("missing", "partial")
        ]
    total = len(grouped_items)
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    start = (page - 1) * page_size
    return {
        "total": total, "total_works": distinct_works, "total_movies": total_movies,
        "total_tv_works": total_tv_works, "total_episodes": total_episodes,
        "total_missing_strm": total_missing_strm,
        "page": page, "page_size": page_size, "total_pages": total_pages, "grouped": True,
        "top_categories": top_categories, "categories_by_top": categories_by_top,
        "categories_by_type": categories_by_type,
        "items": grouped_items[start:start + page_size],
    }


class Batch34LibraryListPerfAndEquivTest(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin_mod = support.load_plugin()[0]
        self.core_ledger = self.plugin_mod.core_ledger
        self.Store = self.plugin_mod.Store

    def test_1_sql_aggregation_exact_equivalence_with_dirty_and_edge_cases(self) -> None:
        """含幽灵记录、重复 cloud_path、valid 状态、脏二级分类、跨分类剧集、特殊搜索词，全部与原版严格等价。"""
        with TemporaryDirectory() as td:
            st = self.Store(Path(td) / "equiv.db")
            st.start()
            try:
                with st.write() as db:
                    self.core_ledger.ensure_ledger_schema(db)
                    seed = [
                        # 正常电影（valid 归一化为 present）
                        ("movie:101", "movie", "101", "流浪地球2", 2023, None, None, "o1", "p1", "pk1", "1"*40, 15000,
                         "/影视资源/电影/华语电影/流浪地球2 (2023)/流浪地球2.2023.2160p.mkv", "main", 2, "P2", 20,
                         "/strm/m1.strm", "valid", "电影", "华语电影", "https://img/m1.jpg", "Wandering.Earth.2.mkv", 0, 500),
                        # 脏二级分类电影（外语电影含特殊字母 Été + 缺失 STRM）
                        ("movie:102", "movie", "102", "Été 85", 2020, None, None, "o2", "p2", "pk2", "2"*40, 9000,
                         "/影视资源/电影/外语电影/Été 85 (2020)/Ete.85.100%_cut.mkv", "main", 3, "P3", 15,
                         "", "missing", "电影", "Été 85 (2020)", "", "Ete.85.100%_orig.mkv", 0, 480),
                        # 重复 cloud_path（旧记录 updated_at=100 应被新记录 updated_at=500 覆盖去重）
                        ("movie:999", "movie", "999", "重复路径旧记录", 2023, None, None, "o9", "p9", "pk9", "9"*40, 100,
                         "/影视资源/电影/华语电影/流浪地球2 (2023)/流浪地球2.2023.2160p.mkv", "main", 9, "P9", 1,
                         "", "missing", "电影", "华语电影", "", "", 0, 100),
                        # 综艺（二级目录为作品名，必须清洗为空）
                        ("tv:201:S01E01", "tv", "201", "哈哈哈哈哈", 2020, 1, 1, "o3", "p3", "pk3", "3"*40, 3000,
                         "/影视资源/综艺/哈哈哈哈哈 (2020)/Season 1/S01E01.mkv", "main", 3, "P3", 15,
                         "/strm/v1.strm", "present", "综艺", "哈哈哈哈哈 (2020)", "https://img/v1.jpg", "", 0, 470),
                        ("tv:201:S01E02", "tv", "201", "哈哈哈哈哈", 2020, 1, 2, "o4", "p4", "pk4", "4"*40, 3200,
                         "/影视资源/综艺/哈哈哈哈哈 (2020)/Season 1/S01E02.mkv", "main", 1, "P1", 30,
                         "", "missing", "综艺", "哈哈哈哈哈 (2020)", "", "", 0, 490),
                        # 跨分类剧集（同一 tmdb_id=202 在 电视剧/国产剧 与 动漫/国漫 各有一集，且 raw_top/raw_cat 均为空以触发 min!=max 拆分）
                        ("tv:202:S01E01", "tv", "202", "跨类剧集", 2024, 1, 1, "o5", "p5", "pk5", "5"*40, 2000,
                         "/影视资源/电视剧/国产剧/跨类剧集 (2024)/Season 1/S01E01.mkv", "main", 4, "P4", 10,
                         "/strm/c1.strm", "present", "", "", "", "", 0, 460),
                        ("tv:202:S01E02", "tv", "202", "跨类剧集", 2024, 1, 2, "o6", "p6", "pk6", "6"*40, 2100,
                         "/影视资源/动漫/国漫/跨类剧集 (2024)/Season 1/S01E02.mkv", "main", 2, "P2", 20,
                         "/strm/c2.strm", "present", "", "", "", "", 0, 465),
                        # 幽灵剧集记录（S00E00 / episode=0 / :f）必须被过滤
                        ("tv:201:S00E00", "tv", "201", "哈哈哈哈哈", 2020, 0, 0, "og1", "pg1", "", "", 100,
                         "/影视资源/综艺/哈哈哈哈哈 (2020)/ghost1.mkv", "main", 999, "未命中", 0, "", "missing", "", "", "", "", 0, 999),
                        ("tv:201:f999", "tv", "201", "哈哈哈哈哈", 2020, 1, 3, "og2", "pg2", "", "", 100,
                         "/影视资源/综艺/哈哈哈哈哈 (2020)/ghost2.mkv", "main", 999, "未命中", 0, "", "missing", "", "", "", "", 0, 999),
                        # S00E01 特典（season=0, episode=1）不是幽灵，应保留
                        ("tv:203:S00E01", "tv", "203", "特典番外", 2022, 0, 1, "o7", "p7", "pk7", "7"*40, 1500,
                         "/影视资源/动漫/日番/特典番外 (2022)/Specials/S00E01.mkv", "main", 999, "未命中", 0,
                         "/strm/sp1.strm", "present", "动漫", "日番", "", "", 0, 450),
                    ]
                    db.executemany(
                        """INSERT INTO core_library_ledger(
                            work_key, media_type, tmdb_id, title, year, season, episode,
                            object_id, provider_id, pickcode, sha1, size, cloud_path,
                            rule_group, priority_rank, priority_label, pri_order, strm_path, strm_status,
                            top_category, category, poster_url, original_name, replacement_verified_at, updated_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        seed,
                    )

                roots = ["/影视资源"]
                cases = [
                    dict(grouped=True, page=1, page_size=50),
                    dict(grouped=True, page=1, page_size=2),
                    dict(grouped=True, page=2, page_size=2),
                    dict(grouped=True, media_type="movie"),
                    dict(grouped=True, media_type="tv"),
                    dict(grouped=True, top_category="电影"),
                    dict(grouped=True, top_category="电影", category="华语电影"),
                    dict(grouped=True, top_category="综艺"),
                    dict(grouped=True, top_category="动漫"),
                    dict(grouped=True, top_category="动漫", category="国漫"),
                    dict(grouped=True, top_category="电视剧", category="国产剧"),
                    dict(grouped=True, strm_filter="missing"),
                    dict(grouped=True, query="流浪"),
                    dict(grouped=True, query="100%_orig"),
                    dict(grouped=True, query="été"),
                    dict(grouped=True, query="S01E02"),
                    dict(grouped=True, query="202"),
                    dict(grouped=True, query="哈哈", strm_filter="missing"),
                    dict(grouped=False, page=1, page_size=50),
                    dict(grouped=False, top_category="动漫"),
                    dict(grouped=False, strm_filter="missing"),
                ]
                stat_keys = (
                    "total", "total_works", "total_movies", "total_tv_works",
                    "total_episodes", "total_missing_strm", "total_pages",
                    "top_categories", "categories_by_top", "categories_by_type",
                )
                for kwargs in cases:
                    ref = _legacy_reference_list_library_ledger(st, library_roots=roots, core_ledger=self.core_ledger, **kwargs)
                    got = self.core_ledger.list_library_ledger(st, library_roots=roots, **kwargs)
                    for k in stat_keys:
                        self.assertEqual(got[k], ref[k], f"stat mismatch on {k} for {kwargs}")
                    self.assertEqual(
                        [it["work_key"] for it in got["items"]],
                        [it["work_key"] for it in ref["items"]],
                        f"item order mismatch for {kwargs}",
                    )
                    if kwargs.get("grouped"):
                        for g_item, r_item in zip(got["items"], ref["items"]):
                            for f in (
                                "work_key", "media_type", "tmdb_id", "title", "year",
                                "top_category", "category", "poster_url", "is_series_group",
                                "episode_count", "size", "total_size", "priority_label",
                                "strm_status", "cloud_path", "updated_at",
                            ):
                                self.assertEqual(g_item[f], r_item[f], f"field {f} mismatch on {g_item['work_key']} for {kwargs}")
                            if g_item["is_series_group"]:
                                self.assertEqual(g_item["seasons"], r_item["seasons"])
                                self.assertEqual(g_item["strm_present_count"], r_item["strm_present_count"])
                                self.assertEqual(g_item["strm_missing_count"], r_item["strm_missing_count"])
                                self.assertEqual(g_item["episodes"], r_item["episodes"])
            finally:
                st.stop()

    def test_2_payload_slimming_cache_invalidation_and_nonblocking_poster(self) -> None:
        """验证 grouped 响应字段瘦身、缓存命中与任意写操作失效、及缺海报不阻塞外部网络查询。"""
        with TemporaryDirectory() as td:
            st = self.Store(Path(td) / "cache.db")
            st.start()
            try:
                with st.write() as db:
                    self.core_ledger.ensure_ledger_schema(db)
                    db.execute(
                        """INSERT INTO core_library_ledger(
                            work_key, media_type, tmdb_id, title, year, season, episode,
                            object_id, provider_id, pickcode, sha1, size, cloud_path,
                            rule_group, priority_rank, priority_label, pri_order, strm_path, strm_status,
                            top_category, category, poster_url, original_name, replacement_verified_at, updated_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        ("movie:501", "movie", "501", "无海报测试片", 2024, None, None,
                         "oid-secret", "pid-secret", "pk-secret", "a"*40, 5000,
                         "/影视资源/电影/华语电影/无海报测试片 (2024)/file.mkv",
                         "main", 2, "P2", 20, "/strm/m501.strm", "missing",
                         "电影", "华语电影", "", "Orig.Name.mkv", 0, 1000),
                    )
                    db.execute(
                        """INSERT INTO core_library_ledger(
                            work_key, media_type, tmdb_id, title, year, season, episode,
                            object_id, provider_id, pickcode, sha1, size, cloud_path,
                            rule_group, priority_rank, priority_label, pri_order, strm_path, strm_status,
                            top_category, category, poster_url, original_name, replacement_verified_at, updated_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        ("tv:601:S01E01", "tv", "601", "测试剧", 2024, 1, 1,
                         "oid-tv", "pid-tv", "pk-tv", "b"*40, 2000,
                         "/影视资源/电视剧/国产剧/测试剧 (2024)/Season 1/S01E01.mkv",
                         "main", 3, "P3", 15, "/strm/t601.strm", "present",
                         "电视剧", "国产剧", "https://img/t601.jpg", "Orig.TV.S01E01.mkv", 0, 999),
                    )

                # 确认缺海报默认不会触发外部 _resolve_missing_poster_url 网络查询
                orig_resolver = self.core_ledger._resolve_missing_poster_url
                called = []
                def _boom(*args, **kwargs):
                    called.append(args)
                    raise AssertionError("list_library_ledger 不得同步发起外部海报网络查询")
                self.core_ledger._resolve_missing_poster_url = _boom
                try:
                    self.core_ledger._POSTER_FALLBACK_CACHE.pop("movie:501", None)
                    res1 = self.core_ledger.list_library_ledger(st, grouped=True, library_roots=["/影视资源"])
                    self.assertEqual(called, [])
                    by_wk = {it["work_key"]: it for it in res1["items"]}
                    # 电影项瘦身：不含内部字段
                    m_item = by_wk["movie:501"]
                    for dropped in ("object_id", "provider_id", "pickcode", "sha1", "rule_group", "priority_rank", "pri_order", "strm_path", "replacement_verified_at", "season", "episode"):
                        self.assertNotIn(dropped, m_item)
                    self.assertEqual(m_item["original_name"], "Orig.Name.mkv")
                    self.assertEqual(m_item["total_size"], 5000)
                    # 剧集分集项瘦身：仅保留 7 个前端渲染字段，不含 original_name
                    tv_ep = by_wk["tv:601"]["episodes"][0]
                    self.assertEqual(
                        set(tv_ep.keys()),
                        {"work_key", "season", "episode", "size", "priority_label", "strm_status", "cloud_path"},
                    )
                    # include_episodes=False 支持跳过 episodes 数组
                    res_no_ep = self.core_ledger.list_library_ledger(
                        st, grouped=True, library_roots=["/影视资源"], include_episodes=False,
                    )
                    tv_no_ep = next(it for it in res_no_ep["items"] if it["work_key"] == "tv:601")
                    self.assertNotIn("episodes", tv_no_ep)

                    # 进程内海报缓存命中时 O(1) 自动回填（仍无网络请求）
                    self.core_ledger._POSTER_FALLBACK_CACHE["movie:501"] = "https://img/cached501.jpg"
                    res_cached_poster = self.core_ledger.list_library_ledger(st, grouped=True, library_roots=["/影视资源"])
                    self.assertEqual(called, [])
                    self.assertEqual(
                        next(it for it in res_cached_poster["items"] if it["work_key"] == "movie:501")["poster_url"],
                        "https://img/cached501.jpg",
                    )
                finally:
                    self.core_ledger._resolve_missing_poster_url = orig_resolver
                    self.core_ledger._POSTER_FALLBACK_CACHE.pop("movie:501", None)

                # 直接 SQL 修改（绕过辅助函数）也必须立即触发指纹失效，绝不读到脏缓存
                self.assertEqual(res1["total_missing_strm"], 1)
                with st.write() as db:
                    db.execute("UPDATE core_library_ledger SET strm_status='present' WHERE work_key='movie:501'")
                res2 = self.core_ledger.list_library_ledger(st, grouped=True, library_roots=["/影视资源"])
                self.assertEqual(res2["total_missing_strm"], 0)
                self.assertEqual(next(it for it in res2["items"] if it["work_key"] == "movie:501")["strm_status"], "present")

                # 删除记录同样立即失效
                with st.write() as db:
                    db.execute("DELETE FROM core_library_ledger WHERE work_key='movie:501'")
                res3 = self.core_ledger.list_library_ledger(st, grouped=True, library_roots=["/影视资源"])
                self.assertEqual(res3["total_works"], 1)
                self.assertEqual(res3["total_movies"], 0)
                self.assertEqual(res3["total_tv_works"], 1)
            finally:
                st.stop()

    def test_3_nas_scale_51442_rows_exact_counts_and_latency(self) -> None:
        """NAS 同规模 51,442 行（2,042 电影 + 1,541 剧集 49,400 集）统计完全准确且冷/热响应远低于 1 秒。"""
        with TemporaryDirectory() as td:
            st = self.Store(Path(td) / "nas_scale.db")
            st.start()
            try:
                with st.write() as db:
                    self.core_ledger.ensure_ledger_schema(db)
                    rows = []
                    ts = 1767000000
                    for i in range(1, 2043):
                        sub = ("华语电影", "外语电影", "动画电影")[i % 3]
                        rows.append((
                            f"movie:{10000+i}", "movie", str(10000+i), f"电影{i}", 2020 + (i % 6),
                            None, None, f"om{i}", "", f"pm{i}", "a"*40, 8_000_000_000,
                            f"/影视资源/电影/{sub}/电影{i} (2022)/电影{i}.2160p.mkv",
                            "main", 2, "P2", 20, f"/strm/m{i}.strm", "present",
                            "电影", sub, f"https://img/m{i}.jpg", "", 0, ts - i,
                        ))
                    # 1,541 部剧集共 49,400 集：前 88 部 33 集（2,904）+ 后 1,453 部 32 集（46,496）= 49,400
                    for s in range(1, 1542):
                        sub = ("国产剧", "欧美剧", "日韩剧", "港台剧")[s % 4]
                        top = "电视剧" if s % 7 != 0 else ("动漫" if s % 14 == 0 else "综艺")
                        ep_n = 33 if s <= 88 else 32
                        for ep in range(1, ep_n + 1):
                            rows.append((
                                f"tv:{20000+s}:S01E{ep:02d}", "tv", str(20000+s), f"剧集{s}", 2019 + (s % 7),
                                1, ep, f"ot{s}_{ep}", "", f"pt{s}_{ep}", "b"*40, 2_000_000_000,
                                f"/影视资源/{top}/{sub}/剧集{s} (2021)/Season 1/S01E{ep:02d}.mkv",
                                "main", 3, "P3", 15, f"/strm/t{s}_{ep}.strm", "present",
                                top, sub, f"https://img/t{s}.jpg", "", 0, ts - 5000 - s * 100 - ep,
                            ))
                    self.assertEqual(len(rows), 51442)
                    db.executemany(
                        """INSERT INTO core_library_ledger(
                            work_key, media_type, tmdb_id, title, year, season, episode,
                            object_id, provider_id, pickcode, sha1, size, cloud_path,
                            rule_group, priority_rank, priority_label, pri_order, strm_path, strm_status,
                            top_category, category, poster_url, original_name, replacement_verified_at, updated_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        rows,
                    )

                roots = ["/影视资源"]
                self.core_ledger.invalidate_library_ledger_cache()

                t0 = time.perf_counter()
                cold = self.core_ledger.list_library_ledger(st, grouped=True, page=1, page_size=50, library_roots=roots)
                cold_s = time.perf_counter() - t0

                t1 = time.perf_counter()
                warm = self.core_ledger.list_library_ledger(st, grouped=True, page=1, page_size=50, library_roots=roots)
                warm_s = time.perf_counter() - t1

                t2 = time.perf_counter()
                tv_page = self.core_ledger.list_library_ledger(st, top_category="电视剧", grouped=True, page=1, page_size=50, library_roots=roots)
                tv_s = time.perf_counter() - t2

                # 精确核验与 NAS 口径完全一致的 5 个核心统计数
                for res in (cold, warm):
                    self.assertEqual(res["total"], 3583)
                    self.assertEqual(res["total_works"], 3583)
                    self.assertEqual(res["total_movies"], 2042)
                    self.assertEqual(res["total_tv_works"], 1541)
                    self.assertEqual(res["total_episodes"], 49400)
                    self.assertEqual(res["total_missing_strm"], 0)
                    self.assertEqual(len(res["items"]), 50)
                self.assertEqual(len(tv_page["items"]), 50)
                self.assertTrue(all(it["is_series_group"] and len(it["episodes"]) >= 32 for it in tv_page["items"]))

                # 性能门槛（宽松兼容慢速 VM，同时防止退化回全表 Python 扫描）
                self.assertLess(cold_s, 1.5, f"51k 冷查询耗时过高: {cold_s:.3f}s")
                self.assertLess(warm_s, 0.5, f"51k 热查询耗时过高: {warm_s:.3f}s")
                self.assertLess(tv_s, 0.6, f"51k 剧集首屏查询耗时过高: {tv_s:.3f}s")
                # 验证序列化结果有效
                self.assertGreater(len(json.dumps(cold, ensure_ascii=False)), 1000)
            finally:
                st.stop()

    def test_4_fast_infer_directory_categories_strict_equivalence(self) -> None:
        """验证 _infer_directory_categories_fast 与原 infer_directory_categories 在多样路径下零差异。"""
        root_sets = [
            ["/影视资源"],
            ["/影视资源/电影", "/影视资源/电视剧"],
            ["/影视资源/"],
            [],
        ]
        samples = [
            ("/影视资源/电影/华语电影/流浪地球2 (2023)/file.mkv", "流浪地球2"),
            ("/影视资源/电视剧/国产剧/狂飙 (2023)/Season 1/S01E01.mkv", "狂飙"),
            ("/影视资源/综艺/哈哈哈哈哈 (2020)/Season 1/S01E01.mkv", "哈哈哈哈哈"),
            ("/影视资源/动漫/日番/进击的巨人 (2013)/Specials/S00E01.mkv", "进击的巨人"),
            ("/影视资源/电影/单层电影 (2024)/file.mkv", "单层电影"),
            ("/影视资源/电影/华语电影/电影/nested.mkv", "nested"),
            ("/其他目录/纪录片/自然/地球脉动 (2006)/Season 1/E01.mkv", "地球脉动"),
            ("/影视资源/电视剧/国产剧/剧名 {tmdb-123}/第1季/E01.mkv", "剧名"),
            ("", ""),
            ("/影视资源/电影/./华语电影/片名 (2021)/a.mkv", "片名"),
        ]
        for roots in root_sets:
            specs, sorted_roots = self.core_ledger._prepare_root_specs(roots)
            cache: dict = {}
            for path, title in samples:
                expected = self.core_ledger.infer_directory_categories(path, roots, title=title)
                got = self.core_ledger._infer_directory_categories_fast(
                    path, specs, sorted_roots, title=title, dir_cache=cache,
                )
                self.assertEqual(got, expected, f"mismatch for roots={roots}, path={path}, title={title}")

    def test_5_tv_scrape_generates_show_and_season_metadata_without_overwriting_existing(self) -> None:
        """剧集刮削必须先刮剧集根目录+季目录再刮单集（生成 poster/backdrop/tvshow.nfo/season poster），且绝不覆盖已有文件。"""
        core_mp_adapter = self.plugin_mod.core_mp_adapter
        core_mp_adapter.clear_tv_scrape_caches()

        class FakeFileItem:
            def __init__(self, **kw):
                for k, v in kw.items():
                    setattr(self, k, v)

        class FakeMPScraper:
            def __init__(self, *, write_poster: bool = True, write_nfo: bool = True):
                self.calls: list[dict] = []
                self.write_poster = write_poster
                self.write_nfo = write_nfo

            def scrape_metadata(self, *, fileitem, meta=None, mediainfo=None, init_folder=True, parent=None, overwrite=False, recursive=True):
                self.calls.append({
                    "type": fileitem.type,
                    "path": fileitem.path,
                    "init_folder": init_folder,
                    "parent": getattr(parent, "path", None),
                    "overwrite": overwrite,
                    "recursive": recursive,
                    "mediainfo": mediainfo,
                })
                p = Path(fileitem.path.rstrip("/"))
                if fileitem.type == "dir" and init_folder:
                    if p.name.lower().startswith("season"):
                        if self.write_nfo and (overwrite or not (p / "season.nfo").exists()):
                            (p / "season.nfo").write_text("<season/>", encoding="utf-8")
                        parent_dir = Path(parent.path.rstrip("/")) if parent else p.parent
                        if self.write_poster and (overwrite or not (parent_dir / "season01-poster.jpg").exists()):
                            (parent_dir / "season01-poster.jpg").write_bytes(b"SP" * 64)
                    else:
                        if self.write_nfo and (overwrite or not (p / "tvshow.nfo").exists()):
                            (p / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
                        if self.write_poster and (overwrite or not (p / "poster.jpg").exists()):
                            (p / "poster.jpg").write_bytes(b"POSTER_MP" * 32)
                        if self.write_poster and (overwrite or not (p / "backdrop.jpg").exists()):
                            (p / "backdrop.jpg").write_bytes(b"BACKDROP_MP" * 32)
                elif fileitem.type == "file":
                    nfo = p.with_suffix(".nfo")
                    if self.write_nfo and (overwrite or not nfo.exists()):
                        nfo.write_text("<episodedetails/>", encoding="utf-8")
                return True, "ok"

        with TemporaryDirectory() as td:
            show_dir = Path(td) / "电视剧" / "国产剧" / "庆余年 (2019)"
            season_dir = show_dir / "Season 1"
            season_dir.mkdir(parents=True)
            ep_strm = season_dir / "庆余年 - S01E01.strm"
            ep_strm.write_text("http://strm/ep1", encoding="utf-8")

            scraper = FakeMPScraper()
            res = core_mp_adapter._scrape_strm_with_scraper(
                str(ep_strm),
                {"media_type": "tv", "tmdb_id": "9527", "title": "庆余年", "year": 2019, "season": 1, "episode": 1},
                scraper=scraper,
                file_item_cls=FakeFileItem,
            )
            self.assertTrue(res["scraped"], res)
            self.assertEqual([c["type"] for c in scraper.calls], ["dir", "dir", "file"])
            self.assertEqual(Path(scraper.calls[0]["path"].rstrip("/")), show_dir)
            self.assertFalse(scraper.calls[0]["recursive"])
            self.assertFalse(scraper.calls[0]["overwrite"])
            self.assertEqual(Path(scraper.calls[1]["path"].rstrip("/")), season_dir)
            self.assertEqual(Path(scraper.calls[1]["parent"].rstrip("/")), show_dir)
            self.assertFalse(scraper.calls[2]["init_folder"])
            self.assertTrue((show_dir / "poster.jpg").is_file())
            self.assertTrue((show_dir / "backdrop.jpg").is_file())
            self.assertTrue((show_dir / "tvshow.nfo").is_file())
            self.assertTrue((show_dir / "season01-poster.jpg").is_file())
            self.assertTrue((season_dir / "season.nfo").is_file())
            self.assertTrue((season_dir / "庆余年 - S01E01.nfo").is_file())

            # 已有自定义 poster.jpg 绝不覆盖，但缺失的 tvshow.nfo/backdrop.jpg 仍应补齐（清进程缓存模拟冷启）
            core_mp_adapter.clear_tv_scrape_caches()
            custom_bytes = b"CUSTOM_USER_POSTER_" + b"X" * 100
            (show_dir / "poster.jpg").write_bytes(custom_bytes)
            (show_dir / "tvshow.nfo").unlink()
            (show_dir / "backdrop.jpg").unlink()
            scraper2 = FakeMPScraper()
            res2 = core_mp_adapter._scrape_strm_with_scraper(
                str(ep_strm),
                {"media_type": "tv", "tmdb_id": "9527", "title": "庆余年", "year": 2019, "season": 1, "episode": 1},
                scraper=scraper2,
                file_item_cls=FakeFileItem,
            )
            self.assertTrue(res2["scraped"])
            self.assertEqual((show_dir / "poster.jpg").read_bytes(), custom_bytes)
            self.assertTrue((show_dir / "tvshow.nfo").is_file())
            self.assertTrue((show_dir / "backdrop.jpg").is_file())

            # 全部剧集根目录元数据与季元数据均已齐全时，后续分集跳过 show_dir 与 season_dir（只刮单集）
            scraper3 = FakeMPScraper()
            ep2_strm = season_dir / "庆余年 - S01E02.strm"
            ep2_strm.write_text("http://strm/ep2", encoding="utf-8")
            res3 = core_mp_adapter._scrape_strm_with_scraper(
                str(ep2_strm),
                {"media_type": "tv", "tmdb_id": "9527", "title": "庆余年", "year": 2019, "season": 1, "episode": 2},
                scraper=scraper3,
                file_item_cls=FakeFileItem,
            )
            self.assertTrue(res3["scraped"])
            self.assertEqual([c["type"] for c in scraper3.calls], ["file"])

    def test_6_tv_scrape_poster_fallback_and_non_silent_failure_with_async_retry(self) -> None:
        """MP 静默未落盘海报时支持 poster_url 兜底；无海报且兜底失败必须返回 scraped=False 供记录与重试，绝不静默成功。"""
        core_mp_adapter = self.plugin_mod.core_mp_adapter
        core_executor = self.plugin_mod.core_executor

        class FakeFileItem:
            def __init__(self, **kw):
                for k, v in kw.items():
                    setattr(self, k, v)

        class SilentNoImageScraper:
            def scrape_metadata(self, **kwargs):
                return True, "ok_without_image"

        with TemporaryDirectory() as td:
            # 场景 A：MP 返回 True 但未写 poster.jpg -> 有 poster_url 时原子兜底落盘 poster.jpg
            show_a = Path(td) / "剧A (2024)"
            season_a = show_a / "Season 1"
            season_a.mkdir(parents=True)
            strm_a = season_a / "剧A - S01E01.strm"
            strm_a.write_text("http://strm/a1", encoding="utf-8")
            dl_calls: list[str] = []
            res_a = core_mp_adapter._scrape_strm_with_scraper(
                str(strm_a),
                {"media_type": "tv", "tmdb_id": "1001", "poster_url": "https://img/show_a.jpg"},
                scraper=SilentNoImageScraper(),
                file_item_cls=FakeFileItem,
                poster_downloader=lambda url: (dl_calls.append(url), b"JPG_DATA_" * 20)[1],
            )
            self.assertTrue(res_a["scraped"], res_a)
            self.assertEqual(dl_calls, ["https://img/show_a.jpg"])
            self.assertTrue((show_a / "poster.jpg").is_file())

            # 场景 B：MP 未写 poster.jpg 且无可用 poster_url（或下载失败）-> 必须报 scraped=False，不得静默缺失
            show_b = Path(td) / "剧B (2024)"
            season_b = show_b / "Season 1"
            season_b.mkdir(parents=True)
            strm_b = season_b / "剧B - S01E01.strm"
            strm_b.write_text("http://strm/b1", encoding="utf-8")
            res_b = core_mp_adapter._scrape_strm_with_scraper(
                str(strm_b),
                {"media_type": "tv", "tmdb_id": "1002", "poster_url": ""},
                scraper=SilentNoImageScraper(),
                file_item_cls=FakeFileItem,
            )
            self.assertFalse(res_b["scraped"])
            self.assertIn("poster.jpg", res_b["error"])
            self.assertIn("poster", res_b["missing_show_assets"])

            # 场景 C：AsyncScrapeQueue 收到 scraped=False 时会重试并持久化错误到 core_execution_steps
            st = self.Store(Path(td) / "retry.db")
            st.start()
            try:
                with st.write() as db:
                    for ddl in core_executor._EXEC_DDL:
                        db.execute(ddl)
                    db.execute(
                        """INSERT INTO core_execution_runs(
                            run_id, mode, status, total_steps, done_steps, failed_steps, rolled_back_steps,
                            real_115_writes, created_at, updated_at
                        ) VALUES ('r1', 'live', 'completed', 1, 1, 0, 0, 0, 100, 100)"""
                    )
                    db.execute(
                        """INSERT INTO core_execution_steps(
                            run_id, step_order, object_id, work_key, decision, status,
                            source_path, target_path, strm_path, scraped, error, updated_at
                        ) VALUES ('r1', 1, 'o1', 'tv:1002:S01E01', 'ADD', 'done', '/src', '/dst', ?, 0, '', 100)""",
                        (str(strm_b),),
                    )
                    step_id = db.execute("SELECT id FROM core_execution_steps LIMIT 1").fetchone()[0]

                attempts = []
                def _failing_scrape(p, rec):
                    attempts.append(p)
                    return core_mp_adapter._scrape_strm_with_scraper(
                        p, rec, scraper=SilentNoImageScraper(), file_item_cls=FakeFileItem,
                    )

                adapter = core_mp_adapter.MPNativeAdapter(scrape_fn=_failing_scrape)
                from contextlib import contextmanager
                @contextmanager
                def _ws():
                    yield st

                q = core_executor.AsyncScrapeQueue(write_store_factory=_ws, max_attempts=2, retry_delay=0.01)
                try:
                    q.enqueue(adapter, str(strm_b), {"media_type": "tv", "tmdb_id": "1002", "season": 1, "episode": 1}, step_id=step_id)
                    self.assertTrue(q.wait_idle(timeout=5.0))
                finally:
                    q.stop(timeout=2.0)

                self.assertEqual(len(attempts), 2)
                self.assertEqual(q.stats()["failed"], 1)
                with st.read() as db:
                    row = db.execute("SELECT scraped, error FROM core_execution_steps WHERE id=?", (step_id,)).fetchone()
                self.assertEqual(row["scraped"], 0)
                self.assertIn("poster.jpg", row["error"])
            finally:
                st.stop()

    def test_7_targeted_rescan_heals_missing_tv_show_poster_when_strm_already_present(self) -> None:
        """定点重扫/补齐在 STRM 已存在但剧集根目录缺 poster.jpg 时，应补触发剧集元数据刮削且不重写已有 STRM。"""
        core_config = self.plugin_mod.core_config
        core_mp_adapter = self.plugin_mod.core_mp_adapter

        with TemporaryDirectory() as td:
            strm_root = Path(td) / "strm"
            show_dir = strm_root / "电视剧" / "国产剧" / "神雕侠侣 (1995)"
            season_dir = show_dir / "Season 1"
            season_dir.mkdir(parents=True)
            ep1_strm = season_dir / "神雕侠侣 - S01E01.strm"
            ep1_strm.write_text("http://existing/ep1", encoding="utf-8")

            st = self.Store(Path(td) / "heal.db")
            st.start()
            try:
                cfg = core_config.CoreLoopConfig.load({
                    "u115_storage": "u115",
                    "u115_library_roots": ["/影视资源"],
                    "local_strm_root": str(strm_root),
                    "strm_helper_origin": "http://127.0.0.1:8095",
                })
                with st.write() as db:
                    self.core_ledger.ensure_ledger_schema(db)
                    db.execute(
                        """INSERT INTO core_library_ledger(
                            work_key, media_type, tmdb_id, title, year, season, episode,
                            object_id, provider_id, pickcode, sha1, size, cloud_path,
                            rule_group, priority_rank, priority_label, pri_order, strm_path, strm_status,
                            top_category, category, poster_url, original_name, replacement_verified_at, updated_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        ("tv:8888:S01E01", "tv", "8888", "神雕侠侣", 1995, 1, 1,
                         "o1", "p1", "pk1", "a"*40, 2000,
                         "/影视资源/电视剧/国产剧/神雕侠侣 (1995)/Season 1/神雕侠侣 - S01E01.mkv",
                         "main", 2, "P2", 20, str(ep1_strm), "present",
                         "电视剧", "国产剧", "https://img/sdxl.jpg", "", 0, 1000),
                    )

                scraped_calls: list[tuple[str, dict]] = []
                def _fake_scrape(p, rec):
                    scraped_calls.append((p, rec))
                    (show_dir / "poster.jpg").write_bytes(b"HEALED_POSTER" * 20)
                    (show_dir / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
                    return {"scraped": True}

                adapter = core_mp_adapter.MPNativeAdapter(scrape_fn=_fake_scrape)
                core_executor = self.plugin_mod.core_executor
                res = self.core_ledger.repair_missing_strm_and_scrape(
                    st, cfg, adapter, work_keys=["tv:8888:S01E01"],
                    build_strm_url=core_executor.build_p115_strm_url,
                    write_strm=core_executor.write_local_strm,
                    ensure_tv_show_metadata=True,
                )
                self.assertEqual(res["repaired"], 0)
                self.assertEqual(res["scraped"], 1)
                self.assertEqual(len(scraped_calls), 1)
                self.assertEqual(scraped_calls[0][1]["poster_url"], "https://img/sdxl.jpg")
                # 原 STRM 文件内容未被重写，剧集 poster.jpg + tvshow.nfo 已补齐
                self.assertEqual(ep1_strm.read_text(encoding="utf-8"), "http://existing/ep1")
                self.assertTrue((show_dir / "poster.jpg").is_file())
                self.assertTrue((show_dir / "tvshow.nfo").is_file())

                # 再次运行：poster.jpg 与 tvshow.nfo 均已齐全，不再重复刮削
                scraped_calls.clear()
                res2 = self.core_ledger.repair_missing_strm_and_scrape(
                    st, cfg, adapter, work_keys=["tv:8888:S01E01"],
                    build_strm_url=core_executor.build_p115_strm_url,
                    write_strm=core_executor.write_local_strm,
                    ensure_tv_show_metadata=True,
                )
                self.assertEqual(res2["scraped"], 0)
                self.assertEqual(scraped_calls, [])
            finally:
                st.stop()

    def test_8_lightweight_per_work_dedup_mediainfo_reuse_and_no_recursive_dir_scrape(self) -> None:
        """轻量性能守卫：按 work 复用 mediainfo 不重复查 TMDB、跨季不重刮根目录、绝不触发 recursive=True 全集遍历。"""
        from types import SimpleNamespace

        core_mp_adapter = self.plugin_mod.core_mp_adapter
        core_mp_adapter.clear_tv_scrape_caches()

        class FakeFileItem:
            def __init__(self, **kw):
                for k, v in kw.items():
                    setattr(self, k, v)

        class CountingMediaChain:
            def __init__(self):
                self.calls = 0

            def recognize_media(self, mtype=None, tmdbid=None):
                self.calls += 1
                return SimpleNamespace(
                    tmdb_id=int(tmdbid), title="测试41集剧", year=2024, type="电视剧",
                    poster_path="/p41.jpg", tmdb_info={"poster_path": "/p41.jpg"},
                )

        class LightweightMPScraper:
            def __init__(self):
                self.dir_calls: list[tuple[str, bool]] = []
                self.file_calls: list[str] = []

            def scrape_metadata(self, *, fileitem, meta=None, mediainfo=None, init_folder=True, parent=None, overwrite=False, recursive=True):
                if fileitem.type == "dir":
                    # 严禁任何 recursive=True 调用（防 85s/部 41 集遍历）
                    assert recursive is False, "严禁对剧集目录触发 recursive=True"
                    self.dir_calls.append((fileitem.path.rstrip("/"), recursive))
                    p = Path(fileitem.path.rstrip("/"))
                    if p.name.lower().startswith("season"):
                        (p / "season.nfo").write_text("<season/>", encoding="utf-8")
                        parent_dir = Path(parent.path.rstrip("/")) if parent else p.parent
                        s_no = "01" if "1" in p.name else "02"
                        (parent_dir / f"season{s_no}-poster.jpg").write_bytes(b"SP" * 40)
                    else:
                        # 刻意不生成 backdrop，验证按 work 去重后第 2 季仍不重刮根目录
                        (p / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
                        (p / "poster.jpg").write_bytes(b"P" * 100)
                        (p / "clearlogo.png").write_bytes(b"L" * 100)
                else:
                    self.file_calls.append(fileitem.path)
                return True, "ok"

        with TemporaryDirectory() as td:
            show_dir = Path(td) / "测试41集剧 (2024)"
            s1_dir = show_dir / "Season 1"
            s2_dir = show_dir / "Season 2"
            s1_dir.mkdir(parents=True)
            s2_dir.mkdir(parents=True)
            # 放置 41 集 .strm
            for ep in range(1, 42):
                (s1_dir / f"测试41集剧 - S01E{ep:02d}.strm").write_text(f"http://strm/{ep}", encoding="utf-8")
            (s2_dir / "测试41集剧 - S02E01.strm").write_text("http://strm/s2e1", encoding="utf-8")

            mc = CountingMediaChain()
            sc = LightweightMPScraper()
            t0 = time.perf_counter()
            r1 = core_mp_adapter._scrape_strm_with_scraper(
                str(s1_dir / "测试41集剧 - S01E01.strm"),
                {"media_type": "tv", "tmdb_id": "4141", "title": "测试41集剧", "season": 1, "episode": 1},
                scraper=sc, media_chain=mc, file_item_cls=FakeFileItem,
            )
            r2 = core_mp_adapter._scrape_strm_with_scraper(
                str(s2_dir / "测试41集剧 - S02E01.strm"),
                {"media_type": "tv", "tmdb_id": "4141", "title": "测试41集剧", "season": 2, "episode": 1},
                scraper=sc, media_chain=mc, file_item_cls=FakeFileItem,
            )
            elapsed = time.perf_counter() - t0
            self.assertTrue(r1["scraped"] and r2["scraped"])
            self.assertTrue(r1["show_assets"]["logo"])
            # 整个作品（2 季）仅查 TMDB 1 次，show_dir 仅刮 1 次，绝不递归遍历 41 集
            self.assertEqual(mc.calls, 1)
            show_dir_calls = [p for p, _ in sc.dir_calls if Path(p) == show_dir]
            self.assertEqual(len(show_dir_calls), 1)
            self.assertEqual(len(sc.file_calls), 2)
            self.assertLess(elapsed, 1.0)

            # 旧版 scraper 不支持 recursive 参数时：绝不对其传 dir，而是走轻量 NFO + poster_url 兜底
            core_mp_adapter.clear_tv_scrape_caches()
            show_legacy = Path(td) / "旧宿主剧 (2024)"
            s_legacy = show_legacy / "Season 1"
            s_legacy.mkdir(parents=True)
            ep_legacy = s_legacy / "旧宿主剧 - S01E01.strm"
            ep_legacy.write_text("http://strm/legacy", encoding="utf-8")

            class LegacyNoRecursiveScraper:
                def __init__(self):
                    self.called_types: list[str] = []

                def scrape_metadata(self, fileitem, meta=None, mediainfo=None, overwrite=False):
                    self.called_types.append(fileitem.type)
                    if fileitem.type == "dir":
                        raise AssertionError("不支持 recursive 参数的旧 scraper 严禁接收目录项")
                    return True, "ok"

                def metadata_nfo(self, meta=None, mediainfo=None):
                    return "<tvshow><title>旧宿主剧</title></tvshow>"

            leg = LegacyNoRecursiveScraper()
            r_leg = core_mp_adapter._scrape_strm_with_scraper(
                str(ep_legacy),
                {
                    "media_type": "tv", "tmdb_id": "4142", "title": "旧宿主剧", "season": 1, "episode": 1,
                    "poster_url": "https://img/legacy.jpg",
                    "mediainfo": SimpleNamespace(tmdb_id=4142, title="旧宿主剧", poster_path="/legacy.jpg"),
                },
                scraper=leg, file_item_cls=FakeFileItem,
                poster_downloader=lambda url: b"LEGACY_JPG_" * 20,
            )
            self.assertTrue(r_leg["scraped"], r_leg)
            self.assertEqual(leg.called_types, ["file"])
            self.assertTrue((show_legacy / "tvshow.nfo").is_file())
            self.assertTrue((show_legacy / "poster.jpg").is_file())

    def test_9_overview_fallback_chain_all_cases_movie_and_tv(self) -> None:
        """简介回退链全场景（电影+剧集）：中文有不回退 / 中文空豆瓣补 / 豆瓣校验拒绝 / 全无填英文 / 已有中文绝不覆盖。"""
        import xml.etree.ElementTree as ET

        core_mp_adapter = self.plugin_mod.core_mp_adapter
        core_mp_adapter.clear_tv_scrape_caches()

        class FakeFileItem:
            def __init__(self, **kw):
                for k, v in kw.items():
                    setattr(self, k, v)

        class NfoWritingScraper:
            def __init__(self, xml_by_name: dict[str, str]):
                self.xml_by_name = xml_by_name

            def scrape_metadata(self, *, fileitem, meta=None, mediainfo=None, init_folder=True, parent=None, overwrite=False, recursive=True):
                p = Path(fileitem.path.rstrip("/"))
                if fileitem.type == "file":
                    nfo = p.with_suffix(".nfo")
                    if p.name in self.xml_by_name and (overwrite or not nfo.exists()):
                        nfo.write_text(self.xml_by_name[p.name], encoding="utf-8")
                elif fileitem.type == "dir" and init_folder and not p.name.lower().startswith("season"):
                    if p.name in self.xml_by_name and (overwrite or not (p / "tvshow.nfo").exists()):
                        (p / "tvshow.nfo").write_text(self.xml_by_name[p.name], encoding="utf-8")
                    if not (p / "poster.jpg").exists():
                        (p / "poster.jpg").write_bytes(b"P" * 100)
                return True, "ok"

        with TemporaryDirectory() as td:
            # 1. 中文有简介 -> 不触发任何回退
            m1 = Path(td) / "有简介电影 (2024).strm"
            m1.write_text("http://strm/m1", encoding="utf-8")
            calls_1 = {"db": 0, "en": 0}
            sc1 = NfoWritingScraper({
                m1.name: '<?xml version="1.0" encoding="utf-8"?><movie><title>有简介电影</title><year>2024</year><tmdbid>101</tmdbid><plot>原生中文简介</plot><outline>原生中文简介</outline></movie>'
            })
            r1 = core_mp_adapter._scrape_strm_with_scraper(
                str(m1), {"media_type": "movie", "tmdb_id": "101", "title": "有简介电影", "year": 2024},
                scraper=sc1, file_item_cls=FakeFileItem,
                douban_fetcher=lambda *a: (calls_1.__setitem__("db", calls_1["db"] + 1), [])[1],
                tmdb_en_fetcher=lambda *a: (calls_1.__setitem__("en", calls_1["en"] + 1), None)[1],
            )
            self.assertTrue(r1["scraped"])
            self.assertEqual(r1["overview_source"], "tmdb_zh")
            self.assertEqual(calls_1, {"db": 0, "en": 0})

            # 2. 中文简介空 + 豆瓣校验通过（片名+年份+导演一致）-> 填豆瓣简介与空评分/演员，绝不覆盖已有导演
            m2 = Path(td) / "无简介电影 (2022).strm"
            m2.write_text("http://strm/m2", encoding="utf-8")
            sc2 = NfoWritingScraper({
                m2.name: '<?xml version="1.0" encoding="utf-8"?><movie><title>无简介电影</title><year>2022</year><tmdbid>102</tmdbid><director>张艺谋</director><rating>0</rating><plot></plot><outline></outline></movie>'
            })
            en_called_2 = []
            r2 = core_mp_adapter._scrape_strm_with_scraper(
                str(m2), {"media_type": "movie", "tmdb_id": "102", "title": "无简介电影", "year": 2022},
                scraper=sc2, file_item_cls=FakeFileItem,
                douban_fetcher=lambda mt, t, y: [{
                    "media_type": "movie", "title": "无简介电影", "year": 2022,
                    "directors": ["张艺谋 Zhang Yimou"], "actors": [{"name": "主演甲", "role": "主角"}],
                    "rating": 8.4, "overview": "豆瓣权威中文简介内容",
                }],
                tmdb_en_fetcher=lambda *a: (en_called_2.append(a), {"overview": "EN"})[1],
            )
            self.assertTrue(r2["scraped"])
            self.assertEqual(r2["overview_source"], "douban")
            self.assertEqual(en_called_2, [])
            root2 = ET.parse(m2.with_suffix(".nfo")).getroot()
            self.assertEqual(root2.findtext("plot"), "豆瓣权威中文简介内容")
            self.assertEqual(root2.findtext("outline"), "豆瓣权威中文简介内容")
            self.assertEqual(root2.findtext("rating"), "8.4")
            # 已有导演「张艺谋」不被覆盖
            self.assertEqual([d.text for d in root2.findall("director")], ["张艺谋"])
            self.assertEqual([a.findtext("name") for a in root2.findall("actor")], ["主演甲"])

            # 3. 豆瓣校验不通过（年份不符 / 导演不符 / 类型不符 / 片名不符）-> 全部拒绝，不填豆瓣，落到 TMDB 英文原文（如电影 003）
            m3 = Path(td) / "003 (2023).strm"
            m3.write_text("http://strm/m3", encoding="utf-8")
            sc3 = NfoWritingScraper({
                m3.name: '<?xml version="1.0" encoding="utf-8"?><movie><title>003</title><year>2023</year><tmdbid>3003</tmdbid><director>克里斯托弗·诺兰</director><plot></plot><outline></outline></movie>'
            })
            r3 = core_mp_adapter._scrape_strm_with_scraper(
                str(m3), {"media_type": "movie", "tmdb_id": "3003", "title": "003", "year": 2023},
                scraper=sc3, file_item_cls=FakeFileItem,
                douban_fetcher=lambda mt, t, y: [
                    # 年份差 5 年 -> 拒
                    {"media_type": "movie", "title": "003", "year": 2018, "directors": ["克里斯托弗·诺兰"], "overview": "错年份"},
                    # 导演不符 -> 拒
                    {"media_type": "movie", "title": "003", "year": 2023, "directors": ["路人导演"], "overview": "错导演"},
                    # 类型不符（tv vs movie）-> 拒
                    {"media_type": "tv", "title": "003", "year": 2023, "directors": ["克里斯托弗·诺兰"], "overview": "错类型"},
                    # 片名仅包含不完全匹配 -> 拒
                    {"media_type": "movie", "title": "003特别篇", "year": 2023, "directors": ["克里斯托弗·诺兰"], "overview": "错片名"},
                ],
                other_source_fetcher=lambda *a: [],
                tmdb_en_fetcher=lambda mt, tid: {"overview": "Original English TMDB overview for 003.", "rating": 7.2},
            )
            self.assertTrue(r3["scraped"])
            self.assertEqual(r3["overview_source"], "tmdb_en")
            root3 = ET.parse(m3.with_suffix(".nfo")).getroot()
            self.assertEqual(root3.findtext("plot"), "Original English TMDB overview for 003.")

            # 4. 豆瓣/其他/英文全无 -> 保持留空（绝不乱填），source=none
            m4 = Path(td) / "冷门片 (2021).strm"
            m4.write_text("http://strm/m4", encoding="utf-8")
            sc4 = NfoWritingScraper({
                m4.name: '<?xml version="1.0" encoding="utf-8"?><movie><title>冷门片</title><year>2021</year><tmdbid>104</tmdbid><plot></plot><outline></outline></movie>'
            })
            r4 = core_mp_adapter._scrape_strm_with_scraper(
                str(m4), {"media_type": "movie", "tmdb_id": "104", "title": "冷门片", "year": 2021},
                scraper=sc4, file_item_cls=FakeFileItem,
                douban_fetcher=lambda *a: [{"media_type": "movie", "title": "完全无关", "year": 2021, "overview": "假简介"}],
                other_source_fetcher=lambda *a: [],
                tmdb_en_fetcher=lambda *a: None,
            )
            self.assertTrue(r4["scraped"])
            self.assertEqual(r4["overview_source"], "none")
            self.assertEqual((ET.parse(m4.with_suffix(".nfo")).getroot().findtext("plot") or "").strip(), "")

            # 5. 已有中文简介的 NFO -> 绝不覆盖，0 次外部回退
            m5 = Path(td) / "已有中文 (2020).strm"
            m5.write_text("http://strm/m5", encoding="utf-8")
            m5_nfo = m5.with_suffix(".nfo")
            orig_xml = '<?xml version="1.0" encoding="utf-8"?><movie><title>已有中文</title><year>2020</year><plot>用户手工保留的中文简介</plot><rating>9.1</rating></movie>'
            m5_nfo.write_text(orig_xml, encoding="utf-8")
            calls_5 = []
            r5 = core_mp_adapter._scrape_strm_with_scraper(
                str(m5), {"media_type": "movie", "tmdb_id": "105", "title": "已有中文", "year": 2020},
                scraper=NfoWritingScraper({}), file_item_cls=FakeFileItem,
                douban_fetcher=lambda *a: (calls_5.append("db"), [{"title": "已有中文", "year": 2020, "overview": "不应覆盖"}])[1],
                tmdb_en_fetcher=lambda *a: (calls_5.append("en"), {"overview": "Should not overwrite"})[1],
            )
            self.assertTrue(r5["scraped"])
            self.assertEqual(r5["overview_source"], "existing_nfo")
            self.assertEqual(calls_5, [])
            self.assertEqual(m5_nfo.read_text(encoding="utf-8"), orig_xml)

            # 6. 电视剧 tvshow.nfo 同样走简介回退链（TMDB 中文空 -> 豆瓣命中补齐 tvshow.nfo）
            tv_dir = Path(td) / "无简介剧集 (2024)"
            s1_dir = tv_dir / "Season 1"
            s1_dir.mkdir(parents=True)
            ep1 = s1_dir / "无简介剧集 - S01E01.strm"
            ep1.write_text("http://strm/tv1", encoding="utf-8")
            sc_tv = NfoWritingScraper({
                tv_dir.name: '<?xml version="1.0" encoding="utf-8"?><tvshow><title>无简介剧集</title><year>2024</year><tmdbid>2001</tmdbid><plot></plot><outline></outline></tvshow>'
            })
            r_tv = core_mp_adapter._scrape_strm_with_scraper(
                str(ep1), {"media_type": "tv", "tmdb_id": "2001", "title": "无简介剧集", "year": 2024, "season": 1, "episode": 1},
                scraper=sc_tv, file_item_cls=FakeFileItem,
                douban_fetcher=lambda mt, t, y: [{
                    "media_type": "tv", "title": "无简介剧集", "year": 2024, "overview": "豆瓣剧集中文简介",
                }],
            )
            self.assertTrue(r_tv["scraped"])
            self.assertEqual(r_tv["overview_source"], "douban")
            self.assertEqual(ET.parse(tv_dir / "tvshow.nfo").getroot().findtext("plot"), "豆瓣剧集中文简介")

    def test_10_douban_error_enters_cooldown_without_retry_storm(self) -> None:
        """豆瓣查询异常时立即进入冷却，不引发重试风暴，且平滑落到 TMDB 英文回退。"""
        core_mp_adapter = self.plugin_mod.core_mp_adapter
        core_mp_adapter.clear_tv_scrape_caches()
        # 模拟冷却中直接跳过豆瓣请求，平滑走到 TMDB 英文
        with core_mp_adapter._DOUBAN_RATE_LOCK:
            core_mp_adapter._DOUBAN_COOLDOWN_UNTIL_MONO = time.monotonic() + 60.0
        try:
            res = core_mp_adapter._resolve_overview_fallback(
                media_type="movie",
                tmdb_id="5555",
                titles=["冷却测试片"],
                year=2024,
                directors=[],
                other_source_fetcher=lambda *a: [],
                tmdb_en_fetcher=lambda mt, tid: {"overview": "Fallback English during Douban cooldown."},
            )
            self.assertEqual(res["source"], "tmdb_en")
            self.assertEqual(res["overview"], "Fallback English during Douban cooldown.")
        finally:
            core_mp_adapter.clear_tv_scrape_caches()


if __name__ == "__main__":
    unittest.main()
