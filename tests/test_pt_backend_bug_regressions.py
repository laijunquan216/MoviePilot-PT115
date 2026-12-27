"""2026-12-24 三个后端 bug 的回归测试。

1. save_pt_config 整表覆盖：局部保存把其他字段重置为默认值（保种 40h→168h）。
2. 清理门禁 g5 口径不一致：cloud_size 被同步回退覆盖后与核验详情打架，
   且失败文案只写「未确认云端文件」。
3. 严格核验无洗版放宽：洗版旧对象被判 FAILED 后从清理列表两区消失。
"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
pt_verifier = plugin.pt_verifier
qb = plugin.qb

NOW = 1796865000000


class PtBackendBugRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    # ---------- bug 1：配置局部保存不得重置其他字段 ----------

    def test_partial_config_save_preserves_other_fields(self):
        pt_pipeline.save_pt_config(self.store, {
            "min_seed_hours": 40,
            "cleanup_timing_policy": "after_seed",
            "schedule_enabled": True,
            "site_whitelist": ["春天"],
            "site_seed_rules": {"春天": {"min_seed_hours": 72}},
        })
        # 重置统计起点只传一个字段
        saved = pt_pipeline.save_pt_config(self.store, {"stats_since_ms": 123456})
        self.assertEqual(saved.min_seed_hours, 40)
        self.assertEqual(saved.stats_since_ms, 123456)
        self.assertTrue(saved.schedule_enabled)
        self.assertEqual(saved.site_whitelist, ["春天"])
        self.assertEqual(saved.site_seed_rules["春天"]["min_seed_hours"], 72)
        # 追片开关只传 1-2 个字段
        saved = pt_pipeline.save_pt_config(self.store, {"schedule_paused": False})
        self.assertEqual(saved.min_seed_hours, 40)
        self.assertFalse(saved.schedule_paused)
        # 落盘后重新加载同样保留
        loaded = pt_pipeline.load_pt_config(self.store)
        self.assertEqual(loaded.min_seed_hours, 40)
        self.assertEqual(loaded.stats_since_ms, 123456)

    def test_explicit_config_values_still_overwrite_and_clear(self):
        pt_pipeline.save_pt_config(self.store, {
            "min_seed_hours": 40,
            "site_whitelist": ["春天"],
        })
        # 显式传新值覆盖；显式传空列表清空该字段，但不影响其他字段
        saved = pt_pipeline.save_pt_config(self.store, {
            "min_seed_hours": 50,
            "site_whitelist": [],
        })
        self.assertEqual(saved.min_seed_hours, 50)
        self.assertEqual(saved.site_whitelist, [])

    # ---------- fixture ----------

    def _seed_task(self, *, hash_char="a", state="VERIFIED", verify_status="VERIFIED",
                   upload_status="SUCCESS", size=64, cloud_size=64, detail=None,
                   cloud_path="/影视资源/电影/示例电影 (2020)/示例电影.mkv",
                   last_error=""):
        info_hash = (hash_char * 40)[:40]
        pid = f"pt:qb:{info_hash}"
        src = self.root / f"Example.Movie.2020.{hash_char}.mkv"
        src.write_bytes(b"E" * size)
        if detail is None:
            detail = {
                "mode": "local_fast",
                "cloud_exists": True,
                "size_ok": True,
                "sha1_ok": True,
                "sha1_mode": "local_fast_skipped",
                "strm": {"exists": True, "readable": True, "matches_cloud": True},
            }
        with self.store.write() as db:
            qb.observe(db, "qb", info_hash, {
                "name": src.name, "state": "uploading", "total_size": size,
                "size": size, "completed": size, "amount_left": 0,
            }, (qb.TorrentFile("id:0", src.name, str(src), size, True, True),), NOW)
            tid = db.execute(
                "SELECT id FROM torrent_tasks WHERE info_hash=?", (info_hash,)
            ).fetchone()[0]
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, state, last_error,
                    seeding_time_sec, created_at, updated_at
                ) VALUES (?, 'movie:999', 'movie', '999', '示例电影', '2020',
                          'qb', ?, ?, ?, ?, 400000, ?, ?)
                """, (pid, info_hash, tid, state, last_error, NOW, NOW),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, cloud_path,
                    size, cloud_size, upload_status, verify_status,
                    verify_detail_json, strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, ?, ?, ?, ?, ?, ?, 1, 1, 1, ?, ?)
                """, (pid, tid, str(src), cloud_path, size, cloud_size,
                      upload_status, verify_status,
                      json.dumps(detail, ensure_ascii=False), state, NOW),
            )
        return pid, src

    def _seed_replacement_ledger(self, *, cloud_path="/影视资源/电影/示例电影 (2020)/示例电影.2160p.mkv",
                                 size=128, original_name=""):
        strm = self.root / "library" / "示例电影 (2020).strm"
        strm.parent.mkdir(parents=True, exist_ok=True)
        strm.write_text("http://mp/redirect?pickcode=new-quality", encoding="utf-8")
        with self.store.write() as db:
            plugin.core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, object_id, provider_id,
                    pickcode, size, cloud_path, strm_path, strm_status,
                    original_name, replacement_verified_at, updated_at
                ) VALUES ('movie:999', 'movie', '999', '示例电影', 2020,
                          'new-object', 'new-provider', 'new-quality', ?, ?, ?,
                          'present', ?, ?, ?)
                """, (size, cloud_path, str(strm), original_name, NOW, NOW),
            )
        return strm

    # ---------- bug 3：FAILED 任务必须出现在清理预览 ----------

    def test_failed_task_with_replacement_appears_in_preview_and_eligible(self):
        pid, _src = self._seed_task(
            state="FAILED", verify_status="FAILED", cloud_size=128,
            detail={"cloud_exists": True, "size_ok": False, "sha1_ok": False,
                    "strm": {"exists": True, "readable": True, "matches_cloud": False}},
            last_error="文件大小不一致(本地 64 vs 云端 128)",
        )
        self._seed_replacement_ledger()
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_verified"})
        preview = pt_cleanup.preview_cleanup(self.store, phase="full", now=NOW)
        item = next((x for x in preview["items"] if x["pipeline_id"] == pid), None)
        self.assertIsNotNone(item, "FAILED 任务不应从清理预览消失")
        self.assertTrue(item["eligible"], item["blocked_reasons"])
        self.assertTrue(item["replacement_evidence"]["matched"])

    def test_failed_task_without_replacement_appears_blocked_with_reason(self):
        pid, _src = self._seed_task(
            hash_char="b", state="FAILED", verify_status="FAILED",
            detail={"cloud_exists": False, "size_ok": False, "sha1_ok": False,
                    "strm": {"exists": False, "readable": False, "matches_cloud": False}},
            last_error="115 云端文件不存在",
        )
        preview = pt_cleanup.preview_cleanup(self.store, phase="full", now=NOW)
        item = next((x for x in preview["items"] if x["pipeline_id"] == pid), None)
        self.assertIsNotNone(item, "FAILED 任务应留在暂不能清理区")
        self.assertFalse(item["eligible"])
        self.assertEqual(item["last_error"], "115 云端文件不存在")
        self.assertEqual(item["failed_count"], 1)

    def test_replacement_evidence_accepts_in_place_wash_same_path_new_size(self):
        # 洗版原地替换：云端路径不变、大小变了，仍应认定为新版证据
        cloud_path = "/影视资源/电影/示例电影 (2020)/示例电影.mkv"
        pid, _src = self._seed_task(
            hash_char="c", state="FAILED", verify_status="FAILED",
            size=64, cloud_size=128, cloud_path=cloud_path,
            detail={"cloud_exists": True, "size_ok": False, "sha1_ok": False,
                    "strm": {"exists": True, "readable": True, "matches_cloud": True}},
        )
        self._seed_replacement_ledger(cloud_path=cloud_path, size=128)
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_verified"})
        result = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=NOW)
        self.assertTrue(result["replacement_evidence"]["matched"])
        self.assertTrue(result["eligible"], result["blocked_reasons"])

    def test_strict_verify_with_replacement_does_not_mark_failed(self):
        pid, _src = self._seed_task(
            hash_char="d", state="FAILED", verify_status="FAILED", cloud_size=128,
            detail={"cloud_exists": True, "size_ok": False, "sha1_ok": False,
                    "strm": {"exists": False, "readable": False, "matches_cloud": False}},
        )
        self._seed_replacement_ledger()
        result = pt_verifier.verify_pipeline_task(
            self.store, pid, local_fast=False, enable_ffprobe=False,
            cloud_lookup=lambda _path: {"exists": True, "size": 128,
                                        "file_id": "new", "pickcode": "pc", "sha1": ""},
            sync_ledger=False, throttle_seconds=0, now=NOW,
        )
        self.assertEqual(result["failed_files"], 0)
        self.assertNotEqual(result["state"], "FAILED")
        with self.store.read() as db:
            row = db.execute(
                "SELECT verify_status FROM pt_pipeline_files WHERE pipeline_id=?", (pid,)
            ).fetchone()
        self.assertEqual(row["verify_status"], "PENDING")

    def test_strict_verify_without_replacement_still_marks_failed(self):
        pid, _src = self._seed_task(hash_char="e", state="UPLOADED", verify_status="PENDING")
        result = pt_verifier.verify_pipeline_task(
            self.store, pid, local_fast=False, enable_ffprobe=False,
            cloud_lookup=lambda _path: {"exists": True, "size": 128,
                                        "file_id": "x", "pickcode": "pc", "sha1": ""},
            sync_ledger=False, throttle_seconds=0,
        )
        self.assertEqual(result["failed_files"], 1)
        self.assertEqual(result["state"], "FAILED")

    # ---------- bug 2：g5 详情区分 + 同步回退不覆盖已核验 cloud_size ----------

    def test_g5_detail_reports_size_mismatch_with_both_sizes(self):
        pid, _src = self._seed_task(hash_char="f", size=64, cloud_size=999)
        result = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=NOW)
        gate = next(g for g in result["gates"] if g["key"] == "cloud_exists_and_size_match")
        self.assertFalse(gate["passed"])
        self.assertIn("云端大小不一致", gate["detail"])
        self.assertIn("64", gate["detail"])
        self.assertIn("999", gate["detail"])
        self.assertIn("云端大小不一致", result["summary_reason"])

    def test_g5_detail_reports_not_verified_when_no_cloud_evidence(self):
        pid, _src = self._seed_task(
            hash_char="g", state="UPLOADED", verify_status="PENDING",
            cloud_size=0, detail={},
        )
        result = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=NOW)
        gate = next(g for g in result["gates"] if g["key"] == "cloud_exists_and_size_match")
        self.assertFalse(gate["passed"])
        self.assertEqual(gate["detail"], "未核验云端文件")

    def test_sync_fallback_does_not_overwrite_verified_cloud_size(self):
        # 已核验文件 cloud_size=64；账本回退（洗版新版）大小 999 不得覆盖
        pid, src = self._seed_task(
            hash_char="h", upload_status="PENDING", size=64, cloud_size=64,
        )
        self._seed_replacement_ledger(size=999, original_name=src.name)
        pt_pipeline.sync_pipeline_state(self.store, now=NOW + 1000)
        with self.store.read() as db:
            row = db.execute(
                "SELECT cloud_size, upload_status, verify_status "
                "FROM pt_pipeline_files WHERE pipeline_id=?", (pid,),
            ).fetchone()
        # 回退确实跑了（上传状态被补为 SUCCESS），但已核验 cloud_size 保持不变
        self.assertEqual(row["upload_status"], "SUCCESS")
        self.assertEqual(row["verify_status"], "VERIFIED")
        self.assertEqual(row["cloud_size"], 64)


if __name__ == "__main__":
    unittest.main()
