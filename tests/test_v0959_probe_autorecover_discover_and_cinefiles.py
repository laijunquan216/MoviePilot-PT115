"""v0.9.59 回归测试：
1. 探测熔断无人值守自动恢复（递增冷却退避、不跳过熔断项、达上限优雅停止，覆盖安全批量探测/待入库校验/已入库 P5 检查）；
2. 自动追片发现页多子页动态聚合：过滤演唱会/纪录片与评分下限后自动补拉后续子页，取满 60/90 部或直到上游真实耗尽；
3. CineFiles（cinefiles.info / tracker.cinefiles.info / 历史 CineFiles 名称）默认归类到「观众」。
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_config = _PLUGIN.core_config
core_jobs = _PLUGIN.core_jobs
core_ledger = _PLUGIN.core_ledger
core_mp_adapter = _PLUGIN.core_mp_adapter
core_probe = _PLUGIN.core_probe
pt_pipeline = _PLUGIN.pt_pipeline
pt_scheduler = _PLUGIN.pt_scheduler


_FFPROBE_OK_4K = {
    "streams": [
        {
            "codec_type": "video",
            "codec_name": "hevc",
            "width": 3840,
            "height": 2160,
            "color_transfer": "smpte2084",
        }
    ]
}


def _ok_priority(name: str, **_kw):
    if "2160P" in name.upper() or "4K" in name.upper():
        return {"rule_group": "PT115", "priority_rank": 1, "pri_order": 100, "label": "P1 4K"}
    return None


class V0959ProbeAutorecoverDiscoverAndCinefilesTests(unittest.TestCase):
    def _new_store(self, root: Path):
        store = Store(root / "pt115.db")
        store.start()
        self.addCleanup(store.stop)
        return store

    def test_1_batch_probe_circuit_breaker_auto_recovers_and_stops_at_limit(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            now = 1_760_000_000_000
            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                u115_package_roots=["/大包"],
                priority_rule_group="PT115",
            )
            adapter = core_mp_adapter.MPNativeAdapter(
                priority_fn=_ok_priority,
                rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "4K"}],
            )
            items = [
                {
                    "object_id": f"o{i}", "work_key": f"movie:{900 + i}", "media_type": "movie",
                    "tmdb_id": str(900 + i), "title": f"影片{i}", "year": 2024,
                    "decision": "KEEP_IN_PACKAGE", "keep_reason_code": "missing_unmatched",
                    "name": f"Movie{i}.2024.mkv", "source_path": f"/大包/Movie{i}.2024.mkv",
                    "pickcode": f"pc{i}", "sha1": f"sha{i}", "size": 5_000_000_000,
                }
                for i in range(1, 4)
            ]
            job = core_jobs.create_job(store, "package_screen", now=now)
            core_jobs.finish_job(
                store, job["job_id"], status="done", phase="done",
                progress={"total_files": 3},
                result={"items": items, "summary": {"total": 3, "keep_in_package": 3}},
                now=now + 1000,
            )

            # A) 第 2 项连续触发 2 次 403 限流，经 900s -> 1800s 自动冷却后原地重试成功并跑完全部 3 项
            attempts_on_pc2 = {"n": 0}
            slept: list[float] = []
            progress_msgs: list[str] = []

            def flaky_ffprobe(url: str, hdrs: dict):
                if "pc2" in url and attempts_on_pc2["n"] < 2:
                    attempts_on_pc2["n"] += 1
                    raise RuntimeError("HTTP 403 Forbidden: 115 限流")
                return _FFPROBE_OK_4K

            res = core_probe.run_safe_batch_probe(
                store,
                cfg,
                adapter,
                interval_seconds=0.0,
                stream_url_fn=lambda sid, path, pc: (f"http://127.0.0.1/{pc}.mkv", {}),
                ffprobe_fn=flaky_ffprobe,
                sleep_fn=lambda sec: slept.append(sec),
                on_progress=lambda p: progress_msgs.append(str(p.get("message") or "")),
                max_circuit_recoveries=3,
                cooldown_schedule_seconds=(900, 1800, 3600),
            )
            self.assertFalse(res["circuit_broken"])
            self.assertEqual(res["probed"], 3)
            self.assertEqual(res["promoted_add"], 3)
            self.assertEqual(res["circuit_recoveries"], 2)
            self.assertEqual(res["total_cooldown_seconds"], 2700)
            self.assertEqual(slept, [900.0, 1800.0])
            self.assertTrue(any("自动冷却退避" in m for m in progress_msgs))

            # B) 持续 403 超过恢复上限（max_circuit_recoveries=2）：冷却 2 次后第 3 次触发才熔断停止
            job2 = core_jobs.create_job(store, "package_screen", now=now + 5000)
            fresh_items = [
                {
                    "object_id": "x1", "work_key": "movie:999", "media_type": "movie",
                    "tmdb_id": "999", "title": "持续限流片", "year": 2024,
                    "decision": "KEEP_IN_PACKAGE", "keep_reason_code": "missing_unmatched",
                    "name": "Blocked.2024.mkv", "source_path": "/大包/Blocked.2024.mkv",
                    "pickcode": "pc_block", "sha1": "sha_block", "size": 5_000_000_000,
                }
            ]
            core_jobs.finish_job(
                store, job2["job_id"], status="done", phase="done",
                progress={"total_files": 1},
                result={"items": fresh_items, "summary": {"total": 1, "keep_in_package": 1}},
                now=now + 6000,
            )
            slept2: list[float] = []

            def always_403(url: str, hdrs: dict):
                raise RuntimeError("HTTP 403 Forbidden: 115 限流")

            res2 = core_probe.run_safe_batch_probe(
                store,
                cfg,
                adapter,
                interval_seconds=0.0,
                stream_url_fn=lambda sid, path, pc: (f"http://127.0.0.1/{pc}.mkv", {}),
                ffprobe_fn=always_403,
                sleep_fn=lambda sec: slept2.append(sec),
                max_circuit_recoveries=2,
                cooldown_schedule_seconds=(600, 1200, 2400),
            )
            self.assertTrue(res2["circuit_broken"])
            self.assertEqual(res2["circuit_recoveries"], 2)
            self.assertEqual(slept2, [600.0, 1200.0])

    def test_2_discover_media_aggregates_multiple_subpages_to_fill_60_and_90(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))

            # 模拟豆瓣每子页返回 20 条：其中每页 8 条是演唱会/低分被过滤，12 条有效；共 10 页（120 条有效）
            def paged_fetcher(*, page: int, count: int, **_kw):
                if page > 10:
                    return []
                batch = []
                base = (page - 1) * 20
                for i in range(20):
                    idx = base + i + 1
                    if i % 5 == 0:
                        # 演唱会，应被排除
                        batch.append({
                            "tmdb_id": str(50000 + idx), "title": f"巡回演唱会{idx}", "year": "2025",
                            "rating": 9.2, "genres": ["演唱会", "音乐"],
                        })
                    elif i % 5 == 1:
                        # 低分片，应被 min_rating=7.5 过滤
                        batch.append({
                            "tmdb_id": str(50000 + idx), "title": f"低分电影{idx}", "year": "2025",
                            "rating": 5.8, "genres": ["剧情"],
                        })
                    else:
                        batch.append({
                            "tmdb_id": str(50000 + idx), "title": f"优质电影{idx}", "year": "2025",
                            "rating": 8.1, "genres": ["剧情", "动作"],
                        })
                return batch

            # 请求 60 部 + min_rating=7.5：自动拉取 >=5 个子页并凑满 60 部
            res60 = pt_scheduler.discover_media(
                store,
                provider="douban",
                media_type="movie",
                year="2025",
                min_rating=7.5,
                page=1,
                count=60,
                discover_fetcher=paged_fetcher,
                subscribe_checker=lambda *_: False,
            )
            self.assertEqual(res60["total"], 60)
            self.assertGreaterEqual(res60["sub_pages_fetched"], 5)
            self.assertTrue(all(float(it["rating"]) >= 7.5 for it in res60["items"]))
            self.assertTrue(all("演唱会" not in it["title"] for it in res60["items"]))

            # 请求 90 部 + 无最低评分：自动补拉凑满 90 部
            res90 = pt_scheduler.discover_media(
                store,
                provider="douban",
                media_type="movie",
                year="2025",
                min_rating=0.0,
                page=1,
                count=90,
                discover_fetcher=paged_fetcher,
                subscribe_checker=lambda *_: False,
            )
            self.assertEqual(res90["total"], 90)
            self.assertGreaterEqual(res90["sub_pages_fetched"], 6)

            # 上游真实只有 28 条有效时，拉到空页即停止，返回 28 条不死循环
            def short_fetcher(*, page: int, **_kw):
                if page > 2:
                    return []
                base = (page - 1) * 14
                return [
                    {"tmdb_id": str(80000 + base + i), "title": f"真实总量片{base + i}", "year": "2025", "rating": 8.0, "genres": ["科幻"]}
                    for i in range(1, 15)
                ]

            res_short = pt_scheduler.discover_media(
                store,
                provider="douban",
                media_type="movie",
                year="2025",
                page=1,
                count=60,
                discover_fetcher=short_fetcher,
                subscribe_checker=lambda *_: False,
            )
            self.assertEqual(res_short["total"], 28)

    def test_3_cinefiles_maps_to_audiences_by_default(self) -> None:
        # 1) 空 SiteOper 映射
        dmap = pt_pipeline._load_mp_site_domain_map(site_entries=[])
        self.assertEqual(pt_pipeline.resolve_site_display_name("", "cinefiles.info", dmap), "观众")
        self.assertEqual(pt_pipeline.resolve_site_display_name("", "tracker.cinefiles.info", dmap), "观众")
        self.assertEqual(pt_pipeline.resolve_site_display_name("CineFiles", "", dmap), "观众")
        self.assertEqual(pt_pipeline.resolve_site_display_name("cinefiles", "", dmap), "观众")
        self.assertEqual(pt_pipeline.resolve_site_display_name("", "audiences.me", dmap), "观众")

        # 2) 生产条件：MP SiteOper 中存在 name=CineFiles, domain=cinefiles.info 时，tracker-only 记录同样归类「观众」
        mp_dmap = pt_pipeline._load_mp_site_domain_map(
            site_entries=[{"name": "CineFiles", "domain": "cinefiles.info", "url": "https://cinefiles.info/"}],
        )
        self.assertEqual(pt_pipeline.resolve_site_display_name("", "tracker.cinefiles.info", mp_dmap), "观众")
        self.assertEqual(pt_pipeline.resolve_site_display_name("tracker.cinefiles.info", "tracker.cinefiles.info", mp_dmap), "观众")
        self.assertEqual(pt_pipeline.resolve_site_display_name("CineFiles", "tracker.cinefiles.info", mp_dmap), "观众")

        # 3) 用户自定义别名优先级仍高于内置归类（即使显式设回 CineFiles 也不得被二次覆写回观众）
        custom_dmap = pt_pipeline._load_mp_site_domain_map(
            site_entries=[{"name": "CineFiles", "domain": "cinefiles.info"}],
            custom_aliases={"cinefiles.info": "自定义电影站"},
        )
        self.assertEqual(pt_pipeline.resolve_site_display_name("", "tracker.cinefiles.info", custom_dmap), "自定义电影站")
        keep_cf_dmap = pt_pipeline._load_mp_site_domain_map(
            site_entries=[{"name": "CineFiles", "domain": "cinefiles.info"}],
            custom_aliases={"cinefiles.info": "CineFiles"},
        )
        self.assertEqual(pt_pipeline.resolve_site_display_name("", "tracker.cinefiles.info", keep_cf_dmap), "CineFiles")

    def test_4_discover_production_path_deep_pagination_not_truncated(self) -> None:
        import sys
        import types

        pt_scheduler.clear_discover_stream_cache()
        self.addCleanup(pt_scheduler.clear_discover_stream_cache)

        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))

            # 场景 A：过滤场景（每子页 20 条仅 10 条 >=8.0），count=60 第 1 页拉子页 1-6、第 2 页拉子页 7-12，0 重复 0 漏条
            seen_filtered_sp: list[int] = []

            def fake_filtered_subpage(*, sub_page: int, per_sub: int = 20, **_kw):
                seen_filtered_sp.append(sub_page)
                if sub_page > 60:
                    return []
                base = (sub_page - 1) * 20
                return [
                    {
                        "tmdb_id": str(700000 + base + i),
                        "title": f"高分筛选片{base + i}",
                        "year": "2025",
                        "rating": 8.5 if i % 2 == 1 else 6.0,
                        "genres": ["剧情"],
                    }
                    for i in range(1, 21)
                ]

            fake_douban_mod = types.ModuleType("app.chain.douban")
            fake_douban_mod.DoubanChain = lambda: object()  # type: ignore[attr-defined]
            orig_douban_mod = sys.modules.get("app.chain.douban")
            sys.modules["app.chain.douban"] = fake_douban_mod
            self.addCleanup(
                lambda: sys.modules.__setitem__("app.chain.douban", orig_douban_mod)
                if orig_douban_mod is not None
                else sys.modules.pop("app.chain.douban", None)
            )
            orig_fetch = pt_scheduler._fetch_discover_subpage
            pt_scheduler._fetch_discover_subpage = fake_filtered_subpage  # type: ignore[assignment]
            self.addCleanup(setattr, pt_scheduler, "_fetch_discover_subpage", orig_fetch)

            f_p1 = pt_scheduler.discover_media(
                store, provider="douban", media_type="movie", year="2025", min_rating=8.0,
                page=1, count=60, subscribe_checker=lambda *_: False,
            )
            f_p2 = pt_scheduler.discover_media(
                store, provider="douban", media_type="movie", year="2025", min_rating=8.0,
                page=2, count=60, subscribe_checker=lambda *_: False,
            )
            self.assertEqual(f_p1["total"], 60)
            self.assertEqual(f_p2["total"], 60)
            ids_p1 = {it["tmdb_id"] for it in f_p1["items"]}
            ids_p2 = {it["tmdb_id"] for it in f_p2["items"]}
            self.assertEqual(len(ids_p1 & ids_p2), 0)
            self.assertEqual(seen_filtered_sp, list(range(1, 13)))

            # 场景 B：无过滤 count=90（非 20 倍数），第 1 页取 1..90、第 2 页紧接取 91..180（0 漏条 0 重复），且深分页第 7 页与 count=60 第 10 页均满页不截断
            pt_scheduler.clear_discover_stream_cache()

            def fake_unfiltered_subpage(*, sub_page: int, per_sub: int = 20, **_kw):
                if sub_page > 60:
                    return []
                base = (sub_page - 1) * 20
                return [
                    {
                        "tmdb_id": str(900000 + base + i),
                        "title": f"深分页电影{base + i}",
                        "year": "2025",
                        "rating": 8.2,
                        "genres": ["剧情"],
                    }
                    for i in range(1, 21)
                ]

            pt_scheduler._fetch_discover_subpage = fake_unfiltered_subpage  # type: ignore[assignment]
            u_p1 = pt_scheduler.discover_media(
                store, provider="douban", media_type="movie", year="2025",
                page=1, count=90, subscribe_checker=lambda *_: False,
            )
            u_p2 = pt_scheduler.discover_media(
                store, provider="douban", media_type="movie", year="2025",
                page=2, count=90, subscribe_checker=lambda *_: False,
            )
            self.assertEqual(u_p1["total"], 90)
            self.assertEqual(u_p2["total"], 90)
            self.assertEqual(u_p1["items"][0]["tmdb_id"], "900001")
            self.assertEqual(u_p1["items"][-1]["tmdb_id"], "900090")
            self.assertEqual(u_p2["items"][0]["tmdb_id"], "900091")
            self.assertEqual(u_p2["items"][-1]["tmdb_id"], "900180")

            # 深分页：count=90 第 7 页（541..630）与 count=60 第 10 页（541..600）均不被 25 页上限截断
            res_p7 = pt_scheduler.discover_media(
                store, provider="douban", media_type="movie", year="2025",
                page=7, count=90, subscribe_checker=lambda *_: False,
            )
            self.assertEqual(res_p7["total"], 90)
            self.assertEqual(res_p7["items"][0]["tmdb_id"], "900541")
            self.assertEqual(res_p7["items"][-1]["tmdb_id"], "900630")

            res_p10 = pt_scheduler.discover_media(
                store, provider="douban", media_type="movie", year="2025",
                page=10, count=60, subscribe_checker=lambda *_: False,
            )
            self.assertEqual(res_p10["total"], 60)
            self.assertEqual(res_p10["items"][0]["tmdb_id"], "900541")
            self.assertEqual(res_p10["items"][-1]["tmdb_id"], "900600")

    def test_5_cooldown_progress_message_never_exceeds_denominator(self) -> None:
        msgs: list[dict] = []
        ok = core_probe._wait_circuit_cooldown(
            900,
            attempt=1,
            max_attempts=4,
            total_recoveries=5,
            max_total_recoveries=8,
            remaining_items=100,
            err_reason="HTTP 403",
            sleep_fn=lambda _s: None,
            on_progress=lambda p: msgs.append(p),
        )
        self.assertTrue(ok)
        self.assertEqual(len(msgs), 1)
        self.assertIn("第 1/4 次自动冷却退避（累计第 5/8 次）", msgs[0]["message"])
        self.assertNotIn("5/4", msgs[0]["message"])

    def test_6_discover_concurrent_same_query_is_thread_safe(self) -> None:
        import sys
        import threading
        from time import sleep
        import types

        pt_scheduler.clear_discover_stream_cache()
        self.addCleanup(pt_scheduler.clear_discover_stream_cache)

        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))

            def slow_subpage(*, sub_page: int, per_sub: int = 20, **_kw):
                sleep(0.02)
                if sub_page > 20:
                    return []
                base = (sub_page - 1) * 20
                return [
                    {
                        "tmdb_id": str(810000 + base + i),
                        "title": f"并发片{base + i}",
                        "year": "2025",
                        "rating": 8.3,
                        "genres": ["剧情"],
                    }
                    for i in range(1, 21)
                ]

            fake_douban_mod = types.ModuleType("app.chain.douban")
            fake_douban_mod.DoubanChain = lambda: object()  # type: ignore[attr-defined]
            orig_douban_mod = sys.modules.get("app.chain.douban")
            sys.modules["app.chain.douban"] = fake_douban_mod
            self.addCleanup(
                lambda: sys.modules.__setitem__("app.chain.douban", orig_douban_mod)
                if orig_douban_mod is not None
                else sys.modules.pop("app.chain.douban", None)
            )
            orig_fetch = pt_scheduler._fetch_discover_subpage
            pt_scheduler._fetch_discover_subpage = slow_subpage  # type: ignore[assignment]
            self.addCleanup(setattr, pt_scheduler, "_fetch_discover_subpage", orig_fetch)

            results: list[dict] = []
            errors: list[Exception] = []
            barrier = threading.Barrier(2)

            def _worker():
                try:
                    barrier.wait()
                    res = pt_scheduler.discover_media(
                        store, provider="douban", media_type="movie", year="2025",
                        page=1, count=60, subscribe_checker=lambda *_: False,
                    )
                    results.append(res)
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=_worker)
            t2 = threading.Thread(target=_worker)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

            self.assertEqual(errors, [])
            self.assertEqual(len(results), 2)
            # 两个并发请求必须均返回完整 60 条且结果完全一致、绝不误标 exhausted
            self.assertEqual(results[0]["total"], 60)
            self.assertEqual(results[1]["total"], 60)
            self.assertFalse(results[0]["exhausted"])
            self.assertFalse(results[1]["exhausted"])
            self.assertEqual(
                [x["tmdb_id"] for x in results[0]["items"]],
                [x["tmdb_id"] for x in results[1]["items"]],
            )
            # 随后第 2 页必须仍能正常拉取 60 条且与第 1 页 0 重复
            p2 = pt_scheduler.discover_media(
                store, provider="douban", media_type="movie", year="2025",
                page=2, count=60, subscribe_checker=lambda *_: False,
            )
            self.assertEqual(p2["total"], 60)
            self.assertEqual(
                len({x["tmdb_id"] for x in results[0]["items"]} & {x["tmdb_id"] for x in p2["items"]}),
                0,
            )

    def test_7_discover_heavy_filter_fills_90_and_reports_budget_status(self) -> None:
        import sys
        import types

        pt_scheduler.clear_discover_stream_cache()
        self.addCleanup(pt_scheduler.clear_discover_stream_cache)

        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            fake_douban_mod = types.ModuleType("app.chain.douban")
            fake_douban_mod.DoubanChain = lambda: object()  # type: ignore[attr-defined]
            orig_douban_mod = sys.modules.get("app.chain.douban")
            sys.modules["app.chain.douban"] = fake_douban_mod
            self.addCleanup(
                lambda: sys.modules.__setitem__("app.chain.douban", orig_douban_mod)
                if orig_douban_mod is not None
                else sys.modules.pop("app.chain.douban", None)
            )
            orig_fetch = pt_scheduler._fetch_discover_subpage
            self.addCleanup(setattr, pt_scheduler, "_fetch_discover_subpage", orig_fetch)

            # A) 重过滤 5% 通过率（每子页 20 条仅 1 条 >=8.0）：单次 count=90 必须取满 90 部
            def sparse_5pct_subpage(*, sub_page: int, per_sub: int = 20, **_kw):
                if sub_page > 150:
                    return []
                base = (sub_page - 1) * 20
                return [
                    {
                        "tmdb_id": str(820000 + base + i),
                        "title": f"严选高分片{base + i}",
                        "year": "2025",
                        "rating": 8.6 if i == 1 else 6.2,
                        "genres": ["剧情"],
                    }
                    for i in range(1, 21)
                ]

            pt_scheduler._fetch_discover_subpage = sparse_5pct_subpage  # type: ignore[assignment]
            res90 = pt_scheduler.discover_media(
                store, provider="douban", media_type="movie", year="2025", min_rating=8.0,
                page=1, count=90, subscribe_checker=lambda *_: False,
            )
            self.assertEqual(res90["total"], 90)
            self.assertFalse(res90["truncated_by_budget"])
            self.assertFalse(res90["exhausted"])
            self.assertTrue(res90["has_more"])

            # B) 极稀疏（每 2 子页才 1 条达标，100 子页预算内仅 50 条 < 90）：显式返回 truncated_by_budget=True & has_more=True & exhausted=False
            pt_scheduler.clear_discover_stream_cache()

            def ultra_sparse_subpage(*, sub_page: int, per_sub: int = 20, **_kw):
                if sub_page > 300:
                    return []
                base = (sub_page - 1) * 20
                return [
                    {
                        "tmdb_id": str(830000 + base + i),
                        "title": f"极稀疏片{base + i}",
                        "year": "2025",
                        "rating": 8.8 if (sub_page % 2 == 1 and i == 1) else 5.5,
                        "genres": ["剧情"],
                    }
                    for i in range(1, 21)
                ]

            pt_scheduler._fetch_discover_subpage = ultra_sparse_subpage  # type: ignore[assignment]
            res_budget = pt_scheduler.discover_media(
                store, provider="douban", media_type="movie", year="2025", min_rating=8.0,
                page=1, count=90, subscribe_checker=lambda *_: False,
            )
            self.assertEqual(res_budget["total"], 50)
            self.assertFalse(res_budget["exhausted"])
            self.assertTrue(res_budget["has_more"])
            self.assertTrue(res_budget["truncated_by_budget"])

    def test_8_active_stream_never_evicted_by_ttl_or_capacity_and_frontend_consumes_budget_flags(self) -> None:
        pt_scheduler.clear_discover_stream_cache()
        self.addCleanup(pt_scheduler.clear_discover_stream_cache)

        t0 = 1_760_000_000.0
        k0 = ("douban", "movie", "score", 8.0, "", "", "2025", ())
        s0 = pt_scheduler._get_or_create_discover_stream(k0, t0, acquire_ref=True)
        try:
            with s0["lock"]:
                # 1) 持有 k0 锁时插入 17 个不同筛选条件：k0 绝不可被容量淘汰
                for i in range(1, 18):
                    ki = ("douban", "movie", "score", 8.0, "", "", str(2000 + i), ())
                    pt_scheduler._get_or_create_discover_stream(ki, t0 + i)
                s0_after_cap = pt_scheduler._get_or_create_discover_stream(k0, t0 + 20)
                self.assertIs(s0_after_cap, s0)

                # 2) 持有 k0 锁且超过 300s TTL：k0 绝不可被 TTL 过期替换
                s0_after_ttl = pt_scheduler._get_or_create_discover_stream(k0, t0 + 400.0)
                self.assertIs(s0_after_ttl, s0)
        finally:
            pt_scheduler._release_discover_stream(s0)

        # 3) 释放锁且超过 300s 后，空闲流正常可被 TTL 清理
        s0_new = pt_scheduler._get_or_create_discover_stream(k0, float(s0["ts"]) + 400.0)
        self.assertIsNot(s0_new, s0)

        # 4) 前端 PtScheduleTab.vue 消费 truncated_by_budget / has_more / exhausted 并自动续拉+提供手动续拉入口
        vue_text = (
            Path(__file__).resolve().parents[1]
            / "plugins.v3"
            / "pt115orchestrator"
            / "src"
            / "PtScheduleTab.vue"
        ).read_text(encoding="utf-8")
        self.assertIn("truncated_by_budget", vue_text)
        self.assertIn("discoverHasMore", vue_text)
        self.assertIn("discoverExhausted", vue_text)
        self.assertIn("maxAutoContinue", vue_text)
        self.assertIn("继续加载本页", vue_text)


if __name__ == "__main__":
    unittest.main()
