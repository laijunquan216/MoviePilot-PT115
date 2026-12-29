"""v0.9.95 第三十三批回归测试：
1. 执行前探测门确定性拦截（不优于现库 / 纯 DV P5 / suspected / 假 4K 未命中规则）降级 KEEP_IN_PACKAGE 清出待处理，原因保留、manual_eligible=0、文件留在大包不动；
2. 暂缓类 blocked（prefetch_dst 失败、探测请求异常/无法获取流参数）保留在待处理，不误降级；
3. 存量对账 reconcile_blocked_steps_in_latest_screening 零请求自动清出历史探测门拦截残留（模拟 517 项场景），幂等且不误降级已执行或真待处理项；
4. O(1) 增量同步计数在四类 keep_code（not_better_than_library / duplicate_in_package / unrecognized_or_excluded / missing_unmatched）下均与全表 SQL 聚合 100% 等价。
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from time import time

from support import load_plugin


plugin_mod, _ = load_plugin()
core_config = plugin_mod.core_config
core_executor = plugin_mod.core_executor
core_jobs = plugin_mod.core_jobs
core_ledger = plugin_mod.core_ledger
core_probe = plugin_mod.core_probe


class _ProbeGateAdapter:
    def list_rule_groups(self):
        return [{"name": "默认规则", "rule_string": "(!DOLBY | HDR) & CNSUB"}]

    def evaluate_priority(self, name, *, description="", rule_group="", **kwargs):
        text = f"{name} {description}".upper()
        if ("2160P" in text or "4K" in text) and "HDR" in text:
            return {"rule_group": rule_group, "rank": 1, "pri_order": 1, "label": "P1"}
        return None

    def recommend_target(self, source_path, rec, **kwargs):
        return {"target_path": f"/影视资源/电视剧/测试剧/Season 1/{PurePosixPath(source_path).name}"}

    def scrape_strm(self, local_strm_path, recognition):
        return {"scraped": True}


class Batch33ProbeGateClearPendingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin_mod.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.cfg = core_config.CoreLoopConfig(
            u115_storage="u115-test",
            u115_library_roots=["/影视资源"],
            local_strm_root=str(self.root / "strm"),
            strm_helper_origin="http://127.0.0.1:8000",
            priority_rule_group="默认规则",
            real_115_write_enabled=True,
        )
        self.now = int(time() * 1000)

    def _seed_screen_job(self, items_spec: list[tuple[str, str, str, str, int]]) -> str:
        """items_spec: [(oid, work_key, media_type, decision, executed)]"""
        job = core_jobs.create_job(self.store, "package_screen")
        jid = job["job_id"]
        rows = []
        for idx, (oid, wk, mt, dec, ex) in enumerate(items_spec):
            ij = json.dumps({
                "object_id": oid,
                "work_key": wk,
                "media_type": mt,
                "decision": dec,
                "executed": bool(ex),
                "manual_eligible": dec in ("ADD", "UPGRADE"),
                "probe_verified": True,
                "source_path": f"/电视剧大包/{oid}.mkv",
                "target": {"target_path": f"/影视资源/电视剧/{oid}.mkv"} if dec in ("ADD", "UPGRADE") else None,
                "reason": "命中 P1",
            }, ensure_ascii=False)
            rows.append((jid, idx, oid, f"/电视剧大包/{oid}.mkv", wk, mt, oid, dec, ex, "", 0, 1, 1, oid, ij))
        with self.store.write() as db:
            core_jobs._ensure_jobs_ddl(db, self.store)
            db.executemany("INSERT INTO core_screen_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            db.execute(
                "UPDATE core_jobs SET status='done', result_json=? WHERE job_id=?",
                (json.dumps({"items_materialized": True, "summary": {}, "keep_filter_counts": {}, "probe_counts": {}}), jid),
            )
        return jid

    def _assert_summary_matches_full_sql(self, jid: str) -> None:
        work_id_expr = """(
            CASE
              WHEN work_key = '' THEN NULL
              WHEN media_type = 'tv' AND work_key LIKE 'tv:%' AND instr(substr(work_key, 4), ':') > 0
                THEN substr(work_key, 1, instr(substr(work_key, 4), ':') + 2)
              ELSE work_key
            END
        )"""
        with self.store.read() as db:
            gt = dict(db.execute(
                f"""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN executed=1 THEN 1 ELSE 0 END) AS executed,
                    SUM(CASE WHEN executed=0 AND decision='ADD' THEN 1 ELSE 0 END) AS add_c,
                    SUM(CASE WHEN executed=0 AND decision='UPGRADE' THEN 1 ELSE 0 END) AS upgrade,
                    SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' THEN 1 ELSE 0 END) AS keep_in_package,
                    SUM(CASE WHEN executed=0 AND decision IN ('ADD','UPGRADE') AND probe_verified=0 THEN 1 ELSE 0 END) AS pending_verify,
                    SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched' THEN 1 ELSE 0 END) AS k_miss,
                    SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched' AND probed=0 THEN 1 ELSE 0 END) AS k_miss_unp,
                    SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched' AND probed=1 THEN 1 ELSE 0 END) AS k_miss_p,
                    SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='duplicate_in_package' THEN 1 ELSE 0 END) AS k_dup,
                    SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='unrecognized_or_excluded' THEN 1 ELSE 0 END) AS k_unrec,
                    SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='not_better_than_library' THEN 1 ELSE 0 END) AS k_nb,
                    COUNT(DISTINCT {work_id_expr}) AS w_total,
                    COUNT(DISTINCT CASE WHEN executed=1 THEN {work_id_expr} END) AS w_exec,
                    COUNT(DISTINCT CASE WHEN executed=0 AND decision IN ('ADD','UPGRADE') THEN {work_id_expr} END) AS w_pend,
                    COUNT(DISTINCT CASE WHEN executed=0 AND decision='ADD' THEN {work_id_expr} END) AS w_add,
                    COUNT(DISTINCT CASE WHEN executed=0 AND decision='UPGRADE' THEN {work_id_expr} END) AS w_upg,
                    COUNT(DISTINCT CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' THEN {work_id_expr} END) AS w_keep
                FROM core_screen_items WHERE job_id=?
                """,
                (jid,),
            ).fetchone())
        j = core_jobs.get_job(self.store, jid, include_items=False)
        sm = j["result"]["summary"]
        kc = j["result"]["keep_filter_counts"]
        pc = j["result"]["probe_counts"]
        self.assertEqual(sm["total"], gt["total"])
        self.assertEqual(sm["executed"], gt["executed"])
        self.assertEqual(sm["add"], gt["add_c"])
        self.assertEqual(sm["upgrade"], gt["upgrade"])
        self.assertEqual(sm["keep_in_package"], gt["keep_in_package"])
        self.assertEqual(sm["pending_verify"], gt["pending_verify"])
        self.assertEqual(sm["keep_missing_no_rule"], gt["k_miss"])
        self.assertEqual(sm["keep_intra_dup"], gt["k_dup"])
        self.assertEqual(sm["keep_unrecognized_or_iso"], gt["k_unrec"])
        self.assertEqual(sm["keep_not_better"], gt["k_nb"])
        self.assertEqual(sm["total_works"], gt["w_total"])
        self.assertEqual(sm["executed_works"], gt["w_exec"])
        self.assertEqual(sm["pending_works"], gt["w_pend"])
        self.assertEqual(sm["add_works"], gt["w_add"])
        self.assertEqual(sm["upgrade_works"], gt["w_upg"])
        self.assertEqual(sm["keep_works"], gt["w_keep"])
        self.assertEqual(kc["KEEP_MISSING_NO_RULE"], gt["k_miss"])
        self.assertEqual(kc["KEEP_MISSING_UNPROBED"], gt["k_miss_unp"])
        self.assertEqual(kc["KEEP_MISSING_PROBED"], gt["k_miss_p"])
        self.assertEqual(kc["KEEP_INTRA_DUP"], gt["k_dup"])
        self.assertEqual(kc["KEEP_UNRECOGNIZED"], gt["k_unrec"])
        self.assertEqual(kc["KEEP_NOT_BETTER"], gt["k_nb"])
        self.assertEqual(pc["probed_missing"], gt["k_miss_p"])

    def test_1_live_probe_gate_all_reasons_demote_and_transient_probe_error_stays_pending(self) -> None:
        """端到端：执行前探测门拦截（不优于现库 / 纯 DV P5 / suspected / 假 4K 未命中）全部清出待处理，瞬时探测异常保留待处理。"""
        # 预先写入现库台账：tv:90001:S01E01 已有 2160p P1
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, season, episode,
                    object_id, provider_id, pickcode, sha1, size, cloud_path,
                    rule_group, priority_rank, priority_label, pri_order,
                    strm_path, strm_status, top_category, category, poster_url, original_name, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "tv:90001:S01E01", "tv", "90001", "神探狄仁杰", 2004, 1, 1,
                    "lib1", "lib1", "pclib1", "", 1000, "/影视资源/电视剧/神探狄仁杰 (2004)/Season 1/S01E01.2160p.mkv",
                    "默认规则", 1, "P1", 1, "/strm/1.strm", "present", "电视剧", "国产剧", "", "S01E01.mkv", self.now,
                ),
            )

        jid = self._seed_screen_job([
            ("warm0", "tv:90000:S01E01", "tv", "ADD", 0),
            ("oid_nb", "tv:90001:S01E01", "tv", "ADD", 0),     # 不优于现库 -> not_better_than_library
            ("oid_p5", "tv:90002:S01E01", "tv", "ADD", 0),     # 纯 DV P5 -> unrecognized_or_excluded
            ("oid_sus", "tv:90003:S01E01", "tv", "ADD", 0),    # suspected -> unrecognized_or_excluded
            ("oid_lowres", "tv:90004:S01E01", "tv", "ADD", 0),    # 假 4K 未命中 -> missing_unmatched (probed=1)
            ("oid_err", "tv:90005:S01E01", "tv", "ADD", 0),    # 瞬时探测失败（无法获取流参数）-> transient_defer 保留待处理
        ])
        # 先建立基线
        core_jobs.mark_screen_items_executed_incremental(
            self.store, [{"object_id": "warm0", "status": "done"}], run_id="r0", job_id=jid,
        )

        tasks = [
            {
                "object_id": "oid_nb", "provider_id": "oid_nb", "pickcode": "pcnb",
                "work_key": "tv:90001:S01E01", "media_type": "tv", "tmdb_id": "90001",
                "title": "神探狄仁杰3", "year": 2008, "season": 1, "episode": 1,
                "decision": "ADD", "probe_verified": True,
                "source_path": "/电视剧大包/oid_nb.2160p.HDR.mkv",
                "target": {"target_path": "/影视资源/电视剧/oid_nb.mkv"},
                "probe_info": {"resolution": 2160, "resolution_label": "4K/2160p", "codec": "hevc", "codec_tag": "x265", "dolby_vision": False, "pure_dv": False, "hdr": True, "has_chinese_sub": True},
            },
            {
                "object_id": "oid_p5", "provider_id": "oid_p5", "pickcode": "pcp5",
                "work_key": "tv:90002:S01E01", "media_type": "tv", "tmdb_id": "90002",
                "title": "纯P5剧", "year": 2025, "season": 1, "episode": 1,
                "decision": "ADD", "probe_verified": True,
                "source_path": "/电视剧大包/oid_p5.2160p.DV.HDR.mkv",
                "target": {"target_path": "/影视资源/电视剧/oid_p5.mkv"},
                "probe_info": {"resolution": 2160, "resolution_label": "4K/2160p", "codec": "hevc", "codec_tag": "x265", "dolby_vision": True, "dv_profile": 5, "dv_bl_signal_compatibility_id": 0, "pure_dv": True, "hdr": False, "has_chinese_sub": True},
            },
            {
                "object_id": "oid_sus", "provider_id": "oid_sus", "pickcode": "pcsus",
                "work_key": "tv:90003:S01E01", "media_type": "tv", "tmdb_id": "90003",
                "title": "疑似剧", "year": 2025, "season": 1, "episode": 1,
                "decision": "ADD", "confidence": "suspected", "probe_verified": True,
                "source_path": "/电视剧大包/oid_sus.2160p.HDR.mkv",
                "target": {"target_path": "/影视资源/电视剧/oid_sus.mkv"},
                "probe_info": {"resolution": 2160, "resolution_label": "4K/2160p", "codec": "hevc", "codec_tag": "x265", "dolby_vision": False, "pure_dv": False, "hdr": True, "has_chinese_sub": True},
            },
            {
                "object_id": "oid_lowres", "provider_id": "oid_lowres", "pickcode": "pcf4k",
                "work_key": "tv:90004:S01E01", "media_type": "tv", "tmdb_id": "90004",
                "title": "假4K剧", "year": 2025, "season": 1, "episode": 1,
                "decision": "ADD", "probe_verified": True,
                "source_path": "/电视剧大包/oid_lowres.2160p.HDR.mkv",
                "target": {"target_path": "/影视资源/电视剧/oid_lowres.mkv"},
                "probe_info": {"resolution": 720, "resolution_label": "720p", "codec": "h264", "codec_tag": "x264", "dolby_vision": False, "pure_dv": False, "hdr": False, "has_chinese_sub": True},
            },
            {
                "object_id": "oid_err", "provider_id": "oid_err", "pickcode": "pcerr",
                "work_key": "tv:90005:S01E01", "media_type": "tv", "tmdb_id": "90005",
                "title": "探测超时剧", "year": 2025, "season": 1, "episode": 1,
                "decision": "ADD", "probe_verified": False,
                "source_path": "/电视剧大包/oid_err.2160p.HDR.mkv",
                "target": {"target_path": "/影视资源/电视剧/oid_err.mkv"},
            },
        ]

        initial_files = {t["source_path"]: {"fileid": t["object_id"], "pickcode": t["pickcode"], "size": 1000} for t in tasks}
        storage = core_executor.SandboxCloudStorage(initial_files)
        storage.is_real_storage = True

        def _fake_probe_fn(payload):
            if payload.get("pickcode") == "pcerr":
                raise RuntimeError("115 临时连接超时")
            for t in tasks:
                if t["pickcode"] == payload.get("pickcode") and t.get("probe_info"):
                    return dict(t["probe_info"])
            raise RuntimeError("no probe")

        res = core_executor.execute_core_tasks(
            self.store, tasks, self.cfg, _ProbeGateAdapter(),
            storage=storage, dry_run=False, pre_exec_probe=True, pre_exec_probe_fn=_fake_probe_fn, now=self.now,
        )
        by_oid = {s["object_id"]: s for s in res["steps"]}
        self.assertEqual(by_oid["oid_nb"]["block_kind"], "probe_gate")
        self.assertEqual(by_oid["oid_nb"]["demote_keep_code"], "not_better_than_library")
        self.assertEqual(by_oid["oid_p5"]["block_kind"], "probe_gate")
        self.assertEqual(by_oid["oid_p5"]["demote_keep_code"], "unrecognized_or_excluded")
        self.assertEqual(by_oid["oid_sus"]["block_kind"], "probe_gate")
        self.assertEqual(by_oid["oid_sus"]["demote_keep_code"], "unrecognized_or_excluded")
        self.assertEqual(by_oid["oid_lowres"]["block_kind"], "probe_gate")
        self.assertEqual(by_oid["oid_lowres"]["demote_keep_code"], "missing_unmatched")
        self.assertEqual(by_oid["oid_err"]["block_kind"], "transient_defer")

        # 走 O(1) 增量同步
        core_jobs.mark_screen_items_executed_incremental(self.store, res["steps"], run_id=res["run_id"], job_id=jid)

        # 验证 PENDING 仅剩瞬时探测失败的 oid_err
        pending = core_jobs.query_screen_items_page(self.store, jid, view="PENDING", page=1, page_size=50)
        self.assertEqual([it["object_id"] for it in pending["items"]], ["oid_err"])

        # 验证 4 个确定性拦截项均落入 KEEP_IN_PACKAGE 对应子类且 manual_eligible=False、原因保留、未标 executed
        keep = core_jobs.query_screen_items_page(self.store, jid, view="KEEP_IN_PACKAGE", page=1, page_size=50)
        k_by_oid = {it["object_id"]: it for it in keep["items"]}
        self.assertEqual(set(k_by_oid.keys()), {"oid_nb", "oid_p5", "oid_sus", "oid_lowres"})
        self.assertEqual(k_by_oid["oid_nb"]["keep_reason_code"], "not_better_than_library")
        self.assertEqual(k_by_oid["oid_p5"]["keep_reason_code"], "unrecognized_or_excluded")
        self.assertEqual(k_by_oid["oid_sus"]["keep_reason_code"], "unrecognized_or_excluded")
        self.assertEqual(k_by_oid["oid_lowres"]["keep_reason_code"], "missing_unmatched")
        self.assertTrue(k_by_oid["oid_lowres"]["probed"])
        for oid in ("oid_nb", "oid_p5", "oid_sus", "oid_lowres"):
            self.assertFalse(k_by_oid[oid]["manual_eligible"])
            self.assertFalse(k_by_oid[oid]["executed"])
            self.assertIn("执行前探测门拦截", k_by_oid[oid]["reason"])

        # 验证 O(1) 计数与全表 SQL 100% 等价
        self._assert_summary_matches_full_sql(jid)

    def test_2_startup_reconcile_clears_517_backlog_idempotently_without_false_demotion(self) -> None:
        """存量对账：升级后自动清出历史持久化探测门拦截残留，不误伤真待处理、暂缓项与曾拦截后又执行成功的项。"""
        # 模拟：10 项历史探测门拦截（不优于现库）、2 项纯 DV 拦截、1 项暂缓类 blocked、1 项真待处理（无拦截记录）、1 项曾拦截后人工强迁成功
        specs = [("warm0", "tv:800:S01E01", "tv", "ADD", 1)]
        for i in range(10):
            specs.append((f"nb_{i}", f"tv:810:S01E{i+1:02d}", "tv", "ADD", 0))
        specs.append(("dv_1", "tv:811:S01E01", "tv", "ADD", 0))
        specs.append(("dv_2", "tv:811:S01E02", "tv", "ADD", 0))
        specs.append(("defer_1", "tv:812:S01E01", "tv", "ADD", 0))
        specs.append(("probe_err_1", "tv:812:S01E02", "tv", "ADD", 0))
        specs.append(("real_pending", "tv:813:S01E01", "tv", "ADD", 0))
        specs.append(("later_done", "tv:814:S01E01", "tv", "ADD", 0))
        jid = self._seed_screen_job(specs)
        # 建立基线（把 warm0 作为已执行项）
        core_jobs.mark_screen_items_executed_incremental(
            self.store, [{"object_id": "warm0", "status": "done"}], run_id="r-base", job_id=jid,
        )

        # 写入历史 core_execution_runs + core_execution_steps（完全模拟 v0.9.93/v0.9.94 遗留数据）
        with self.store.write() as db:
            core_executor._ensure_tables(db)
            db.execute(
                "INSERT INTO core_execution_runs(run_id, mode, status, total_steps, done_steps, failed_steps, rolled_back_steps, real_115_writes, created_at, updated_at) VALUES ('run-old-1','live','partial',15,1,14,0,1,100,100)"
            )
            step_rows = []
            order = 1
            for i in range(10):
                step_rows.append((
                    "run-old-1", order, f"nb_{i}", f"tv:810:S01E{i+1:02d}", "ADD", "blocked",
                    f"/电视剧大包/nb_{i}.mkv", f"/影视资源/电视剧/nb_{i}.mkv", "", "", "", 0,
                    "执行前探测门拦截：媒体探测（4K/2160p / x265 / 内封中字）后命中 P3，但不优于现库 4K/2160p（P3），留在原大包",
                    "", "", "", "", 100,
                ))
                order += 1
            for oid in ("dv_1", "dv_2"):
                step_rows.append((
                    "run-old-1", order, oid, "tv:811:S01E01", "ADD", "blocked",
                    f"/电视剧大包/{oid}.mkv", f"/影视资源/电视剧/{oid}.mkv", "", "", "", 0,
                    "执行前探测门拦截：媒体探测检出纯杜比视界无 HDR 基础层，触发排除项",
                    "", "", "", "", 100,
                ))
                order += 1
            # 暂缓类 1：prefetch 失败
            step_rows.append((
                "run-old-1", order, "defer_1", "tv:812:S01E01", "ADD", "blocked",
                "/电视剧大包/defer_1.mkv", "/影视资源/电视剧/defer_1.mkv", "", "", "", 0,
                "115 目标目录列举失败（已重试），暂缓移动以避免同名碰撞漏检: /影视资源/电视剧",
                "", "", "", "", 100,
            ))
            order += 1
            # 暂缓类 2：探测请求异常
            step_rows.append((
                "run-old-1", order, "probe_err_1", "tv:812:S01E02", "ADD", "blocked",
                "/电视剧大包/probe_err_1.mkv", "/影视资源/电视剧/probe_err_1.mkv", "", "", "", 0,
                "执行前强制探测未通过（无法确认真实流参数）：timeout",
                "", "", "", "", 100,
            ))
            order += 1
            # 曾拦截但后来又成功执行的项
            step_rows.append((
                "run-old-1", order, "later_done", "tv:814:S01E01", "ADD", "blocked",
                "/电视剧大包/later_done.mkv", "/影视资源/电视剧/later_done.mkv", "", "", "", 0,
                "执行前探测门拦截：媒体探测后命中 P3，但不优于现库",
                "", "", "", "", 100,
            ))
            order += 1
            step_rows.append((
                "run-old-1", order, "later_done", "tv:814:S01E01", "ADD", "done",
                "/电视剧大包/later_done.mkv", "/影视资源/电视剧/later_done.mkv", "", "", "/strm/ld.strm", 1,
                "", "", "", "", "", 200,
            ))
            db.executemany(
                "INSERT INTO core_execution_steps(run_id,step_order,object_id,work_key,decision,status,source_path,target_path,staging_path,old_cloud_path,strm_path,scraped,error,old_ledger_json,new_ledger_json,old_strm_path,old_strm_content,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                step_rows,
            )

        # 运行一次存量对账（模拟升级重启）
        r1 = core_executor.reconcile_blocked_steps_in_latest_screening(self.store)
        self.assertTrue(r1["reconciled"])
        self.assertEqual(r1["demoted_count"], 12)  # 10 nb + 2 dv，绝不误伤 defer_1 / probe_err_1 / real_pending / later_done
        self.assertEqual(r1["real_115_writes"], 0)

        pending = core_jobs.query_screen_items_page(self.store, jid, view="PENDING", page=1, page_size=50)
        pending_oids = {it["object_id"] for it in pending["items"]}
        self.assertEqual(pending_oids, {"defer_1", "probe_err_1", "real_pending", "later_done"})
        self._assert_summary_matches_full_sql(jid)

        # 第二次运行完全幂等，demoted_count == 0
        r2 = core_executor.reconcile_blocked_steps_in_latest_screening(self.store)
        self.assertFalse(r2["reconciled"])
        self.assertEqual(r2["demoted_count"], 0)
        self._assert_summary_matches_full_sql(jid)

    def test_3_targeted_rescan_path_validation_rejects_out_of_bounds(self) -> None:
        """定点重扫路径校验：只允许资源库根目录内的具体作品/季目录，拒绝越界、..、根本身、前缀伪造和空路径。"""
        roots = ["/影视资源"]
        self.assertEqual(
            core_ledger.validate_targeted_library_dir("/影视资源/电视剧/国产剧/神雕侠侣 (1995)/", roots),
            "/影视资源/电视剧/国产剧/神雕侠侣 (1995)",
        )
        self.assertEqual(
            core_ledger.derive_work_dir_from_cloud_path("/影视资源/电视剧/国产剧/神雕侠侣 (1995)/Season 1/S01E09.mkv", roots),
            "/影视资源/电视剧/国产剧/神雕侠侣 (1995)",
        )
        for bad in (
            "",
            "影视资源/电视剧/神雕侠侣",
            "/",
            "/影视资源",
            "/影视资源/",
            "/影视资源/../电视剧大包/神雕侠侣",
            "/影视资源/电视剧/../../etc",
            "/影视资源2/电视剧/神雕侠侣",
            "/电视剧大包/神雕侠侣 (1995)",
        ):
            with self.assertRaises(ValueError, msg=f"应拒绝非法路径: {bad!r}"):
                core_ledger.validate_targeted_library_dir(bad, roots)

    def test_4_targeted_rescan_scans_only_target_dir_persists_ledger_and_repairs_strm(self) -> None:
        """定点重扫端到端：只触及指定作品目录、不触碰全库其他作品、缺失集入账本并生成 STRM 与触发刮削、越界返回 422。"""
        from unittest.mock import patch

        plugin = plugin_mod.PT115Orchestrator()
        plugin.get_data_path = lambda: str(self.root)  # type: ignore[method-assign]
        plugin.get_state = lambda: True  # type: ignore[method-assign]
        plugin._initialized = True

        # 写入核心配置与已有台账（含：其他作品 movie:1001，以及神雕侠侣已有 E09 带现有 STRM）
        core_config.save_core_config(self.store, self.cfg.to_dict())
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            existing_strm_e09 = self.root / "strm" / "电视剧" / "国产剧" / "神雕侠侣 (1995)" / "Season 1" / "神雕侠侣 - S01E09.strm"
            existing_strm_e09.parent.mkdir(parents=True, exist_ok=True)
            existing_strm_e09.write_text("http://127.0.0.1:8000/d?pickcode=pc909", encoding="utf-8")
            db.executemany(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, season, episode,
                    object_id, provider_id, pickcode, sha1, size, cloud_path,
                    rule_group, priority_rank, priority_label, pri_order,
                    strm_path, strm_status, top_category, category, poster_url, original_name, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                [
                    (
                        "movie:1001", "movie", "1001", "无间道", 2002, None, None,
                        "m1001", "m1001", "pcm1001", "", 2000, "/影视资源/电影/华语电影/无间道 (2002)/无间道.mkv",
                        "默认规则", 1, "P1", 1, "/strm/m1001.strm", "present", "电影", "华语电影", "", "无间道.mkv", self.now,
                    ),
                    (
                        "tv:6688:S01E09", "tv", "6688", "神雕侠侣", 1995, 1, 9,
                        "ep909", "ep909", "pc909", "", 1000, "/影视资源/电视剧/国产剧/神雕侠侣 (1995)/Season 1/神雕侠侣 - S01E09.mkv",
                        "默认规则", 1, "P1", 1, str(existing_strm_e09), "present", "电视剧", "国产剧", "", "S01E09.mkv", self.now,
                    ),
                ],
            )
        # 关闭临时写锁，让 plugin._writable_store() 可接管同一 sqlite 文件
        self.store.stop()
        try:
            # 1) 越界路径被 HTTP 422 拒绝
            HTTPException = plugin_mod.HTTPException
            with self.assertRaises(HTTPException) as ctx:
                plugin.rescan_core_library_dir({"target_dir": "/电视剧大包/神雕侠侣 (1995)", "async_mode": False})
            self.assertEqual(ctx.exception.status_code, 422)

            # 2) 定点重扫神雕侠侣：只扫描指定单个目录（checkpoint_store=None），补入缺失 E01/E02 到账本并生成 STRM + 刮削
            target_dir = "/影视资源/电视剧/国产剧/神雕侠侣 (1995)"
            captured_scan_args: dict = {}
            scraped_paths: list[str] = []

            def _fake_scan_live(storage_id, roots, **kwargs):
                captured_scan_args["roots"] = list(roots)
                captured_scan_args["checkpoint_store"] = kwargs.get("checkpoint_store")
                captured_scan_args["resume"] = kwargs.get("resume")
                files = [
                    {
                        "kind": "file",
                        "object_id": "ep901",
                        "provider_id": "ep901",
                        "pickcode": "pc901",
                        "size": 1000,
                        "path": f"{target_dir}/Season 1/神雕侠侣 - S01E01.mkv",
                    },
                    {
                        "kind": "file",
                        "object_id": "ep902",
                        "provider_id": "ep902",
                        "pickcode": "pc902",
                        "size": 1000,
                        "path": f"{target_dir}/Season 1/神雕侠侣 - S01E02.mkv",
                    },
                    {
                        "kind": "file",
                        "object_id": "ep909",
                        "provider_id": "ep909",
                        "pickcode": "pc909",
                        "size": 1000,
                        "path": f"{target_dir}/Season 1/神雕侠侣 - S01E09.mkv",
                    },
                ]
                return files, {"scanned_dirs": 2, "scanned_files": 3, "video_files": 3, "failed_dirs": [], "complete": True, "reason": ""}

            class _FakeAdapter:
                def recognize(self, path):
                    ep = 1 if "S01E01" in path else (2 if "S01E02" in path else 9)
                    return {
                        "media_type": "tv", "tmdb_id": "6688", "title": "神雕侠侣", "year": 1995,
                        "season": 1, "episode": ep, "category": "国产剧", "confidence": "confirmed",
                    }
                def evaluate_priority(self, name, **kwargs):
                    return {"rule_group": "默认规则", "rank": 1, "pri_order": 1, "label": "P1"}
                def scrape_strm(self, strm_path, payload):
                    scraped_paths.append(strm_path)
                    return {"scraped": True}

            with patch.object(core_ledger, "scan_115_roots_live", side_effect=_fake_scan_live), \
                 patch.object(plugin_mod.core_mp_adapter, "MPNativeAdapter", return_value=_FakeAdapter()):
                res = plugin.rescan_core_library_dir({
                    "target_dir": target_dir,
                    "repair_strm": True,
                    "async_mode": False,
                })

            # 验证只扫描了目标单个目录，未触碰全库断点
            self.assertEqual(captured_scan_args["roots"], [target_dir])
            self.assertIsNone(captured_scan_args["checkpoint_store"])
            self.assertFalse(captured_scan_args["resume"])
            self.assertTrue(res["targeted"])
            self.assertEqual(res["target_dir"], target_dir)
            self.assertEqual(res["indexed"], 3)
            # 仅缺失的 E01、E02 触发补 STRM 与刮削（已有 E09 跳过不重复写）
            self.assertEqual(res["repair"]["repaired"], 2)
            self.assertEqual(res["repair"]["scraped"], 2)
            self.assertEqual(len(scraped_paths), 2)

            # 验证数据库：movie:1001 完好保留（未被 prune）、E01/E02 已入账本且本地 STRM 文件存在
            self.store.start()
            with self.store.read() as db:
                rows = {r["work_key"]: dict(r) for r in db.execute("SELECT * FROM core_library_ledger").fetchall()}
            self.assertIn("movie:1001", rows)
            for wk in ("tv:6688:S01E01", "tv:6688:S01E02", "tv:6688:S01E09"):
                self.assertIn(wk, rows)
                self.assertEqual(rows[wk]["strm_status"], "present")
                self.assertTrue(Path(rows[wk]["strm_path"]).is_file())
        finally:
            self.store.start()


if __name__ == "__main__":
    unittest.main()
