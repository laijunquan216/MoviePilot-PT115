import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from support import load_plugin


plugin, _ = load_plugin()
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
qb = plugin.qb
moviepilot = plugin.moviepilot


class PhaseP3CleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def _seed_verified_task(
        self,
        info_hash: str,
        src_path: Path,
        dest_path: Path,
        *,
        seeding_time_sec: int = 720000,
        ratio: float = 1.5,
        meta_ok: int = 1,
        updated_at: int = 1796860000000,
    ) -> str:
        pid = f"qb-main:{info_hash}"
        payload = src_path.read_bytes()
        sha1 = hashlib.sha1(payload).hexdigest().lower()
        size = len(payload)
        with self.store.write() as db:
            qb.observe(db, "qb-main", info_hash, {
                "name": src_path.name, "state": "uploading",
                "total_size": size, "size": size, "completed": size, "amount_left": 0,
                "downloaded": size, "uploaded": int(size * ratio),
                "ratio": ratio, "seeding_time": seeding_time_sec,
            }, (
                qb.TorrentFile("id:0", src_path.name, str(src_path), size, True, True),
            ), updated_at)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (info_hash,)).fetchone()[0]
            moviepilot.record(db, f"tr:{info_hash}", {
                "kind": "transfer", "history_id": int(info_hash[:4], 16),
                "observed_at": updated_at, "occurred_at": updated_at,
                "downloader": "qb-main", "info_hash": info_hash,
                "src": str(src_path), "dest": str(dest_path),
                "success": True, "transfer_mode": "link",
            }, "event")
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, site_name, state,
                    total_bytes, downloaded_bytes, uploaded_bytes, ratio, seeding_time_sec,
                    verified_at, created_at, updated_at
                ) VALUES (?, 'movie:1', 'movie', '1', '门禁测试片', '2025',
                          'qb-main', ?, ?, 'M-Team', 'VERIFIED', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (pid, info_hash, tid, size, size, int(size * ratio), ratio, seeding_time_sec,
                 updated_at - 3_600_000, updated_at, updated_at),
            )
            detail = {
                "evidence_version": 2,
                "cloud_exists": True, "size_ok": True, "sha1_ok": True, "evidence_ok": True,
                "strm": {"exists": True, "readable": True, "matches_cloud": True},
                "ffprobe": {"checked": True, "ok": True},
                "metadata": {"nfo": bool(meta_ok), "poster": bool(meta_ok), "ok": bool(meta_ok)},
            }
            strm_file = self.root / f"{info_hash[:8]}.strm"
            strm_file.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc100", encoding="utf-8")
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, cloud_pickcode, strm_path, size, local_sha1, cloud_sha1, cloud_size,
                    upload_status, verify_status, verify_detail_json,
                    strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, ?, '/影视资源/电影/test.mkv', 'pc100', ?,
                          ?, ?, ?, ?, 'SUCCESS', 'VERIFIED', ?, 1, 1, ?, 'VERIFIED', ?)
                """,
                (pid, tid, str(src_path), str(dest_path), str(strm_file), size, sha1, sha1, size,
                 json.dumps(detail), meta_ok, updated_at),
            )
        return pid

    def test_13_gates_block_and_fail_closed_live_guard(self):
        src = self.root / "seed.mkv"
        dest = self.root / "temp.mkv"
        src.write_bytes(b"A" * 4096)
        dest.write_bytes(b"A" * 4096)
        t0 = 1796860000000
        pid = self._seed_verified_task("1111" + "a" * 36, src, dest, meta_ok=0, updated_at=t0)
        with self.store.write() as db:
            db.execute("UPDATE pt_pipeline_files SET upload_status='PENDING' WHERE pipeline_id=?", (pid,))

        # STRM 已提供完整云端证据时，upload_attempts 缺失或 PENDING 不应单独阻断。
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="local_temp", now=t0 + 60_000)
        self.assertTrue(ev["eligible"], ev["blocked_reasons"])
        self.assertEqual(ev["total_gates"], 11)
        blocked_keys = {g["key"] for g in ev["gates"] if not g["passed"]}
        self.assertNotIn("all_media_uploaded", blocked_keys)
        self.assertNotIn("delay_cleanup_elapsed", blocked_keys)

        # 默认安全模式下强行 live=True 必须拒绝
        with self.assertRaises(PermissionError):
            pt_cleanup.execute_cleanup(self.store, phase="local_temp", dry_run=False, now=t0 + 7_200_000)

    def test_stage_a_hardlink_vs_copy_logical_and_freed_bytes(self):
        t0 = 1796860000000
        t_later = t0 + 4_000_000  # > 60 min

        # 硬链场景：删除 dest 后 logical=4096, freed=0，且做种源文件 src 完好无损
        src_hl = self.root / "seed_hl.mkv"
        dest_hl = self.root / "temp_hl.mkv"
        src_hl.write_bytes(b"H" * 4096)
        os.link(src_hl, dest_hl)
        pid_hl = self._seed_verified_task("2222" + "b" * 36, src_hl, dest_hl, updated_at=t0)

        # 独立副本场景：删除 dest 后 logical=8192, freed=8192
        src_cp = self.root / "seed_cp.mkv"
        dest_cp = self.root / "temp_cp.mkv"
        src_cp.write_bytes(b"C" * 8192)
        dest_cp.write_bytes(b"C" * 8192)
        pid_cp = self._seed_verified_task("3333" + "c" * 36, src_cp, dest_cp, updated_at=t0)

        # Dry-Run 不删任何文件
        dr = pt_cleanup.execute_cleanup(self.store, phase="local_temp", dry_run=True, now=t_later)
        self.assertEqual(dr["mode"], "dry_run")
        self.assertEqual(dr["eligible_count"], 2)
        self.assertEqual(dr["logical_bytes"], 4096 + 8192)
        self.assertEqual(dr["freed_bytes"], 8192)
        self.assertTrue(dest_hl.exists() and dest_cp.exists())

        # 开启真删开关后执行 Stage A
        pt_pipeline.save_pt_config(self.store, {"auto_cleanup_enabled": True, "cleanup_enabled": True, "cleanup_dry_run": False})
        live = pt_cleanup.execute_cleanup(self.store, phase="local_temp", dry_run=False, allow_auto=True, now=t_later)
        self.assertEqual(live["mode"], "live")
        self.assertEqual(live["cleaned_count"], 2)
        self.assertEqual(live["logical_bytes"], 4096 + 8192)
        self.assertEqual(live["freed_bytes"], 8192)
        self.assertFalse(dest_hl.exists())
        self.assertFalse(dest_cp.exists())
        self.assertTrue(src_hl.exists())
        self.assertTrue(src_cp.exists())

        # Stage B 保种达标后受控删种（168h + 2h 缓冲 = 170h = 612000s，当前 720000s 达标）
        deleted_torrents = []
        def fake_qb_delete(dl, ih, del_files):
            deleted_torrents.append((dl, ih, del_files))
            return True

        stage_b = pt_cleanup.execute_cleanup(
            self.store, phase="seeding_torrent", dry_run=False, confirmed=True,
            pipeline_ids=[pid_hl], qb_deleter=fake_qb_delete, now=t_later + 4_000_000,
        )
        self.assertEqual(stage_b["cleaned_count"], 1)
        self.assertEqual(len(deleted_torrents), 1)
        self.assertEqual(deleted_torrents[0][1], "2222" + "b" * 36)

        runs = pt_cleanup.list_cleanup_runs(self.store)
        self.assertEqual(runs["total"], 3)

    def test_verified_cleanup_skips_seed_and_has_no_cooldown_gate(self):
        src = self.root / "fast_seed.mkv"
        dest = self.root / "fast_dest.mkv"
        src.write_bytes(b"F" * 1024)
        dest.write_bytes(b"F" * 1024)
        t0 = 1796860000000
        pid = self._seed_verified_task("4444" + "d" * 36, src, dest, seeding_time_sec=0, ratio=0.0, updated_at=t0)
        pt_pipeline.save_pt_config(self.store, {
            "cleanup_timing_policy": "after_verified",
            "auto_cleanup_enabled": True,
            "cleanup_dry_run": False,
        })
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=t0 + 60_000)
        self.assertTrue(ev["eligible"], ev["blocked_reasons"])
        self.assertIn("核验完成即删", next(g["detail"] for g in ev["gates"] if g["key"] == "pt_seeding_rule_met"))
        self.assertNotIn("delay_cleanup_elapsed", {g["key"] for g in ev["gates"]})

        deleted = []
        def _fake_del(*args):
            deleted.append(args)
            if src.exists():
                src.unlink()
            return True

        result = pt_cleanup.execute_cleanup(
            self.store, phase="full", dry_run=False, allow_auto=True,
            qb_deleter=_fake_del, now=t0 + 60_000,
        )
        self.assertEqual(result["cleaned_count"], 1)
        self.assertEqual(len(deleted), 1)

    def test_local_fast_without_cloud_evidence_blocks_full_cleanup(self):
        src = self.root / "local_fast_seed.mkv"
        dest = self.root / "local_fast_dest.mkv"
        src.write_bytes(b"L" * 1024)
        dest.write_bytes(b"L" * 1024)
        t0 = 1796860000000
        pid = self._seed_verified_task("7777" + "a" * 36, src, dest, updated_at=t0)
        with self.store.write() as db:
            db.execute(
                """
                UPDATE pt_pipeline_files
                SET cloud_path='', cloud_size=0, cloud_sha1='',
                    verify_detail_json=?, upload_status='SUCCESS', verify_status='VERIFIED'
                WHERE pipeline_id=?
                """,
                (json.dumps({
                    "mode": "local_fast",
                    "upload_ok": True,
                    "cloud_exists": False,
                    "size_ok": False,
                    "sha1_ok": False,
                    "strm": {"exists": True, "readable": True, "matches_cloud": False},
                }), pid),
            )
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_verified"})
        result = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=t0 + 60_000)
        self.assertFalse(result["eligible"])
        blocked = {gate["key"] for gate in result["gates"] if not gate["passed"]}
        self.assertIn("cloud_exists_and_size_match", blocked)

    def test_mp_transfer_path_mapping_uses_hash_and_allows_expected_hardlink(self):
        src = self.root / "mapped_seed.mkv"
        dest = self.root / "mapped_library.mkv"
        src.write_bytes(b"M" * 2048)
        os.link(src, dest)
        t0 = 1796860000000
        info_hash = "5555" + "e" * 36
        pid = self._seed_verified_task(info_hash, src, dest, updated_at=t0)
        with self.store.write() as db:
            # 模拟 qB 与 MP 位于不同容器，事件源路径无法与本地索引直接相等。
            db.execute(
                "UPDATE mp_observations SET src=?, info_hash=? WHERE kind='transfer' AND info_hash=?",
                ("/mp-container/renamed/mapped_seed.mkv", info_hash, info_hash),
            )
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_verified"})
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=t0 + 60_000)
        self.assertTrue(ev["eligible"], ev["blocked_reasons"])
        self.assertNotIn("mp_transfer_success", {g["key"] for g in ev["gates"]})
        self.assertTrue(ev["eligible"])

    def test_full_cleanup_discovers_hardlink_when_transfer_destination_missing(self):
        src = self.root / "missing_dest_seed.mkv"
        library = self.root / "library"
        library.mkdir()
        dest = library / "missing_dest_library.mkv"
        src.write_bytes(b"L" * 4096)
        os.link(src, dest)
        info_hash = "6666" + "f" * 36
        pid = self._seed_verified_task(info_hash, src, dest, updated_at=1796860000000)
        with self.store.write() as db:
            db.execute("UPDATE pt_pipeline_files SET transfer_dest_path='' WHERE pipeline_id=?", (pid,))
        pt_pipeline.save_pt_config(self.store, {"auto_cleanup_enabled": True, "cleanup_enabled": True, "cleanup_dry_run": False, "cleanup_timing_policy": "after_verified"})
        with mock.patch.object(plugin.core_mp_adapter, "_detect_mp_library_dirs", return_value=[{"library_path": str(library)}]):
            def fake_delete(*_args):
                src.unlink(missing_ok=True)
                return True
            result = pt_cleanup.execute_cleanup(
                self.store, phase="full", dry_run=False, allow_auto=True,
                qb_deleter=fake_delete, now=1796864000000,
            )
        self.assertEqual(result["cleaned_count"], 1)
        self.assertFalse(src.exists())
        self.assertFalse(dest.exists())

    def test_full_cleanup_removes_scraped_folder_after_hardlink(self):
        src = self.root / "harry_seed.mkv"
        library = self.root / "library" / "哈利·波特与死亡圣器（上） (2010)"
        library.mkdir(parents=True)
        dest = library / "哈利·波特与死亡圣器（上） - 1080p.mkv"
        src.write_bytes(b"H" * 4096)
        os.link(src, dest)
        for name in ("movie.nfo", "poster.jpg", "fanart.jpg", "backdrop.png", "movie.strm"):
            (library / name).write_bytes(b"metadata")
        pid = self._seed_verified_task("7777" + "a" * 36, src, dest, updated_at=1796860000000)
        pt_pipeline.save_pt_config(self.store, {
            "cleanup_enabled": True, "cleanup_dry_run": False,
            "cleanup_timing_policy": "after_verified",
        })

        def fake_delete(*_args):
            src.unlink(missing_ok=True)
            return True

        result = pt_cleanup.execute_cleanup(
            self.store, phase="full", dry_run=False, confirmed=True,
            pipeline_ids=[pid], qb_deleter=fake_delete, now=1796864000000,
        )
        self.assertEqual(result["cleaned_count"], 1)
        self.assertFalse(src.exists())
        self.assertFalse(library.exists())
        detail = result["items"][0]
        self.assertIn(str(library / "poster.jpg"), detail["paths"])
        self.assertIn(str(library), detail["paths"])

if __name__ == "__main__":
    unittest.main()
