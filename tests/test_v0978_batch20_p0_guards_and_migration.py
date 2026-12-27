"""v0.9.78 第二十批回归测试：P0-A~E、旧核验记录迁移、P1/P2（S01–S15 / U02–U03）。"""
from __future__ import annotations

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
pt_scheduler = plugin.pt_scheduler
pt_verifier = plugin.pt_verifier
qb = plugin.qb


class Batch20P0GuardsAndMigrationTests(unittest.TestCase):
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

    def _seed(
        self,
        ih: str,
        src: Path,
        dest: Path,
        *,
        cloud_fileid: str = "111",
        cloud_pickcode: str = "pc888",
        verified: bool = True,
        evidence_version: int = 2,
    ) -> tuple[str, Path]:
        payload = src.read_bytes()
        sha1 = hashlib.sha1(payload).hexdigest()
        strm = self.root / f"{ih[:8]}.strm"
        strm.write_text(f"http://127.0.0.1:3000/play?pickcode={cloud_pickcode}", encoding="utf-8")
        pid = f"qb-main:{ih}"
        st = src.stat()
        local_stat = {"dev": int(st.st_dev), "ino": int(st.st_ino), "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}
        detail: dict = {
            "cloud_exists": True,
            "size_ok": True,
            "sha1_ok": True,
            "evidence_ok": True,
            "sha1_mode": "strict_sha1",
            "strm": {"exists": True, "readable": True, "matches_cloud": True},
            "ffprobe": {"checked": True, "ok": True},
            "metadata": {"ok": True},
        }
        if evidence_version >= 2:
            detail["evidence_version"] = evidence_version
            detail["local_stat"] = local_stat
            detail["src_stat"] = local_stat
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
                ) VALUES (?, 'movie:300', 'movie', '300', 'Test Movie', ?, 'qb-main', ?, ?, ?, ?, ?, ?)
                """,
                (pid, tid, ih, "VERIFIED" if verified else "UPLOADED", len(payload),
                 (self.now - 60_000) if verified else 0, self.now - 120_000, self.now - 60_000),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, cloud_fileid, cloud_pickcode, cloud_size, cloud_sha1, local_sha1,
                    strm_path, size, upload_status, verify_status, verify_detail_json,
                    strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'f1', ?, ?, '/115/Movies/Test.mkv', ?, ?, ?, ?, ?, ?, ?,
                          'SUCCESS', ?, ?, 1, 1, 1, ?, ?)
                """,
                (
                    pid, tid, str(src), str(dest), cloud_fileid, cloud_pickcode,
                    len(payload), sha1 if verified else "", sha1 if verified else "",
                    str(strm), len(payload),
                    "VERIFIED" if verified else "PENDING",
                    json.dumps(detail, ensure_ascii=False) if verified else "{}",
                    "VERIFIED" if verified else "UPLOADED", self.now - 60_000,
                ),
            )
        return pid, strm

    def test_1_p0_a_identity_change_persists_across_repeated_verifies_until_confirmed(self) -> None:
        """P0-A (S01/S15): 云端对象身份变化在两轮/十轮重验、快检、查询超时、重启 Store 后仍持续拦截，仅独立 SHA1 或显式确认恢复。"""
        src = self.root / "p0a.mkv"
        src.write_bytes(b"example-data")
        pid, strm = self._seed("1" * 40, src, self.root / "dest_p0a.mkv", cloud_fileid="111", cloud_pickcode="pc888")
        strm.write_text("http://127.0.0.1:3000/play?pickcode=pc222", encoding="utf-8")
        new_remote = {"exists": True, "file_id": "222", "pickcode": "pc222", "size": 12, "sha1": ""}

        # 连续 10 轮相同响应重复核验均持续拦截
        for i in range(10):
            vr = pt_verifier.verify_pipeline_task(
                self.store, pid, cloud_lookup=lambda _p: new_remote,
                local_fast=False, force_reverify=True, sync_ledger=False, now=self.now + i * 60_000,
            )
            self.assertNotEqual(vr["state"], "VERIFIED")
            ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=self.now + i * 60_000)
            self.assertFalse(ev["eligible"])
            det = json.loads(ev["files"][0]["verify_detail_json"])
            self.assertEqual(det["sha1_mode"], "identity_changed_unconfirmed")
            self.assertTrue(det["identity_unconfirmed"])

        # 快检与查询超时均不能解除拦截
        pt_verifier.verify_pipeline_task(self.store, pid, local_fast=True, sync_ledger=False, now=self.now + 700_000)
        self.assertFalse(pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=self.now + 700_000)["eligible"])
        pt_verifier.verify_pipeline_task(
            self.store, pid, cloud_lookup=lambda _p: None,
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now + 750_000,
        )
        self.assertFalse(pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=self.now + 750_000)["eligible"])

        # 模拟进程重启：关闭并重新打开新 Store 实例，再次收到相同远端响应仍持续拦截
        db_path = self.store.path
        self.store.stop()
        restarted = plugin.Store(db_path)
        restarted.start()
        self.store = restarted
        vr_restart = pt_verifier.verify_pipeline_task(
            self.store, pid, cloud_lookup=lambda _p: new_remote,
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now + 800_000,
        )
        self.assertNotEqual(vr_restart["state"], "VERIFIED")
        self.assertFalse(pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=self.now + 800_000)["eligible"])

        # 1) 显式确认（confirm_identity=True）可解除拦截恢复通过
        vr_confirmed = pt_verifier.verify_pipeline_task(
            self.store, pid, cloud_lookup=lambda _p: new_remote,
            local_fast=False, force_reverify=True, confirm_identity=True, sync_ledger=False, now=self.now + 850_000,
        )
        self.assertEqual(vr_confirmed["state"], "VERIFIED")
        ev_confirmed = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=self.now + 850_000)
        self.assertTrue(ev_confirmed["eligible"], ev_confirmed["blocked_reasons"])

        # 2) 再次更换对象并拿到匹配本地文件的独立 SHA1 也可自动恢复通过
        strm.write_text("http://127.0.0.1:3000/play?pickcode=pc333", encoding="utf-8")
        sha1_remote = {"exists": True, "file_id": "333", "pickcode": "pc333", "size": 12, "sha1": hashlib.sha1(b"example-data").hexdigest()}
        vr_ok = pt_verifier.verify_pipeline_task(
            self.store, pid, cloud_lookup=lambda _p: sha1_remote,
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now + 900_000,
        )
        self.assertEqual(vr_ok["state"], "VERIFIED")
        ev_ok = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=self.now + 900_000)
        self.assertTrue(ev_ok["eligible"], ev_ok["blocked_reasons"])

    def test_2_p0_b_local_file_change_invalidates_evidence_and_blocks_delete(self) -> None:
        """P0-B (S06/S07): 核验前或核验后本地源文件大小/inode 变化均立即作废旧证据，禁止删种。"""
        src = self.root / "p0b.mkv"
        src.write_bytes(b"example-data")
        pid, _strm = self._seed("2" * 40, src, self.root / "dest_p0b.mkv")
        src.unlink()
        src.write_bytes(b"now different length")

        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=self.now + 60_000)
        self.assertFalse(ev["eligible"])

        # 无 SHA1 核验时实际文件 20B 与数据库/云端 12B 冲突也必须阻断
        vr = pt_verifier.verify_pipeline_task(
            self.store, pid,
            cloud_lookup=lambda _p: {"exists": True, "file_id": "111", "pickcode": "pc888", "size": 12, "sha1": ""},
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now + 60_000,
        )
        self.assertEqual(vr["state"], "FAILED")

    def test_3_p0_c_dest_path_reuse_without_sha1_and_toctou_swap_preserved(self) -> None:
        """P0-C (S04/S05): 无 SHA1 且源消失时整理目录等长新文件保留；qB 删种期间被替换的整理文件不 unlink。"""
        # S04
        src1 = self.root / "s04_src.mkv"
        dest1 = self.root / "s04_dest.mkv"
        src1.write_bytes(b"example-data")
        pid1, _ = self._seed("3" * 40, src1, dest1, verified=False)
        pt_verifier.verify_pipeline_task(
            self.store, pid1,
            cloud_lookup=lambda _p: {"exists": True, "file_id": "111", "pickcode": "pc888", "size": 12, "sha1": ""},
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now,
        )
        src1.unlink()
        dest1.write_bytes(b"changed-data")
        r1 = pt_cleanup.execute_cleanup(
            self.store, phase="full", confirmed=True, pipeline_ids=[pid1], dry_run=False,
            now=self.now, qb_deleter=lambda *_: False, qb_checker=lambda *_: False,
        )
        self.assertEqual(r1["cleaned_count"], 0)
        self.assertTrue(dest1.exists())

        # S05
        src2 = self.root / "s05_src.mkv"
        dest2 = self.root / "s05_dest.mkv"
        src2.write_bytes(b"example-data")
        os.link(src2, dest2)
        pid2, _ = self._seed("4" * 40, src2, dest2)

        def swap_during_qb(*_args):
            src2.unlink()
            tmp = dest2.with_suffix(".tmp")
            tmp.write_bytes(b"changed-data")
            tmp.replace(dest2)
            return True

        r2 = pt_cleanup.execute_cleanup(
            self.store, phase="full", confirmed=True, pipeline_ids=[pid2], dry_run=False,
            now=self.now, qb_deleter=swap_during_qb, qb_checker=lambda *_: False,
        )
        self.assertEqual(r2["cleaned_count"], 0)
        self.assertTrue(dest2.exists())

    def test_4_p0_d_e_replacement_requires_independent_verify_and_empty_auto_list_noop(self) -> None:
        """P0-D (S02) & P0-E (S03): 洗版仅凭账本 updated_at 不放行；自动空列表与全空白 ID 不执行删除。"""
        src = self.root / "s02.mkv"
        src.write_bytes(b"example-data")
        pid, strm = self._seed("5" * 40, src, self.root / "dest_s02.mkv")
        new_strm = self.root / "new.strm"
        new_strm.write_text("http://127.0.0.1:3000/play?pickcode=pc999", encoding="utf-8")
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
            db.execute("UPDATE pt_pipeline_tasks SET verified_at=0, state='SEEDING' WHERE pipeline_id=?", (pid,))
        strm.unlink()
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=self.now)
        self.assertFalse(ev["replacement_evidence"]["matched"])
        self.assertFalse(ev["eligible"])

        # P0-E: 空列表与全空白 ID 均 0 删除
        src2 = self.root / "s03.mkv"
        src2.write_bytes(b"example-data")
        self._seed("6" * 40, src2, self.root / "dest_s03.mkv")
        for empty_ids in ([], ["", "  "]):
            r = pt_cleanup.execute_cleanup(
                self.store, pipeline_ids=empty_ids, intent="auto", allow_auto=True,
                dry_run=False, now=self.now, qb_deleter=lambda *_: True, qb_checker=lambda *_: False,
            )
            self.assertEqual(r["cleaned_count"], 0)
            self.assertTrue(src2.exists())

    def test_5_legacy_upgrade_and_p1_p2_guards(self) -> None:
        """旧记录迁移(U02/U03) + S08 字节预算 + S09/S14 重复满页 + S12 只读不改库 + S13 sha1_ok=False。"""
        # 旧版无 evidence_version 记录在 auto 意图下被拦截
        src = self.root / "legacy.mkv"
        src.write_bytes(b"example-data")
        pid_old, _ = self._seed("7" * 40, src, self.root / "dest_old.mkv", evidence_version=0)
        ev_old = pt_cleanup.evaluate_cleanup_gates(self.store, pid_old, phase="full", intent="auto", now=self.now)
        self.assertFalse(ev_old["eligible"])

        # S13: pickcode_size 不得将 sha1_ok 置真
        src_pc = self.root / "pc_only.mkv"
        src_pc.write_bytes(b"example-data")
        pid_pc, _ = self._seed("8" * 40, src_pc, self.root / "dest_pc.mkv", verified=False)
        pt_verifier.verify_pipeline_task(
            self.store, pid_pc,
            cloud_lookup=lambda _p: {"exists": True, "file_id": "111", "pickcode": "pc888", "size": 12, "sha1": ""},
            local_fast=False, force_reverify=True, sync_ledger=False, now=self.now,
        )
        ev_pc = pt_cleanup.evaluate_cleanup_gates(self.store, pid_pc, phase="full", intent="auto", now=self.now)
        det_pc = json.loads(ev_pc["files"][0]["verify_detail_json"])
        self.assertEqual(det_pc["sha1_mode"], "pickcode_size")
        self.assertFalse(det_pc["sha1_ok"])
        self.assertTrue(ev_pc["eligible"])

        # S12: 空 STRM 的 TRANSFERRED 任务读列表后状态不变
        src_s12 = self.root / "s12.mkv"
        src_s12.write_bytes(b"example-data")
        pid_s12, sp_s12 = self._seed("9" * 40, src_s12, self.root / "dest_s12.mkv", verified=False)
        sp_s12.write_bytes(b"")
        with self.store.write() as db:
            db.execute("UPDATE pt_pipeline_tasks SET state='TRANSFERRED', verified_at=0 WHERE pipeline_id=?", (pid_s12,))
        item = next(x for x in pt_pipeline.list_pipeline_tasks(self.store)["items"] if x["pipeline_id"] == pid_s12)
        self.assertEqual(item["state"], "TRANSFERRED")
        self.assertEqual(item["ready_files"], 0)
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT state FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid_s12,)).fetchone()[0], "TRANSFERRED")

        # S08: 1 GiB 预算剩 1 MiB 仍为 budget_ok=True
        pt_pipeline.save_pt_config(self.store, {"pt_monthly_budget_gb": 1.0})
        used = 1024 ** 3 - 1024 ** 2
        with self.store.write() as db:
            tid = db.execute("SELECT id FROM torrent_tasks LIMIT 1").fetchone()[0]
            sid = db.execute(
                "INSERT INTO download_samples(task_id, observed_at, revision, status, downloaded_bytes) VALUES (?, ?, 2, 'COMPLETE', ?)",
                (tid, self.now - 1000, used),
            ).lastrowid
            db.execute(
                "INSERT INTO pt_usage(sample_id, site_name, counted_bytes, multiplier_ppm, estimated_bytes, estimated_remainder, attribution) VALUES (?, 'S', ?, 1000000, ?, 0, 'known')",
                (sid, used, used),
            )
        bp = pt_scheduler.get_backpressure_status(self.store, disk_free_fn=lambda: 500.0, now=self.now)
        self.assertTrue(bp["budget_ok"])

        # S09 / S14: 重复满页快照不完整，不累计 missing_count
        reader = object.__new__(qb.QbReader)
        reader.client = SimpleNamespace(torrents_info=lambda limit, offset: [{"hash": f"{i:040x}"} for i in range(1, limit + 1)])
        rows = reader.all_torrents()
        self.assertEqual(len(rows), 500)
        self.assertFalse(reader.last_snapshot_complete)


if __name__ == "__main__":
    unittest.main()
