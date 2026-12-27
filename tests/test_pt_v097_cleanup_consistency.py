import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
qb = plugin.qb
moviepilot = plugin.moviepilot


class PtV097CleanupConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def _seed_real_fixture(self, *, stale_row: bool = False, mapped_upload: bool = False, hash_suffix: str = ""):
        now = int(time() * 1000) - 3_600_000
        info_hash = ("d1934d59f18d50139a0fca85b2c5dda29faab6b" + (hash_suffix or "f"))[:40]
        pid = f"pt:qb:{info_hash}"
        src = self.root / "Dear.You.2026.1080p.WEB-DL.AAC2.0.H.264.mkv"
        src.write_bytes(b"D" * 64)
        src_sha1 = hashlib.sha1(b"D" * 64).hexdigest()
        strm_file = self.root / f"dear_{info_hash[:8]}.strm"
        strm_file.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc343", encoding="utf-8")
        detail = {
            "evidence_version": 2,
            "mode": "strict",
            "cloud_exists": True,
            "size_ok": True,
            "sha1_ok": True,
            "evidence_ok": True,
            "sha1_mode": "strict_sha1",
            "strm": {"exists": True, "readable": True, "matches_cloud": True},
            "ffprobe": {"checked": True, "ok": True},
            "metadata": {"ok": True},
        }
        with self.store.write() as db:
            qb.observe(db, "qb", info_hash, {
                "name": src.name, "state": "uploading", "total_size": src.stat().st_size,
                "size": src.stat().st_size, "completed": src.stat().st_size, "amount_left": 0,
            }, (qb.TorrentFile("id:0", src.name, str(src), src.stat().st_size, True, True),), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (info_hash,)).fetchone()[0]
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, state, verified_at, created_at, updated_at
                ) VALUES (?, 'movie:dear-you', 'movie', '999',
                          'Dear You', '2026', 'qb', ?, ?, 'VERIFIED', ?, ?, ?)
                """, (pid, info_hash, tid, now, now, now),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path,
                    cloud_path, cloud_fileid, cloud_pickcode, strm_path,
                    local_sha1, cloud_sha1, size, cloud_size,
                    upload_status, verify_status, verify_detail_json,
                    strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, '/影视资源/电影/Dear You (2026)/Dear You.mkv',
                          'cloud-343', 'pc343', ?, ?, ?, ?, ?, 'SUCCESS', 'VERIFIED', ?, 1, 1, 1, 'VERIFIED', ?)
                """, (pid, tid, str(src), str(strm_file), src_sha1, src_sha1, src.stat().st_size, src.stat().st_size,
                      json.dumps(detail, ensure_ascii=False), now),
            )
            if stale_row:
                db.execute(
                    """
                    INSERT INTO pt_pipeline_files(
                        pipeline_id, task_id, file_key, local_src_path, size,
                        upload_status, verify_status, verify_detail_json, state, updated_at
                    ) VALUES (?, ?, 'old-revision-file', ?, 64, 'PENDING', 'PENDING', '{}', 'DOWNLOADED', ?)
                    """, (pid, tid, str(self.root / "old.mkv"), now),
                )
            if mapped_upload:
                db.execute(
                    """
                    INSERT INTO mp_observations(
                        record_key, kind, downloader, info_hash, src, dest, success,
                        occurred_at, first_observed
                    ) VALUES ('mapped-transfer', 'transfer', 'qb', ?, ?, ?, 1, ?, ?)
                    """, (info_hash, str(src), "/mapped/Dear.You.mkv", now, now),
                )
                db.execute(
                    """
                    INSERT INTO upload_attempts(
                        source, src, dest, result, mode, ended_at
                    ) VALUES ('helper', ?, '/mapped/Dear.You.mkv', 'SUCCESS', 'INSTANT', ?)
                    """, ("/mapped/Dear.You.mkv", now),
                )
                db.execute(
                    "UPDATE pt_pipeline_files SET transfer_dest_path='' WHERE pipeline_id=?",
                    (pid,),
                )
        return pid

    def test_real_id343_fixture_accepts_size_fallback_without_upload_attempts(self):
        pid = self._seed_real_fixture()
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_verified"})
        result = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full")
        gates = {g["key"]: g for g in result["gates"]}
        self.assertTrue(gates["all_media_uploaded"]["passed"])
        self.assertTrue(gates["cloud_exists_and_size_match"]["passed"])
        self.assertTrue(gates["sha1_match"]["passed"])
        self.assertTrue(result["eligible"], result["blocked_reasons"])
        self.assertNotIn("上传结果尚未确认", result["summary_reason"])
        self.assertNotIn("SHA1 不一致", result["summary_reason"])

    def test_local_fast_verified_cloud_evidence_ignores_pending_upload_and_missing_fileid(self):
        # v0.9.31 收口：存量 local_fast_skipped 不再被清理门禁 g6 采信，必须通过真实云端核验
        pid = self._seed_real_fixture()
        detail = {
            "mode": "local_fast",
            "cloud_exists": True,
            "size_ok": True,
            "sha1_ok": True,
            "sha1_mode": "local_fast_skipped",
            "strm": {"exists": True, "readable": True, "matches_cloud": True},
        }
        with self.store.write() as db:
            db.execute(
                """
                UPDATE pt_pipeline_files
                SET upload_status='PENDING', cloud_fileid='', verify_status='VERIFIED',
                    verify_detail_json=?
                WHERE pipeline_id=?
                """,
                (json.dumps(detail, ensure_ascii=False), pid),
            )
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_verified"})
        result = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full")
        gates = {g["key"]: g for g in result["gates"]}
        self.assertFalse(gates["sha1_match"]["passed"])
        self.assertFalse(result["eligible"])

    def test_replaced_old_pt_task_uses_current_library_evidence_only(self):
        pid = self._seed_real_fixture()
        replacement_strm = self.root / "library" / "我和我的家乡 (2020).strm"
        replacement_strm.parent.mkdir(parents=True, exist_ok=True)
        replacement_strm.write_text("http://mp/redirect?pickcode=new-quality", encoding="utf-8")
        old_detail = {
            "cloud_exists": False,
            "size_ok": False,
            "sha1_ok": False,
            "strm": {"exists": False, "readable": False, "matches_cloud": False},
        }
        with self.store.write() as db:
            plugin.core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                UPDATE pt_pipeline_tasks
                SET work_key='movie:999', title='我和我的家乡', tmdb_id='999', year='2020'
                WHERE pipeline_id=?
                """, (pid,),
            )
            db.execute(
                """
                UPDATE pt_pipeline_files
                SET cloud_path='', cloud_fileid='', upload_status='PENDING',
                    verify_status='FAILED', verify_detail_json=?
                WHERE pipeline_id=?
                """, (json.dumps(old_detail, ensure_ascii=False), pid),
            )
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, object_id, provider_id,
                    pickcode, size, cloud_path, strm_path, strm_status, replacement_verified_at, updated_at
                ) VALUES ('movie:999', 'movie', '999', '我和我的家乡', 2020,
                          'new-object', 'new-provider', 'new-quality', 128,
                          '/影视资源/电影/我和我的家乡 (2020)/2160p.mkv', ?, 'present', ?, ?)
                """, (str(replacement_strm), int(time() * 1000), int(time() * 1000)),
            )
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_verified"})
        result = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full")
        self.assertTrue(result["replacement_evidence"]["matched"])
        self.assertTrue(result["eligible"], result["blocked_reasons"])
        self.assertTrue(all(g["passed"] for g in result["gates"]), result["blocked_reasons"])

    def test_old_revision_rows_do_not_block_current_pipeline(self):
        pid = self._seed_real_fixture(stale_row=True)
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_verified"})
        result = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full")
        self.assertTrue(result["eligible"], result["blocked_reasons"])
        self.assertEqual(len(result["files"]), 1)
        self.assertEqual(result["files"][0]["file_key"], "id:0")

    def test_projection_uses_mp_destination_and_empty_observers_do_not_overwrite_final_state(self):
        pid = self._seed_real_fixture(mapped_upload=True)
        # 该投影必须能使用 MP 目标路径，并且不能因为其他观察表为空覆盖最终成功状态。
        updated = pt_pipeline.sync_pipeline_upload_projection(self.store, pid)
        self.assertEqual(updated, 1)
        with self.store.read() as db:
            row = db.execute(
                "SELECT upload_status, verify_status FROM pt_pipeline_files WHERE pipeline_id=?",
                (pid,),
            ).fetchone()
        self.assertEqual(row["upload_status"], "SUCCESS")
        self.assertEqual(row["verify_status"], "VERIFIED")

    def test_full_sync_with_empty_observers_preserves_final_file_state(self):
        pid = self._seed_real_fixture()
        pt_pipeline.sync_pipeline_state(self.store, now=1796865001000)
        with self.store.read() as db:
            row = db.execute(
                "SELECT upload_status, verify_status, state FROM pt_pipeline_files WHERE pipeline_id=?",
                (pid,),
            ).fetchone()
        self.assertEqual(row["upload_status"], "SUCCESS")
        self.assertEqual(row["verify_status"], "VERIFIED")
        self.assertEqual(row["state"], "VERIFIED")

    def test_cleanup_button_refreshes_same_pipeline_and_reports_evidence_mode(self):
        source = (Path(__file__).parents[1] / "plugins.v3/pt115orchestrator/src/PtCleanupTab.vue").read_text(encoding="utf-8")
        self.assertIn("cloud_verify: true", source)
        self.assertIn("await loadAll()", source)
        self.assertIn("pollPtJob", source)
        self.assertIn("云端完整核验通过", source)
        self.assertIn("云端证据不足", source)
        self.assertIn("pipeline_id === item.pipeline_id", source)
        backend = (Path(__file__).parents[1] / "plugins.v3/pt115orchestrator/__init__.py").read_text(encoding="utf-8")
        verifier = (Path(__file__).parents[1] / "plugins.v3/pt115orchestrator/pt_verifier.py").read_text(encoding="utf-8")
        self.assertIn("_resume_pt_verify_job", backend)
        self.assertIn("persist_file_result", verifier)

    def test_strict_verification_skips_already_verified_cloud_evidence(self):
        pid = self._seed_real_fixture()
        calls = []

        def unexpected_lookup(_path):
            calls.append(_path)
            raise AssertionError("已完成云端证据的文件不应重复远程查询")

        result = plugin.pt_verifier.verify_pipeline_task(
            self.store, pid, local_fast=False, enable_ffprobe=False,
            cloud_lookup=None, sync_ledger=False,
        )
        self.assertEqual(result["verified_files"], 1)
        self.assertEqual(result["total_files"], 1)
        self.assertEqual(calls, [])
        self.assertEqual(result["skipped_files"], 1)

    def test_strict_verification_skips_complete_local_fast_cloud_evidence(self):
        # v0.9.31 收口：strict 跳过路径不再采信旧 local_fast_skipped，必须重新核验云端
        pid = self._seed_real_fixture()
        detail = {
            "mode": "local_fast",
            "cloud_exists": True,
            "size_ok": True,
            "sha1_ok": True,
            "sha1_mode": "local_fast_skipped",
            "strm": {"exists": True, "readable": True, "matches_cloud": True},
        }
        with self.store.write() as db:
            db.execute(
                "UPDATE pt_pipeline_files SET upload_status='PENDING', cloud_fileid='', verify_status='VERIFIED', verify_detail_json=? WHERE pipeline_id=?",
                (json.dumps(detail, ensure_ascii=False), pid),
            )
        calls = []

        def real_lookup(path):
            calls.append(path)
            return {"exists": True, "file_id": "f343", "pickcode": "pc343", "size": 64, "sha1": ""}

        result = plugin.pt_verifier.verify_pipeline_task(
            self.store, pid, local_fast=False, enable_ffprobe=False,
            cloud_lookup=real_lookup, sync_ledger=False,
        )
        self.assertEqual(result["skipped_files"], 0)
        self.assertEqual(len(calls), 1)

    def test_cleanup_reports_verified_pending_failed_counts(self):
        pid = self._seed_real_fixture()
        now = 1796865000000
        with self.store.write() as db:
            task = db.execute(
                "SELECT torrent_task_id FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)
            ).fetchone()
            tid = task["torrent_task_id"]
            revision = db.execute(
                "SELECT max(revision) FROM task_files WHERE task_id=?", (tid,)
            ).fetchone()[0]
            for idx, status in enumerate(("VERIFIED", "PENDING", "FAILED"), start=1):
                db.execute(
                    """
                    INSERT INTO task_files(task_id,file_key,revision,name,full_path,size,selected,complete)
                    VALUES (?, ?, ?, ?, ?, 64, 1, 1)
                    """, (tid, f"id:{idx}", revision, f"extra{idx}.mkv", str(self.root / f"extra{idx}.mkv")),
                )
                db.execute(
                    """
                    INSERT INTO pt_pipeline_files(
                        pipeline_id, task_id, file_key, local_src_path, size,
                        upload_status, verify_status, verify_detail_json, state, updated_at
                    ) VALUES (?, ?, ?, ?, 64, 'SUCCESS', ?, '{}', ?, ?)
                    """, (pid, tid, f"id:{idx}", str(self.root / f"extra{idx}.mkv"), status, status, now),
                )
        result = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full")
        self.assertEqual(result["verified_count"], 2)
        self.assertEqual(result["pending_count"], 1)
        self.assertEqual(result["failed_count"], 1)

    def test_batch_20_all_verified_and_24_partial_progress(self):
        def add_files(pid, total, verified):
            with self.store.write() as db:
                tid = db.execute(
                    "SELECT torrent_task_id FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)
                ).fetchone()[0]
                revision = db.execute(
                    "SELECT max(revision) FROM task_files WHERE task_id=?", (tid,)
                ).fetchone()[0]
                existing = db.execute(
                    "SELECT count(*) FROM task_files WHERE task_id=? AND revision=?", (tid, revision)
                ).fetchone()[0]
                detail = json.dumps({
                    "mode": "strict", "cloud_exists": True, "size_ok": True,
                    "sha1_ok": True, "sha1_mode": "size_fallback",
                    "strm": {"exists": True, "readable": True, "matches_cloud": True},
                }, ensure_ascii=False)
                for idx in range(existing, total):
                    key = f"id:{idx}"
                    db.execute(
                        """
                        INSERT INTO task_files(task_id,file_key,revision,name,full_path,size,selected,complete)
                        VALUES (?, ?, ?, ?, ?, 64, 1, 1)
                        """, (tid, key, revision, f"batch{idx}.mkv", str(self.root / f"batch{idx}.mkv")),
                    )
                    state = "VERIFIED" if idx < verified else "PENDING"
                    db.execute(
                        """
                        INSERT INTO pt_pipeline_files(
                            pipeline_id,task_id,file_key,local_src_path,size,cloud_size,
                            upload_status,verify_status,verify_detail_json,state,updated_at
                        ) VALUES (?, ?, ?, ?, 64, ?, 'SUCCESS', ?, ?, ?, 1)
                        """, (pid, tid, key, str(self.root / f"batch{idx}.mkv"),
                              64 if state == "VERIFIED" else 0, state,
                              detail if state == "VERIFIED" else "{}", state),
                    )

        pid20 = self._seed_real_fixture()
        add_files(pid20, 20, 20)
        full = pt_cleanup.evaluate_cleanup_gates(self.store, pid20, phase="full")
        self.assertEqual(full["verified_count"], 20)
        self.assertEqual(full["pending_count"], 0)

        # The same pipeline then grows to 24 files, leaving 4 waiting for evidence.
        add_files(pid20, 24, 20)
        partial = pt_cleanup.evaluate_cleanup_gates(self.store, pid20, phase="full")
        self.assertEqual(partial["verified_count"], 20)
        self.assertEqual(partial["pending_count"], 4)
        self.assertFalse(partial["eligible"])

    def test_task_progress_reuses_cleanup_eligibility_for_final_verified_task(self):
        pid = self._seed_real_fixture()
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_verified"})
        item = next(x for x in pt_pipeline.list_pipeline_tasks(self.store)["items"] if x["pipeline_id"] == pid)
        self.assertTrue(item["cleanup_eligible"])
        self.assertEqual(item["friendly_group"], "done_seeding")
        self.assertEqual([s["status"] for s in item["progress_steps"]], ["done", "done", "done", "done"])

    def test_task_progress_marks_deleted_qb_without_upload_or_strm_abnormal(self):
        for title in ("The Case Book of Arne", "HaHaHaHaHa"):
            pid = self._seed_real_fixture(hash_suffix=str(len(title)))
            with self.store.write() as db:
                tid = db.execute(
                    "SELECT torrent_task_id FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)
                ).fetchone()[0]
                db.execute("UPDATE torrent_tasks SET status='MISSING' WHERE id=?", (tid,))
                db.execute(
                    "UPDATE pt_pipeline_tasks SET title=?, state='VERIFIED' WHERE pipeline_id=?",
                    (title, pid),
                )
                db.execute(
                    """
                    UPDATE pt_pipeline_files
                    SET upload_status='PENDING', verify_status='PENDING', verify_detail_json='{}',
                        cloud_path='', cloud_size=0, cloud_fileid='', strm_ok=0
                    WHERE pipeline_id=?
                    """, (pid,),
                )
            item = next(x for x in pt_pipeline.list_pipeline_tasks(self.store)["items"] if x["pipeline_id"] == pid)
            self.assertFalse(item["cleanup_eligible"], title)
            self.assertEqual(item["friendly_group"], "abnormal", title)
            self.assertNotEqual(item["progress_steps"][-1]["status"], "done", title)

    def test_task_progress_keeps_wash_replaced_old_task_archivable(self):
        pid = self._seed_real_fixture()
        replacement_strm = self.root / "library" / "替换版.strm"
        replacement_strm.parent.mkdir(parents=True, exist_ok=True)
        replacement_strm.write_text("http://mp/redirect?pickcode=upgrade", encoding="utf-8")
        with self.store.write() as db:
            plugin.core_ledger.ensure_ledger_schema(db)
            db.execute("UPDATE pt_pipeline_tasks SET work_key='movie:999', tmdb_id='999', title='替换电影', year='2020' WHERE pipeline_id=?", (pid,))
            db.execute("UPDATE pt_pipeline_files SET upload_status='PENDING', verify_status='FAILED', cloud_path='', verify_detail_json='{}' WHERE pipeline_id=?", (pid,))
            db.execute(
                """
                INSERT INTO core_library_ledger(work_key,media_type,tmdb_id,title,year,object_id,provider_id,pickcode,size,cloud_path,strm_path,strm_status,replacement_verified_at,updated_at)
                VALUES ('movie:999','movie','999','替换电影',2020,'new','new','upgrade',128,'/影视资源/电影/替换电影/2160p.mkv',?,'present',?,?)
                """, (str(replacement_strm), int(time() * 1000), int(time() * 1000)),
            )
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_verified"})
        item = next(x for x in pt_pipeline.list_pipeline_tasks(self.store)["items"] if x["pipeline_id"] == pid)
        self.assertTrue(item["cleanup_eligible"])
        self.assertEqual(item["friendly_group"], "done_seeding")

    def test_task_progress_download_states_are_always_in_progress(self):
        for idx, qb_state in enumerate(("DOWNLOADING", "QUEUED", "WAITING")):
            pid = self._seed_real_fixture(hash_suffix=str(idx))
            with self.store.write() as db:
                tid = db.execute("SELECT torrent_task_id FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()[0]
                db.execute("UPDATE torrent_tasks SET status=? WHERE id=?", (qb_state, tid))
                db.execute("UPDATE pt_pipeline_tasks SET state='DOWNLOADING' WHERE pipeline_id=?", (pid,))
                db.execute("UPDATE pt_pipeline_files SET upload_status='PENDING', verify_status='PENDING', verify_detail_json='{}' WHERE pipeline_id=?", (pid,))
            item = next(x for x in pt_pipeline.list_pipeline_tasks(self.store)["items"] if x["pipeline_id"] == pid)
            self.assertEqual(item["friendly_group"], "in_progress", qb_state)

    def test_task_progress_detects_24_file_reused_cloud_projection(self):
        pid = self._seed_real_fixture(hash_suffix="z")
        with self.store.write() as db:
            tid = db.execute("SELECT torrent_task_id FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()[0]
            revision = db.execute("SELECT max(revision) FROM task_files WHERE task_id=?", (tid,)).fetchone()[0]
            db.execute("DELETE FROM task_files WHERE task_id=?", (tid,))
            db.execute("DELETE FROM pt_pipeline_files WHERE pipeline_id=?", (pid,))
            for idx in range(24):
                key = f"id:{idx}"
                path = str(self.root / f"episode-{idx}.mkv")
                db.execute("INSERT INTO task_files(task_id,file_key,revision,name,full_path,size,selected,complete) VALUES (?,?,?,?,?,100,1,1)", (tid, key, revision, f"E{idx:02d}.mkv", path))
                db.execute(
                    """INSERT INTO pt_pipeline_files(pipeline_id,task_id,file_key,local_src_path,cloud_fileid,cloud_pickcode,cloud_size,size,upload_status,verify_status,verify_detail_json,state,updated_at)
                    VALUES (?,?,?,?,?,?,?,?, 'SUCCESS','VERIFIED',?,'VERIFIED',1)""",
                    (pid, tid, key, path, "cloud-23", "pick-23", 939432347, 100, json.dumps({"cloud_exists": True, "size_ok": True, "sha1_ok": True, "strm": {"exists": True, "readable": True, "matches_cloud": True}})),
                )
        item = next(x for x in pt_pipeline.list_pipeline_tasks(self.store)["items"] if x["pipeline_id"] == pid)
        self.assertTrue(item["needs_reverify"])
        self.assertEqual(item["friendly_group"], "pending_verify")
        self.assertEqual(len(item["files"]), 24)
        self.assertEqual({f["file_key"] for f in item["files"]}, {f"id:{i}" for i in range(24)})

    def test_empty_cloud_ids_do_not_trigger_duplicate_or_change_category_totals(self):
        pid = self._seed_real_fixture(hash_suffix="e")
        with self.store.write() as db:
            tid = db.execute("SELECT torrent_task_id FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()[0]
            rev = db.execute("SELECT max(revision) FROM task_files WHERE task_id=?", (tid,)).fetchone()[0]
            db.execute("DELETE FROM task_files WHERE task_id=?", (tid,))
            db.execute("DELETE FROM pt_pipeline_files WHERE pipeline_id=?", (pid,))
            for idx in range(2):
                key = f"id:{idx}"
                path = str(self.root / f"empty-{idx}.mkv")
                db.execute("INSERT INTO task_files(task_id,file_key,revision,name,full_path,size,selected,complete) VALUES (?,?,?,?,?,10,1,1)", (tid, key, rev, key, path))
                db.execute("INSERT INTO pt_pipeline_files(pipeline_id,task_id,file_key,local_src_path,upload_status,verify_status,verify_detail_json,state,updated_at) VALUES (?,?,?,?, 'PENDING','PENDING','{}','DOWNLOADED',1)", (pid, tid, key, path))
        all_rows = pt_pipeline.list_pipeline_tasks(self.store)
        pending_rows = pt_pipeline.list_pipeline_tasks(self.store, group="pending_verify")
        self.assertEqual(all_rows["group_counts"], pending_rows["group_counts"])
        item = next(x for x in all_rows["items"] if x["pipeline_id"] == pid)
        self.assertFalse(item["needs_reverify"])

    def test_task_progress_api_and_button_contract_use_file_keys_and_all_unarchived_states(self):
        source = (Path(__file__).parents[1] / "plugins.v3/pt115orchestrator/src/PtTasksTab.vue").read_text(encoding="utf-8")
        self.assertIn("忽略/移除", source)
        self.assertNotIn("!['TORRENT_CLEANED', 'DISMISSED', 'ARCHIVED'].includes(item.state)", source)
        pid = self._seed_real_fixture(hash_suffix="api")
        with self.store.write() as db:
            tid = db.execute("SELECT torrent_task_id FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()[0]
            rev = db.execute("SELECT max(revision) FROM task_files WHERE task_id=?", (tid,)).fetchone()[0]
            db.execute("DELETE FROM task_files WHERE task_id=?", (tid,))
            db.execute("DELETE FROM pt_pipeline_files WHERE pipeline_id=?", (pid,))
            for idx in range(24):
                key = f"id:{idx}"
                path = str(self.root / f"api-{idx}.mkv")
                db.execute("INSERT INTO task_files(task_id,file_key,revision,name,full_path,size,selected,complete) VALUES (?,?,?,?,?,100,1,1)", (tid, key, rev, key, path))
                db.execute("INSERT INTO pt_pipeline_files(pipeline_id,task_id,file_key,local_src_path,cloud_fileid,cloud_pickcode,cloud_size,upload_status,verify_status,verify_detail_json,state,updated_at) VALUES (?,?,?,?,?,?,?,'SUCCESS','VERIFIED',?,'VERIFIED',1)", (pid, tid, key, path, f"file-{idx}", f"pick-{idx}", 100, json.dumps({"file_key": key})))
        response = pt_pipeline.list_pipeline_tasks(self.store)
        item = next(x for x in response["items"] if x["pipeline_id"] == pid)
        self.assertEqual(len(item["files"]), 24)
        self.assertEqual({f["file_key"] for f in item["files"]}, {f"id:{i}" for i in range(24)})
        self.assertEqual({f["cloud_pickcode"] for f in item["files"]}, {f"pick-{i}" for i in range(24)})

    def test_old_duplicate_error_clears_after_current_24_file_convergence(self):
        pid = self._seed_real_fixture(hash_suffix="converge")
        with self.store.write() as db:
            tid = db.execute("SELECT torrent_task_id FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()[0]
            rev = db.execute("SELECT max(revision) FROM task_files WHERE task_id=?", (tid,)).fetchone()[0]
            db.execute("DELETE FROM task_files WHERE task_id=?", (tid,))
            db.execute("DELETE FROM pt_pipeline_files WHERE pipeline_id=?", (pid,))
            db.execute("UPDATE pt_pipeline_tasks SET state='UPLOADED', last_error='检测到多个文件复用同一云端文件证据' WHERE pipeline_id=?", (pid,))
            for idx in range(24):
                key = f"id:{idx}"
                path = str(self.root / f"converge-{idx}.mkv")
                db.execute("INSERT INTO task_files(task_id,file_key,revision,name,full_path,size,selected,complete) VALUES (?,?,?,?,?,100,1,1)", (tid, key, rev, key, path))
                db.execute(
                    "INSERT INTO pt_pipeline_files(pipeline_id,task_id,file_key,local_src_path,cloud_fileid,cloud_pickcode,cloud_size,upload_status,verify_status,verify_detail_json,state,updated_at) VALUES (?,?,?,?,?,?,?,'SUCCESS','VERIFIED',?,'VERIFIED',1)",
                    (pid, tid, key, path, f"converged-file-{idx}", f"converged-pick-{idx}", 100, json.dumps({"needs_reverify": True, "reasons": ["重复云端证据"]})),
                )
        item = next(x for x in pt_pipeline.list_pipeline_tasks(self.store)["items"] if x["pipeline_id"] == pid)
        self.assertEqual(item["ready_files"], 24)
        self.assertFalse(item["needs_reverify"])
        self.assertEqual(item["friendly_group"], "done_seeding")
        self.assertEqual(item["friendly_error"], "")
        with self.store.read() as db:
            row = db.execute("SELECT state,last_error FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()
        self.assertEqual(row["state"], "VERIFIED")
        self.assertEqual(row["last_error"], "")

    def test_list_tasks_read_only_runtime_survives_disabled_writer(self):
        pid = self._seed_real_fixture(hash_suffix="readonly")

        class ReadOnlyStore:
            def __init__(self, base):
                self.base = base

            def read(self):
                return self.base.read()

            def write(self):
                raise plugin.StoreError("插件数据库写入器未启用")

        result = pt_pipeline.list_pipeline_tasks(ReadOnlyStore(self.store))
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["pipeline_id"], pid)


if __name__ == "__main__":
    unittest.main()
