"""第三十五批（v0.9.97）回归测试：
1. 留在原大包折叠视图一页展示全部原因组 + 组内按需加载（其他视图平铺分页不变）；
2. PT 自动化站点流量按统计起点/时间窗准确聚合（消除 tt.added_at 误过滤与 pt_cleanup_runs 口径撕裂）；
3. 计费下载无促销证据不打五折、估算明确标注、免费+计费+未知 严格等于总下载。
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

import support

ROOT = Path(__file__).resolve().parents[1]


class Batch35KeepFoldPtStatsAndBillingClosureTest(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin_mod = support.load_plugin()[0]
        self.core_jobs = self.plugin_mod.core_jobs
        self.pt_pipeline = self.plugin_mod.pt_pipeline
        self.moviepilot = self.plugin_mod.moviepilot
        self.Store = self.plugin_mod.Store

    def test_1_keep_reason_groups_no_outer_pagination_and_on_demand_chunk_load(self) -> None:
        """留在原大包折叠视图返回全部原因组（不外部分页），展开组内按 100 项分页按需加载，待处理分页不变。"""
        with TemporaryDirectory() as td:
            st = self.Store(Path(td) / "keep_fold.db")
            st.start()
            try:
                items = []
                # 1. 待处理 ADD 15 项（验证非折叠视图分页语义不变）
                for i in range(1, 16):
                    items.append({
                        "object_id": f"add-{i}",
                        "name": f"AddMovie.{i}.2024.2160p.mkv",
                        "source_path": f"/大包/AddMovie.{i}.2024.2160p.mkv",
                        "work_key": f"movie:{1000 + i}",
                        "media_type": "movie",
                        "title": f"新增电影{i}",
                        "decision": "ADD",
                        "executed": False,
                        "reason": "命中 P1",
                    })
                # 2. 未识别/规则排除 260 项：
                #    - 蓝光原盘 125 项（两种原始文案应统一归并到同一蓝光原因组）
                #    - 影视身份未确认 115 项
                #    - 纯杜比视界 P5 20 项
                for i in range(1, 126):
                    items.append({
                        "object_id": f"iso-{i}",
                        "name": f"Disc.{i}.iso" if i % 2 == 0 else f"Disc.{i}.mkv",
                        "source_path": f"/大包/Disc.{i}",
                        "work_key": "",
                        "media_type": "",
                        "title": f"原盘{i}",
                        "decision": "KEEP_IN_PACKAGE",
                        "keep_reason_code": "unrecognized_or_excluded",
                        "manual_eligible": False,
                        "executed": False,
                        "reason": "蓝光原盘已排除（!BLU）" if i % 2 else "检测到 .iso 文件，留在原大包",
                    })
                for i in range(1, 116):
                    items.append({
                        "object_id": f"unrec-{i}",
                        "name": f"Unknown.{i}.mkv",
                        "source_path": f"/大包/Unknown.{i}.mkv",
                        "work_key": "",
                        "media_type": "",
                        "title": f"未识别{i}",
                        "decision": "KEEP_IN_PACKAGE",
                        "keep_reason_code": "unrecognized_or_excluded",
                        "manual_eligible": False,
                        "executed": False,
                        "reason": "影视身份未确认，留在原大包",
                    })
                for i in range(1, 21):
                    items.append({
                        "object_id": f"dv-{i}",
                        "name": f"PureDV.{i}.mkv",
                        "source_path": f"/大包/PureDV.{i}.mkv",
                        "work_key": f"movie:{9000 + i}",
                        "media_type": "movie",
                        "title": f"纯杜比{i}",
                        "decision": "KEEP_IN_PACKAGE",
                        "keep_reason_code": "unrecognized_or_excluded",
                        "manual_eligible": False,
                        "executed": False,
                        "reason": "纯杜比视界 P5（无 HDR 兼容层），留在原大包",
                    })

                created = self.core_jobs.create_job(st, "package_screen")
                job_id = created["job_id"]
                self.core_jobs.finish_job(
                    st,
                    job_id,
                    status="done",
                    phase="done",
                    progress={},
                    result={
                        "items": items,
                        "summary": {"total": len(items), "add": 15, "upgrade": 0, "keep_in_package": 260},
                    },
                )

                # 折叠视图一次性拿到全部 3 个原因分组（不外部分页）
                rg = self.core_jobs.query_screen_reason_groups(st, job_id, view="KEEP_UNRECOGNIZED")
                self.assertEqual(rg["total_groups"], 3)
                self.assertEqual(rg["total_items"], 260)
                by_reason = {g["reason"]: g for g in rg["groups"]}
                bluray_label = "蓝光原盘已排除（.iso / !BLU 规则排除），留在原大包"
                self.assertEqual(by_reason[bluray_label]["item_count"], 125)
                self.assertEqual(by_reason["影视身份未确认，留在原大包"]["item_count"], 115)
                self.assertEqual(by_reason["纯杜比视界 P5（无 HDR 兼容层），留在原大包"]["item_count"], 20)

                # 展开「蓝光原盘」组按需加载：第 1 批 100 项，第 2 批剩余 25 项
                p1 = self.core_jobs.query_screen_items_page(
                    st, job_id, view="KEEP_UNRECOGNIZED", reason_group=bluray_label, page=1, page_size=100, group_by_work=True,
                )
                p2 = self.core_jobs.query_screen_items_page(
                    st, job_id, view="KEEP_UNRECOGNIZED", reason_group=bluray_label, page=2, page_size=100, group_by_work=True,
                )
                self.assertEqual(p1["total"], 125)
                self.assertEqual(p1["total_pages"], 2)
                self.assertEqual(len(p1["items"]), 100)
                self.assertEqual(len(p2["items"]), 25)
                all_ids = {it["object_id"] for it in p1["items"]} | {it["object_id"] for it in p2["items"]}
                self.assertEqual(len(all_ids), 125)
                self.assertTrue(all(oid.startswith("iso-") for oid in all_ids))

                # 待处理（PENDING）平铺分页保持原样
                pend_p1 = self.core_jobs.query_screen_items_page(
                    st, job_id, view="PENDING", page=1, page_size=10, group_by_work=True,
                )
                self.assertEqual(pend_p1["total"], 15)
                self.assertEqual(pend_p1["total_pages"], 2)
                self.assertEqual(len(pend_p1["items"]), 10)

                # 前端模板契约校验：折叠视图走 /core/screen/reason-groups 且隐藏外部分页栏，展开组内有「加载更多」
                vue_src = (ROOT / "plugins.v3/pt115orchestrator/src/CoreScreeningTab.vue").read_text(encoding="utf-8")
                self.assertIn("/core/screen/reason-groups", vue_src)
                self.assertIn("折叠视图（不分页）", vue_src)
                self.assertIn("加载更多", vue_src)
            finally:
                st.stop()

    def test_2_pt_site_stats_respects_baseline_and_aligns_cleanup_window(self) -> None:
        """PT 站点流量聚合不被旧/零/秒级 tt.added_at 误过滤，清理释放空间与任务使用同一时间窗。"""
        with TemporaryDirectory() as td:
            st = self.Store(Path(td) / "pt_stats.db")
            st.start()
            try:
                now_ms = int(time.time() * 1000)
                day_ms = 86400 * 1000
                baseline_ms = now_ms - 6 * day_ms  # 统计起点：6 天前
                old_ms = now_ms - 12 * day_ms      # 起点之前：12 天前
                recent_2d = now_ms - 2 * day_ms    # 近 7 天内：2 天前
                recent_4d = now_ms - 4 * day_ms    # 起点之后：4 天前
                old_sec = int(old_ms // 1000)      # 模拟秒级时间戳

                with st.write() as db:
                    # 1. 真正的历史旧种（tt.added_at 与 pt.created_at 都在起点之前）-> 应被起点排除
                    db.execute(
                        "INSERT INTO torrent_tasks(id, downloader, info_hash, generation, title, status, last_seen, added_at) VALUES (1, 'qb', 'h_old', 1, '旧种', 'COMPLETE', ?, ?)",
                        (old_ms, old_ms),
                    )
                    db.execute(
                        """INSERT INTO pt_pipeline_tasks(
                            pipeline_id, downloader, info_hash, torrent_task_id, site_name, tracker_host,
                            state, total_bytes, downloaded_bytes, uploaded_bytes, estimated_pt_bytes, created_at, updated_at
                        ) VALUES ('pt:qb:h_old', 'qb', 'h_old', 1, '天空', 'tracker.hdsky.me',
                                  'TORRENT_CLEANED', 50000, 50000, 10000, 0, ?, ?)""",
                        (old_ms, old_ms),
                    )
                    # 2. 起点后入队的任务 A：tt.added_at 为 0（旧 SQL COALESCE(0, pt.created_at)=0 会误删）
                    db.execute(
                        "INSERT INTO torrent_tasks(id, downloader, info_hash, generation, title, status, last_seen, added_at) VALUES (2, 'qb', 'h_zero', 1, '零时间', 'COMPLETE', ?, 0)",
                        (recent_4d,),
                    )
                    db.execute(
                        """INSERT INTO pt_pipeline_tasks(
                            pipeline_id, downloader, info_hash, torrent_task_id, site_name, tracker_host,
                            state, total_bytes, downloaded_bytes, uploaded_bytes, estimated_pt_bytes, created_at, updated_at
                        ) VALUES ('pt:qb:h_zero', 'qb', 'h_zero', 2, '春天', 'springsunday.net',
                                  'TORRENT_CLEANED', 100000, 100000, 20000, 0, ?, ?)""",
                        (recent_4d, recent_4d),
                    )
                    # 3. 起点后入队的任务 B：tt.added_at 是老旧/秒级时间，但 pt.created_at 在起点之后
                    db.execute(
                        "INSERT INTO torrent_tasks(id, downloader, info_hash, generation, title, status, last_seen, added_at) VALUES (3, 'qb', 'h_sec', 1, '秒时间', 'COMPLETE', ?, ?)",
                        (recent_2d, old_sec),
                    )
                    db.execute(
                        """INSERT INTO pt_pipeline_tasks(
                            pipeline_id, downloader, info_hash, torrent_task_id, site_name, tracker_host,
                            state, total_bytes, downloaded_bytes, uploaded_bytes, estimated_pt_bytes, created_at, updated_at
                        ) VALUES ('pt:qb:h_sec', 'qb', 'h_sec', 3, '观众', 'audiences.me',
                                  'TORRENT_CLEANED', 200000, 0, 40000, 0, ?, ?)""",
                        (recent_2d, recent_2d),
                    )
                    # 4. 清理记录：1 条在起点前（50000B），1 条在起点后（250000B）
                    db.execute(
                        "INSERT INTO pt_cleanup_runs(run_id, phase, mode, status, logical_bytes, freed_bytes, created_at) VALUES ('run-old', 'full', 'live', 'done', 50000, 50000, ?)",
                        (old_ms,),
                    )
                    db.execute(
                        "INSERT INTO pt_cleanup_runs(run_id, phase, mode, status, logical_bytes, freed_bytes, created_at) VALUES ('run-new', 'full', 'live', 'done', 250000, 250000, ?)",
                        (recent_2d,),
                    )

                self.pt_pipeline.reset_stats_baseline(st, since_ms=baseline_ms)

                # 全部时间（受统计起点约束）：包含任务 2 + 3（排除 1），清理释放仅计 250000（不含旧 50000）
                s_base = self.pt_pipeline.get_site_contribution_stats(st, days=0)
                self.assertEqual(s_base["summary"]["site_count"], 2)
                self.assertEqual(s_base["summary"]["task_count"], 2)
                # 任务 3 已 TORRENT_CLEANED 且 downloaded_bytes=0 时回补 total_bytes=200000 -> 总下载 300000 >= 释放 250000
                self.assertEqual(s_base["summary"]["downloaded_bytes"], 300000)
                self.assertEqual(s_base["summary"]["uploaded_bytes"], 60000)
                self.assertAlmostEqual(s_base["summary"]["overall_ratio"], 0.2, places=3)
                self.assertEqual(s_base["summary"]["actual_freed_bytes"], 250000)
                self.assertLessEqual(s_base["summary"]["actual_freed_bytes"], s_base["summary"]["downloaded_bytes"])

                # 近 3 天切换：只含 2 天前的任务 3（200000 下载 / 40000 上传）与 2 天前的清理（250000）
                s_3d = self.pt_pipeline.get_site_contribution_stats(st, days=3)
                self.assertEqual(s_3d["summary"]["task_count"], 1)
                self.assertEqual(s_3d["summary"]["downloaded_bytes"], 200000)
                self.assertEqual(s_3d["summary"]["actual_freed_bytes"], 250000)

                # 清除统计起点恢复全部历史：3 站 3 任务，下载 350000，释放 300000
                self.pt_pipeline.reset_stats_baseline(st, since_ms=0)
                s_all = self.pt_pipeline.get_site_contribution_stats(st, days=0)
                self.assertEqual(s_all["summary"]["site_count"], 3)
                self.assertEqual(s_all["summary"]["task_count"], 3)
                self.assertEqual(s_all["summary"]["downloaded_bytes"], 350000)
                self.assertEqual(s_all["summary"]["uploaded_bytes"], 70000)
                self.assertEqual(s_all["summary"]["actual_freed_bytes"], 300000)
            finally:
                st.stop()

    def test_3_billing_closure_and_no_unverified_half_discount(self) -> None:
        """无促销证据绝不打五折；确认优惠计入减免；全站与汇总严格满足 免费 + 计费 + 未知 == 总下载。"""
        with TemporaryDirectory() as td:
            st = self.Store(Path(td) / "billing.db")
            st.start()
            try:
                now_ms = int(time.time() * 1000)
                with st.write() as db:
                    # 1. 复现馒头 2 种子：总下载 7.99GB，pt_usage.multiplier_ppm=NULL & attribution='unknown'，
                    #    且历史 pt_pipeline_tasks.estimated_pt_bytes 误存为 50%，mp_observations 无 multiplier_ppm
                    db.execute(
                        "INSERT INTO torrent_tasks(id, downloader, info_hash, generation, title, status, last_seen, added_at) VALUES (10, 'qb', 'mt_1', 1, '馒头1', 'COMPLETE', ?, ?)",
                        (now_ms, now_ms),
                    )
                    db.execute(
                        "INSERT INTO download_samples(id, task_id, observed_at, revision, status, total_bytes, downloaded_bytes) VALUES (100, 10, ?, 1, 'COMPLETE', 3792000000, 3792000000)",
                        (now_ms,),
                    )
                    db.execute(
                        "INSERT INTO pt_usage(sample_id, site_name, counted_bytes, multiplier_ppm, estimated_bytes, estimated_remainder, attribution) VALUES (100, '馒头', 3792000000, NULL, NULL, NULL, 'unknown')"
                    )
                    db.execute(
                        """INSERT INTO pt_pipeline_tasks(
                            pipeline_id, downloader, info_hash, torrent_task_id, site_name, tracker_host,
                            state, total_bytes, downloaded_bytes, uploaded_bytes, estimated_pt_bytes, created_at, updated_at
                        ) VALUES ('pt:qb:mt_1', 'qb', 'mt_1', 10, '馒头', 'kp.m-team.cc',
                                  'SEEDING', 3792000000, 3792000000, 100000000, 1896000000, ?, ?)""",
                        (now_ms, now_ms),
                    )
                    # 同时验证 _compute_estimated_pt 在 multiplier_ppm=NULL 且 raw_volume_factor=0.5 时绝不无证据打五折
                    self.moviepilot.record(db, "dl:mt_2", {
                        "kind": "download", "history_id": 2002, "observed_at": now_ms, "occurred_at": now_ms,
                        "downloader": "qb", "info_hash": "mt_2", "multiplier_ppm": None, "raw_volume_factor": 0.5,
                        "site_name": "馒头",
                    }, "event")
                    est_mt2 = self.pt_pipeline._compute_estimated_pt(db, 11, "qb", "mt_2", 4198000000, count_ordinary_1x=True)
                    self.assertEqual(est_mt2, 0)
                    db.execute(
                        """INSERT INTO pt_pipeline_tasks(
                            pipeline_id, downloader, info_hash, torrent_task_id, site_name, tracker_host,
                            state, total_bytes, downloaded_bytes, uploaded_bytes, estimated_pt_bytes, created_at, updated_at
                        ) VALUES ('pt:qb:mt_2', 'qb', 'mt_2', NULL, '馒头', 'kp.m-team.cc',
                                  'SEEDING', 4198000000, 4198000000, 200000000, 2099000000, ?, ?)""",
                        (now_ms, now_ms),
                    )

                    # 2. 有明确 50% 优惠证据（multiplier_ppm=500000）的站点「春天」：总下载 1000 -> 计费(估算) 500 + 确认免费(含优惠减免) 500 = 1000
                    self.moviepilot.record(db, "dl:ct_50", {
                        "kind": "download", "history_id": 2003, "observed_at": now_ms, "occurred_at": now_ms,
                        "downloader": "qb", "info_hash": "ct_50", "multiplier_ppm": 500000, "raw_volume_factor": 0.5,
                        "site_name": "春天",
                    }, "event")
                    db.execute(
                        """INSERT INTO pt_pipeline_tasks(
                            pipeline_id, downloader, info_hash, torrent_task_id, site_name, tracker_host,
                            state, total_bytes, downloaded_bytes, uploaded_bytes, estimated_pt_bytes, created_at, updated_at
                        ) VALUES ('pt:qb:ct_50', 'qb', 'ct_50', NULL, '春天', 'springsunday.net',
                                  'SEEDING', 1000, 1000, 600, 500, ?, ?)""",
                        (now_ms, now_ms),
                    )

                    # 3. 明确 Free 站点「观众」（multiplier_ppm=0）：总下载 2000 -> 确认免费 2000, 计费 0, 未知 0
                    self.moviepilot.record(db, "dl:gz_free", {
                        "kind": "download", "history_id": 2004, "observed_at": now_ms, "occurred_at": now_ms,
                        "downloader": "qb", "info_hash": "gz_free", "multiplier_ppm": 0, "raw_volume_factor": 0.0,
                        "site_name": "观众",
                    }, "event")
                    db.execute(
                        """INSERT INTO pt_pipeline_tasks(
                            pipeline_id, downloader, info_hash, torrent_task_id, site_name, tracker_host,
                            state, total_bytes, downloaded_bytes, uploaded_bytes, estimated_pt_bytes, created_at, updated_at
                        ) VALUES ('pt:qb:gz_free', 'qb', 'gz_free', NULL, '观众', 'audiences.me',
                                  'SEEDING', 2000, 2000, 1500, 0, ?, ?)""",
                        (now_ms, now_ms),
                    )

                stats = self.pt_pipeline.get_site_contribution_stats(st, days=0)
                by_site = {s["site_name"]: s for s in stats["sites"]}

                # 馒头：无促销证据，绝不打五折 -> 免费 0 + 计费 0 + 未知 7,990,000,000 == 总下载
                mt = by_site["馒头"]
                self.assertEqual(mt["downloaded_bytes"], 7990000000)
                self.assertEqual(mt["confirmed_free_bytes"], 0)
                self.assertEqual(mt["billed_download_bytes"], 0)
                self.assertEqual(mt["unknown_promo_bytes"], 7990000000)
                self.assertFalse(mt["has_estimated_billing"])

                # 春天：有 50% 促销证据 -> 计费(估算) 500 + 确认免费(优惠减免) 500 + 未知 0 == 1000，明确标估算
                ct = by_site["春天"]
                self.assertEqual(ct["billed_download_bytes"], 500)
                self.assertEqual(ct["confirmed_free_bytes"], 500)
                self.assertEqual(ct["discount_waived_bytes"], 500)
                self.assertEqual(ct["unknown_promo_bytes"], 0)
                self.assertTrue(ct["has_estimated_billing"])

                # 观众：明确 Free
                gz = by_site["观众"]
                self.assertEqual(gz["confirmed_free_bytes"], 2000)
                self.assertEqual(gz["billed_download_bytes"], 0)
                self.assertEqual(gz["unknown_promo_bytes"], 0)
                self.assertFalse(gz["has_estimated_billing"])

                # 严格闭合断言：每个站点 & 全局汇总均满足 免费 + 计费 + 未知 == 总下载
                for s in stats["sites"]:
                    self.assertEqual(
                        s["confirmed_free_bytes"] + s["billed_download_bytes"] + s["unknown_promo_bytes"],
                        s["downloaded_bytes"],
                        f"site {s['site_name']} breakdown not closed",
                    )
                sm = stats["summary"]
                self.assertEqual(
                    sm["confirmed_free_bytes"] + sm["billed_download_bytes"] + sm["unknown_promo_bytes"],
                    sm["downloaded_bytes"],
                )
                self.assertTrue(sm["has_estimated_billing"])

                # 前端模板契约校验：估算明确标注「估算」且展示未知拆解
                vue_src = (ROOT / "plugins.v3/pt115orchestrator/src/PtSitesTab.vue").read_text(encoding="utf-8")
                self.assertIn("计费(估算)", vue_src)
                self.assertIn("计费下载(估算)", vue_src)
                self.assertIn("summary.unknown_promo_bytes", vue_src)
            finally:
                st.stop()


if __name__ == "__main__":
    unittest.main()
