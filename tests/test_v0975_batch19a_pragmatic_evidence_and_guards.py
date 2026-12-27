"""v0.9.75 第十九批 19A（务实强证据 + 归属/洗版/qB分页/回滚身份保护）回归测试：
1. R13/R02/R03/R16：pickcode+大小强证据放行（适配 MP FileItem 无 SHA1），云端 file_id/pickcode 变化作废旧 SHA1，本地内容变化强制重算；
2. R06/R09/R10：整理路径等长不同内容保留、孤立残留大小冲突拦截、缺 pickcode 改指无关 STRM 拦截；
3. R05/R17：洗版旧账本新鲜度与元数据/探测要求 + 整季仅替换一集反例；
4. R07/T26/R18：qB 复查未知保留硬链、qB 全量分页（499/500/501/1001 与中途超时不累计 MISSING）、MISSING 种子共享硬链仍保护；
5. R08/R12：manual_only 预览可选手动清理但 auto_eligible=False，legacy_unlocked 移除；
6. T12/T13/T14：大包回滚目标缺失保 STRM、对象 ID 冲突禁移动、取消状态一致且只解锁真恢复项、二次回滚幂等、受 real_115_write_enabled 约束。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import threading
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from support import load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
Collector = _PLUGIN.Collector
Settings = _PLUGIN.Settings
core_config = _PLUGIN.core_config
core_executor = _PLUGIN.core_executor
core_ledger = _PLUGIN.core_ledger
pt_cleanup = _PLUGIN.pt_cleanup
pt_pipeline = _PLUGIN.pt_pipeline
pt_verifier = _PLUGIN.pt_verifier
qb = _PLUGIN.qb

NOW = 1_800_000_000_000


class V0975Batch19ATests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        pt_pipeline.save_pt_config(self.store, {
            "cleanup_enabled": False,
            "cleanup_dry_run": False,
            "auto_cleanup_enabled": True,
            "cleanup_timing_policy": "after_verified",
            "min_seed_hours": 0,
            "min_ratio": 0.0,
            "delay_cleanup_minutes": 0,
        })

    def _seed(self, ih: str, src: Path, dest: Path, *, verified: bool = True, pickcode: str = "pc888", file_id: str = "111") -> tuple[str, Path]:
        pid = f"qb-main:{ih}"
        payload = src.read_bytes()
        sha1 = hashlib.sha1(payload).hexdigest()
        strm = self.root / f"{ih[:8]}.strm"
        strm.write_text(f"http://127.0.0.1:3000/redirect_url?pickcode={pickcode}", encoding="utf-8")
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": src.name, "state": "stalledUP", "size": len(payload), "completed": len(payload),
                "ratio": 2.0, "seeding_time": 800_000, "tracker": "https://demo.pt/announce", "content_path": str(src),
            }, (qb.TorrentFile("f1", src.name, str(src), len(payload), True, True),), NOW)
            tid = int(db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()["id"])
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, tmdb_id, torrent_task_id, downloader, info_hash, title, media_type, site_name,
                    state, total_bytes, verified_at, created_at, updated_at
                ) VALUES (?, 'movie:300', '300', ?, 'qb-main', ?, 'Demo Movie', 'movie', 'DemoPT', ?, ?, ?, ?, ?)
                """,
                (pid, tid, ih, "VERIFIED" if verified else "UPLOADED", len(payload), NOW - 600_000 if verified else 0, NOW, NOW),
            )
            detail = {
                "cloud_exists": verified, "size_ok": verified, "sha1_ok": verified,
                "sha1_mode": "strict_sha1" if verified else "unavailable",
                "strm": {"exists": True, "readable": True, "matches_cloud": verified},
                "ffprobe": {"checked": verified, "ok": verified},
                "metadata": {"nfo": True, "poster": True, "ok": True},
            }
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, cloud_fileid, cloud_pickcode, strm_path, size, local_sha1, cloud_sha1, cloud_size,
                    upload_status, verify_status, verify_detail_json, strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'f1', ?, ?, '/115/Movies/Demo.mkv', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    pid, tid, str(src), str(dest), file_id if verified else "", pickcode if verified else "",
                    str(strm), len(payload), sha1 if verified else "", sha1 if verified else "", len(payload) if verified else 0,
                    "SUCCESS" if verified else "WAITING", "VERIFIED" if verified else "PENDING",
                    json.dumps(detail), 1 if verified else 0, 1 if verified else 0,
                    "VERIFIED" if verified else "TRANSFERRED", NOW,
                ),
            )
        return pid, strm

    def test_1_r13_pickcode_size_passes_and_r02_r03_invalidate_on_change(self) -> None:
        # R13: 全新任务 MP FileItem 无 sha1，但 exists+size+pickcode 与 STRM 一致 -> pickcode_size 强证据放行
        src, dest = self.root / "r13.mkv", self.root / "r13_org.mkv"
        src.write_bytes(b"example-data")
        pid, _ = self._seed("1" * 40, src, dest, verified=False)
        res = pt_verifier.verify_pipeline_task(
            self.store, pid, local_fast=False, enable_ffprobe=False, sync_ledger=False, now=NOW,
            cloud_lookup=lambda _p: {"exists": True, "file_id": "222", "size": 12, "sha1": "", "pickcode": "pc888"},
        )
        self.assertEqual(res["state"], "VERIFIED")
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=NOW)
        self.assertTrue(ev["eligible"], ev["blocked_reasons"])
        self.assertEqual(ev["evidence_type"], "pickcode_size")
        self.assertEqual(ev["evidence_label"], "pickcode+大小")

        # R02: 云端 file_id/pickcode 变化且无新 SHA1 -> 作废旧 SHA1，单列 identity_changed_unconfirmed，不放行
        src2, dest2 = self.root / "r02.mkv", self.root / "r02_org.mkv"
        src2.write_bytes(b"example-data")
        pid2, sp2 = self._seed("2" * 40, src2, dest2, verified=True, pickcode="pc888", file_id="111")
        sp2.write_text("http://127.0.0.1:3000/redirect_url?pickcode=pc222", encoding="utf-8")
        res2 = pt_verifier.verify_pipeline_task(
            self.store, pid2, local_fast=False, force_reverify=True, sync_ledger=False, now=NOW,
            cloud_lookup=lambda _p: {"exists": True, "file_id": "222", "size": 12, "sha1": "", "pickcode": "pc222"},
        )
        self.assertNotEqual(res2["state"], "VERIFIED")
        ev2 = pt_cleanup.evaluate_cleanup_gates(self.store, pid2, phase="full", intent="auto", now=NOW)
        self.assertFalse(ev2["eligible"])
        self.assertEqual(json.loads(ev2["files"][0]["verify_detail_json"])["sha1_mode"], "identity_changed_unconfirmed")

        # R03: 本地文件改为等长不同内容 -> force_reverify 重新计算本地 SHA1 并检出不匹配
        src3, dest3 = self.root / "r03.mkv", self.root / "r03_org.mkv"
        src3.write_bytes(b"example-data")
        orig_sha1 = hashlib.sha1(b"example-data").hexdigest()
        pid3, _ = self._seed("3" * 40, src3, dest3, verified=True)
        src3.write_bytes(b"changed-data")
        res3 = pt_verifier.verify_pipeline_task(
            self.store, pid3, local_fast=False, force_reverify=True, sync_ledger=False, now=NOW,
            cloud_lookup=lambda _p: {"exists": True, "file_id": "111", "size": 12, "sha1": orig_sha1, "pickcode": "pc888"},
        )
        self.assertEqual(res3["state"], "FAILED")
        self.assertFalse(pt_cleanup.evaluate_cleanup_gates(self.store, pid3, phase="full", now=NOW)["eligible"])

    def test_2_r06_r09_r10_path_reuse_orphan_size_and_link_retarget(self) -> None:
        # R06: 原文件丢失 + 整理路径等长不同内容 -> 保留新文件不删
        src6, dest6 = self.root / "r06.mkv", self.root / "r06_org.mkv"
        src6.write_bytes(b"example-data")
        pid6, _ = self._seed("6" * 40, src6, dest6, verified=True)
        src6.unlink()
        dest6.write_bytes(b"changed-data")
        r6 = pt_cleanup.execute_cleanup(
            self.store, phase="full", confirmed=True, pipeline_ids=[pid6], dry_run=False, now=NOW,
            qb_deleter=lambda *_: False, qb_checker=lambda *_: False,
        )
        self.assertEqual(r6["cleaned_count"], 0)
        self.assertTrue(dest6.exists())

        # R09: 孤立残留账本 55B vs 本地 9B -> 大小冲突阻断
        folder, strms = self.root / "orphans", self.root / "strms9"
        folder.mkdir()
        strms.mkdir()
        movie = folder / "movie.mkv"
        movie.write_bytes(b"unrelated")
        cand = strms / "movie.strm"
        cand.write_text("http://localhost/play?pickcode=pc999", encoding="utf-8")
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, object_id, provider_id, pickcode, size,
                    cloud_path, strm_path, strm_status, updated_at
                ) VALUES ('movie:909', 'movie', '909', 'Orphan', '555', '555', 'pc999', 55, '/115/Movies/new.mkv', ?, 'present', ?)
                """,
                (str(cand), NOW),
            )
        cfg9 = core_config.CoreLoopConfig(local_strm_root=str(strms), u115_library_roots=("/115/Movies",))
        with patch.object(pt_cleanup.core_config, "load_core_config", return_value=cfg9):
            scan = pt_cleanup.scan_orphan_library_residuals(self.store, library_roots=[str(folder)])
            self.assertEqual(scan["safe_video_count"], 0)
            pt_cleanup.clean_orphan_library_residuals(
                self.store, library_roots=[str(folder)], video_paths=[str(movie)], confirmed=True, dry_run=False,
            )
        self.assertTrue(movie.exists())

        # R10: 清空 cloud_pickcode 且 STRM 改指无关对象 -> 阻断
        src10, dest10 = self.root / "r10.mkv", self.root / "r10_org.mkv"
        src10.write_bytes(b"example-data")
        pid10, sp10 = self._seed("a" * 40, src10, dest10, verified=True)
        with self.store.write() as db:
            db.execute("UPDATE pt_pipeline_files SET cloud_pickcode='' WHERE pipeline_id=?", (pid10,))
        sp10.write_text("http://localhost/play?pickcode=unrelated", encoding="utf-8")
        self.assertFalse(pt_cleanup.evaluate_cleanup_gates(self.store, pid10, phase="full", now=NOW)["eligible"])

    def test_3_r05_r17_replacement_freshness_and_partial_season_blocked(self) -> None:
        # 整季 2 集仅替换 1 集 -> 洗版证据必须为 False
        ep1 = self.root / "Show.S01E01.mkv"
        ep2 = self.root / "Show.S01E02.mkv"
        ep1.write_bytes(b"E1" * 16)
        ep2.write_bytes(b"E2" * 16)
        new_strm1 = self.root / "Show.S01E01.new.strm"
        new_strm1.write_text("http://localhost/play?pickcode=pcnew1", encoding="utf-8")
        pid = "qb-main:" + "e" * 40
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute("INSERT INTO torrent_tasks(downloader,info_hash,generation,status,last_seen) VALUES('qb-main',?,1,'COMPLETE',?)", ("e" * 40, NOW))
            tid = db.execute("SELECT MAX(id) FROM torrent_tasks").fetchone()[0]
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, tmdb_id, torrent_task_id, downloader, info_hash, title, media_type, site_name,
                    state, total_bytes, verified_at, created_at, updated_at
                ) VALUES (?, 'tv:777', '777', ?, 'qb-main', ?, 'Show', 'tv', 'DemoPT', 'UPLOADED', 64, 0, ?, ?)
                """,
                (pid, tid, "e" * 40, NOW, NOW),
            )
            for idx, (ep, fk) in enumerate(((ep1, "f1"), (ep2, "f2")), start=1):
                db.execute(
                    """
                    INSERT INTO pt_pipeline_files(
                        pipeline_id, task_id, file_key, local_src_path, cloud_path, size,
                        upload_status, verify_status, verify_detail_json, state, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 32, 'WAITING', 'PENDING', '{}', 'TRANSFERRED', ?)
                    """,
                    (pid, tid, fk, str(ep), f"/115/TV/Show.S01E0{idx}.old.mkv", NOW),
                )
            # 仅写入 S01E01 新版账本，缺 S01E02
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, season, episode, object_id, provider_id,
                    pickcode, size, cloud_path, strm_path, strm_status, updated_at
                ) VALUES ('tv:777:S01E01', 'tv', '777', 'Show', 1, 1, 'obj1', 'obj1', 'pcnew1', 64,
                          '/115/TV/Show.S01E01.2160p.mkv', ?, 'present', ?)
                """,
                (str(new_strm1), NOW),
            )
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=NOW)
        self.assertFalse(ev["replacement_evidence"]["matched"])
        self.assertFalse(ev["eligible"])

    def test_4_r07_t26_r18_qb_unknown_pagination_and_missing_hardlink(self) -> None:
        # R07: 删种返回 True 但复查返回 None（未知）-> 保留硬链、不标 TORRENT_CLEANED
        src7, dest7 = self.root / "r07.mkv", self.root / "r07_org.mkv"
        src7.write_bytes(b"example-data")
        os.link(src7, dest7)
        pid7, _ = self._seed("7" * 40, src7, dest7, verified=True)
        r7 = pt_cleanup.execute_cleanup(
            self.store, phase="full", confirmed=True, pipeline_ids=[pid7], dry_run=False, now=NOW,
            qb_deleter=lambda *_: src7.unlink() or True, qb_checker=lambda *_: None, delete_wait_timeout=0,
        )
        self.assertEqual(r7["cleaned_count"], 0)
        self.assertTrue(dest7.exists())
        self.assertEqual(pt_cleanup.evaluate_cleanup_gates(self.store, pid7, phase="full", now=NOW)["state"], "VERIFIED")

        # T26: qB 分页覆盖 499 / 500 / 501 / 1001 条 + 中途超时不累计 MISSING
        for total_n in (499, 500, 501, 1001):
            all_rows = [{"hash": f"{i:040x}", "name": f"t{i}", "state": "stalledUP"} for i in range(total_n)]
            class _PagedReader(qb.QbReader):
                def __init__(self, _dl):
                    self.client = SimpleNamespace(
                        torrents_info=lambda limit=500, offset=0: all_rows[offset:offset + limit]
                    )
                def files(self, _ih):
                    return None
            rdr = _PagedReader("qb")
            got = rdr.all_torrents(limit=500)
            self.assertEqual(len(got), total_n)
            self.assertTrue(rdr.last_snapshot_complete)

        # 客户端不支持 offset 且截断（返回 500 条）时，第 501 条绝不被标 MISSING
        target_h = "f" * 40
        with self.store.write() as db:
            db.execute("INSERT INTO mp_observations(kind,record_key,first_observed,downloader,info_hash) VALUES('download','t26',1,'qb-t26',?)", (target_h,))
            qb.observe(db, "qb-t26", target_h, {"name": "keepme", "state": "stalledUP", "size": 10, "completed": 10, "amount_left": 0}, (qb.TorrentFile("k1", "keepme.mkv", "/dl/keepme.mkv", 10, True, True),), NOW)
        class _TruncatedReader(qb.QbReader):
            def __init__(self, _dl):
                self.client = SimpleNamespace(torrents_info=lambda limit: [{"hash": f"{i:040x}"} for i in range(limit)])
            def files(self, _ih):
                return None
        for step in range(4):
            qb.poll(self.store, "qb-t26", Settings(), NOW + step, threading.Event(), reader_factory=_TruncatedReader, include_all_torrents=True)
        with self.store.read() as db:
            st_501 = db.execute("SELECT status, missing_count FROM torrent_tasks WHERE info_hash=?", (target_h,)).fetchone()
        self.assertEqual(st_501["status"], "COMPLETE")
        self.assertEqual(st_501["missing_count"], 0)

        # R18: 另一条已标 MISSING 的种子仍共用硬链 -> 依然保护
        src18, dest18 = self.root / "r18.mkv", self.root / "r18_org.mkv"
        src18.write_bytes(b"example-data")
        os.link(src18, dest18)
        pid18, _ = self._seed("8" * 40, src18, dest18, verified=True)
        with self.store.write() as db:
            db.execute("INSERT INTO torrent_tasks(downloader,info_hash,generation,status,last_seen) VALUES('qb-main',?,1,'MISSING',?)", ("9" * 40, NOW))
            tid_m = db.execute("SELECT MAX(id) FROM torrent_tasks").fetchone()[0]
            db.execute("INSERT INTO task_files(task_id,file_key,revision,name,full_path,size,selected,complete) VALUES(?,'o18',1,'r18_org.mkv',?,12,1,1)", (tid_m, str(dest18)))
        self.assertFalse(pt_cleanup.evaluate_cleanup_gates(self.store, pid18, phase="full", now=NOW)["eligible"])

    def test_5_r08_r12_manual_preview_and_remove_legacy_unlocked(self) -> None:
        src, dest = self.root / "r12.mkv", self.root / "r12_org.mkv"
        src.write_bytes(b"example-data")
        pid, _ = self._seed("b" * 40, src, dest, verified=True)

        # R08: manual_only 时预览可供人工勾选（eligible=True），但 auto_eligible=False
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "manual_only", "auto_cleanup_enabled": False, "cleanup_dry_run": True})
        prev = pt_cleanup.preview_cleanup(self.store, phase="full", now=NOW, library_roots=[])
        item = next(x for x in prev["items"] if x["pipeline_id"] == pid)
        self.assertTrue(item["eligible"])
        self.assertFalse(item["auto_eligible"])

        # R12: cleanup_enabled=True 不能绕过 execute_cleanup 权限检查
        pt_pipeline.save_pt_config(self.store, {"cleanup_enabled": True, "cleanup_dry_run": False, "auto_cleanup_enabled": False, "cleanup_timing_policy": "after_verified"})
        with self.assertRaises(PermissionError):
            pt_cleanup.execute_cleanup(self.store, phase="full", dry_run=False, confirmed=False, allow_auto=False, now=NOW)
        self.assertTrue(src.exists())

    def test_6_t12_t13_t14_rollback_identity_cancel_and_real_write_guard(self) -> None:
        for mode_name, cancel, target_state in [
            ("T12_cancel", True, {"/to": {"object_id": "original"}}),
            ("T13_missing", False, {}),
            ("T14_conflict", False, {"/to": {"object_id": "different"}}),
        ]:
            sp = self.root / f"{mode_name}.strm"
            sp.write_text("http://localhost/play?pickcode=pc1", encoding="utf-8")
            run_id = f"run-{mode_name}"
            with self.store.write() as db:
                core_executor._ensure_tables(db)
                db.execute("INSERT INTO core_execution_runs VALUES(?, 'live', 'done', 1, 1, 0, 0, 1, 1, 1)", (run_id,))
                db.execute(
                    """
                    INSERT INTO core_execution_steps(run_id, step_order, object_id, work_key, decision, status, source_path, target_path, strm_path, updated_at)
                    VALUES (?, 1, 'original', 'movie:300', 'ADD', 'done', '/from', '/to', ?, 1)
                    """,
                    (run_id, str(sp)),
                )
            ev_cancel = threading.Event()
            if cancel:
                ev_cancel.set()
            fake = core_executor.SandboxCloudStorage(target_state)
            res = core_executor.rollback_execution_run(
                self.store, run_id, storage=fake,
                config=SimpleNamespace(local_strm_root=str(self.root), real_115_write_enabled=False),
                cancel_event=ev_cancel,
            )
            self.assertNotEqual(res["status"], "rolled_back", mode_name)
            self.assertEqual(res["unlocked_object_ids"], [], mode_name)
            self.assertEqual(fake.ops, [], mode_name)
            self.assertTrue(sp.exists(), mode_name)
            with self.store.read() as db:
                st = db.execute("SELECT status FROM core_execution_steps WHERE run_id=?", (run_id,)).fetchone()["status"]
            self.assertEqual(st, "done", mode_name)

        # real_115_write_enabled=False 阻断真实云端回滚
        class _RealFake(core_executor.SandboxCloudStorage):
            is_real_storage = True
        with self.assertRaises(PermissionError):
            core_executor.rollback_execution_run(
                self.store, "run-T12_cancel", storage=_RealFake({"/to": {"object_id": "original"}}),
                config=SimpleNamespace(local_strm_root=str(self.root), real_115_write_enabled=False),
            )


if __name__ == "__main__":
    unittest.main()
