"""v0.9.79 第二十一批（审查修复最后一轮）回归测试：A–E + F07/F08/F09（F01–F18）。"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest.mock import patch

from support import load_plugin


plugin, _ = load_plugin()
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
pt_verifier = plugin.pt_verifier
qb = plugin.qb


class Batch21FinalAuditGuardsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.now = int(time() * 1000)
        pt_pipeline.save_pt_config(self.store, {
            "auto_cleanup_enabled": True,
            "cleanup_dry_run": False,
            "cleanup_timing_policy": "after_verified",
            "delay_cleanup_minutes": 0,
            "require_ffprobe_for_cleanup": False,
            "require_metadata_for_cleanup": False,
        })

    def _seed(self, ih: str, src: Path, dest: Path, *, cloud_pickcode: str = "pc888") -> tuple[str, Path]:
        payload = src.read_bytes()
        strm = self.root / f"{ih[:8]}.strm"
        strm.write_text(f"http://127.0.0.1:3000/play?pickcode={cloud_pickcode}", encoding="utf-8")
        pid = f"qb-main:{ih}"
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": src.name, "state": "stalledUP", "size": len(payload),
                "completed": len(payload), "amount_left": 0, "seeding_time": 1000, "ratio": 1.0,
            }, (qb.TorrentFile("f1", src.name, str(src), len(payload), True, True),), self.now)
            tid = int(db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0])
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, torrent_task_id,
                    downloader, info_hash, state, total_bytes, verified_at, created_at, updated_at
                ) VALUES (?, 'movie:300', 'movie', '300', 'Test Movie', ?, 'qb-main', ?, 'UPLOADED', ?, 0, ?, ?)
                """,
                (pid, tid, ih, len(payload), self.now - 120_000, self.now - 60_000),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, cloud_fileid, cloud_pickcode, cloud_size, cloud_sha1, local_sha1,
                    strm_path, size, upload_status, verify_status, verify_detail_json,
                    strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'f1', ?, ?, '/115/Movies/Test.mkv', '', ?, 0, '', '', ?, ?,
                          'SUCCESS', 'PENDING', '{}', 0, 0, 0, 'UPLOADED', ?)
                """,
                (pid, tid, str(src), str(dest), cloud_pickcode, str(strm), len(payload), self.now - 60_000),
            )
        return pid, strm

    def test_1_a_content_conflict_persists_across_no_sha1_retry_and_recovers_on_valid_sha1(self) -> None:
        """A (F11/F15): 已确认 SHA1 冲突后，下轮无 SHA1 响应绝不降级放行 pickcode_size；取得正确 SHA1 后恢复。"""
        src = self.root / "f11.mkv"
        src.write_bytes(b"example-data")
        pid, _ = self._seed("1" * 40, src, self.root / "dest_f11.mkv")
        base_remote = {"exists": True, "file_id": "222", "pickcode": "pc888", "size": 12, "sha1": ""}

        # 首轮返回不匹配的 SHA1 -> FAILED + 持久化 content_conflict
        r1 = pt_verifier.verify_pipeline_task(
            self.store, pid,
            cloud_lookup=lambda _p: {**base_remote, "sha1": hashlib.sha1(b"changed-data").hexdigest()},
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now,
        )
        self.assertEqual(r1["state"], "FAILED")

        # 第二轮返回无 SHA1 响应 -> 必须持续拦截，不可降级 pickcode_size
        r2 = pt_verifier.verify_pipeline_task(
            self.store, pid,
            cloud_lookup=lambda _p: base_remote,
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now + 7200_000,
        )
        self.assertEqual(r2["state"], "FAILED")
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=self.now + 7200_000)
        self.assertFalse(ev["eligible"])
        det = json.loads(ev["files"][0]["verify_detail_json"])
        self.assertTrue(det["content_conflict"])
        self.assertEqual(det["sha1_mode"], "content_conflict_unconfirmed")

        # 取得与本地一致的 SHA1 后恢复通过
        r3 = pt_verifier.verify_pipeline_task(
            self.store, pid,
            cloud_lookup=lambda _p: {**base_remote, "sha1": hashlib.sha1(b"example-data").hexdigest()},
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now + 7300_000,
        )
        self.assertEqual(r3["state"], "VERIFIED")
        self.assertTrue(pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=self.now + 7300_000)["eligible"])

    def test_2_b_equal_length_local_replacement_blocked_even_after_expiry(self) -> None:
        """B (F05/F06/F16): 核验通过后，源或整理路径被等长新 inode 替换，过期重验不得将其建立为新基准。"""
        src = self.root / "f06.mkv"
        dest = self.root / "dest_f06.mkv"
        src.write_bytes(b"example-data")
        pid, _ = self._seed("2" * 40, src, dest)
        remote = {"exists": True, "file_id": "222", "pickcode": "pc888", "size": 12, "sha1": ""}

        # 首次正常核验通过
        r1 = pt_verifier.verify_pipeline_task(
            self.store, pid, cloud_lookup=lambda _p: remote,
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now - 9 * 86400_000,
        )
        self.assertEqual(r1["state"], "VERIFIED")

        # 替换为等长不同内容新 inode
        tmp = src.with_suffix(".tmp")
        tmp.write_bytes(b"changed-data")
        tmp.replace(src)

        # 过期后重新核验，无 SHA1 时必须阻断且保留原基准
        r2 = pt_verifier.verify_pipeline_task(
            self.store, pid, cloud_lookup=lambda _p: remote,
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now,
        )
        self.assertNotEqual(r2["state"], "VERIFIED")
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=self.now)
        self.assertFalse(ev["eligible"])
        det = json.loads(ev["files"][0]["verify_detail_json"])
        self.assertTrue(det["local_identity_unconfirmed"])

    def test_3_c_d_e_src_toctou_async_empty_rejected_and_legacy_v77_blocked(self) -> None:
        """C (F04) + D (F01-F03) + E (F13): 补删源路径 TOCTOU 保护、异步空选拒绝、旧版有 local_stat 记录取消自动资格。"""
        # F04: qB 调用期间源路径被替换，qB 确认不存在时绝不 unlink 新源文件
        src = self.root / "f04.mkv"
        src.write_bytes(b"example-data")
        pid, _ = self._seed("3" * 40, src, self.root / "dest_f04.mkv")
        remote = {"exists": True, "file_id": "222", "pickcode": "pc888", "size": 12, "sha1": ""}
        pt_verifier.verify_pipeline_task(
            self.store, pid, cloud_lookup=lambda _p: remote,
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now,
        )

        def swap_src(*_args):
            tmp = src.with_suffix(".tmp")
            tmp.write_bytes(b"new unrelated content")
            tmp.replace(src)
            return False

        res_f04 = pt_cleanup.execute_cleanup(
            self.store, phase="full", intent="auto", allow_auto=True,
            pipeline_ids=[pid], dry_run=False, now=self.now,
            qb_deleter=swap_src, qb_checker=lambda *_: False,
        )
        self.assertEqual(res_f04["cleaned_count"], 0)
        self.assertTrue(src.exists())

        # F01/F02/F03: run_pt_cleanup 对未确认与空数组均拒绝
        inst = plugin.PT115Orchestrator()
        inst._writable_store = lambda: contextlib.nullcontext(self.store)
        inst._settings = plugin.Settings()
        inst._core_jobs = SimpleNamespace(submit=lambda _k, fn: fn(lambda *_a: None, threading.Event())[0])
        with self.assertRaises(plugin.HTTPException) as ctx1:
            inst.run_pt_cleanup({"dry_run": False, "confirmed": False, "async_mode": True, "pipeline_ids": []})
        self.assertEqual(ctx1.exception.status_code, 403)
        with self.assertRaises(plugin.HTTPException) as ctx2:
            inst.run_pt_cleanup({"dry_run": False, "confirmed": True, "async_mode": True, "pipeline_ids": []})
        self.assertEqual(ctx2.exception.status_code, 422)

        # F13: 带 local_stat 但无 evidence_version 的 v0.9.77 旧证据在 auto 意图下被阻断
        src_old = self.root / "f13.mkv"
        src_old.write_bytes(b"example-data")
        pid_old, _ = self._seed("4" * 40, src_old, self.root / "dest_f13.mkv")
        pt_verifier.verify_pipeline_task(
            self.store, pid_old, cloud_lookup=lambda _p: remote,
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now,
        )
        with self.store.write() as db:
            det = json.loads(db.execute("SELECT verify_detail_json FROM pt_pipeline_files WHERE pipeline_id=?", (pid_old,)).fetchone()[0])
            det.pop("evidence_version", None)
            db.execute("UPDATE pt_pipeline_files SET verify_detail_json=? WHERE pipeline_id=?", (json.dumps(det), pid_old))
        ev_old = pt_cleanup.evaluate_cleanup_gates(self.store, pid_old, phase="full", intent="auto", now=self.now)
        self.assertFalse(ev_old["eligible"])

    def test_4_f07_f08_f09_readonly_list_replacement_verify_and_batch_confirm(self) -> None:
        """F07 读列表零写库 + F08 洗版新版独立云端核验写入 replacement_verified_at + F09 批量单目标确认。"""
        # F07
        src7 = self.root / "f07.mkv"
        src7.write_bytes(b"example-data")
        pid7, sp7 = self._seed("5" * 40, src7, self.root / "dest_f07.mkv")
        remote = {"exists": True, "file_id": "222", "pickcode": "pc888", "size": 12, "sha1": ""}
        pt_verifier.verify_pipeline_task(
            self.store, pid7, cloud_lookup=lambda _p: remote,
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now,
        )
        with self.store.write() as db:
            db.execute("UPDATE pt_pipeline_tasks SET state='TRANSFERRED', last_error='untested', verified_at=0 WHERE pipeline_id=?", (pid7,))
        sp7.write_bytes(b"")
        pt_pipeline.list_pipeline_tasks(self.store)
        with self.store.read() as db:
            row7 = db.execute("SELECT state, last_error FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid7,)).fetchone()
        self.assertEqual(row7["state"], "TRANSFERRED")
        self.assertEqual(row7["last_error"], "untested")

        # F08
        src8 = self.root / "f08.mkv"
        src8.write_bytes(b"example-data")
        pid8, sp8 = self._seed("6" * 40, src8, self.root / "dest_f08.mkv")
        new_strm = self.root / "new_f08.strm"
        new_strm.write_text("http://localhost/play?pickcode=pc999", encoding="utf-8")
        with self.store.write() as db:
            plugin.core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, object_id, provider_id, pickcode,
                    size, cloud_path, strm_path, strm_status, replacement_verified_at, updated_at
                ) VALUES ('movie:300','movie','300','Test Movie','555','555','pc999',
                          55,'/115/Movies/new.mkv',?,'present',0,?)
                """,
                (str(new_strm), self.now - 86400_000),
            )
            db.execute("UPDATE pt_pipeline_tasks SET verified_at=0, state='SEEDING' WHERE pipeline_id=?", (pid8,))
        sp8.unlink()
        seen_paths: list[str] = []

        def rep_lookup(path: str):
            seen_paths.append(path)
            if path.endswith("/new.mkv"):
                return {"exists": True, "file_id": "555", "size": 55, "pickcode": "pc999"}
            return {"exists": False}

        pt_verifier.verify_pipeline_task(
            self.store, pid8, cloud_lookup=rep_lookup,
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now,
        )
        self.assertIn("/115/Movies/new.mkv", seen_paths)
        with self.store.read() as db:
            rep_ts = db.execute("SELECT replacement_verified_at FROM core_library_ledger WHERE cloud_path='/115/Movies/new.mkv'").fetchone()[0]
        self.assertGreater(int(rep_ts), 0)

        # F09
        src9 = self.root / "f09.mkv"
        src9.write_bytes(b"example-data")
        pid9, sp9 = self._seed("7" * 40, src9, self.root / "dest_f09.mkv")
        pt_verifier.verify_pipeline_task(
            self.store, pid9, cloud_lookup=lambda _p: remote,
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now,
        )
        sp9.write_text("http://localhost/play?pickcode=pc333", encoding="utf-8")
        other = {**remote, "file_id": "333", "pickcode": "pc333"}
        pt_verifier.verify_pipeline_task(
            self.store, pid9, cloud_lookup=lambda _p: other,
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now + 1000,
        )
        pt_verifier.verify_pending_tasks(
            self.store, pipeline_ids=[pid9], cloud_lookup=lambda _p: other,
            local_fast=False, force_reverify=True, confirm_identity=True, sync_ledger=False, now=self.now + 2000,
        )
        with self.store.read() as db:
            det9 = json.loads(db.execute("SELECT verify_detail_json FROM pt_pipeline_files WHERE pipeline_id=?", (pid9,)).fetchone()[0])
        self.assertEqual(det9["sha1_mode"], "pickcode_size")


if __name__ == "__main__":
    unittest.main()
