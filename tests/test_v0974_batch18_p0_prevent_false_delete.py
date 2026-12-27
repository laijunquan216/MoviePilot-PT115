"""v0.9.74 第十八批（P0 阻止误删）全量回归测试：
- T02/T03/T09/T10/T25：核验证据链隔离（local_fast 不写账本不刷 verified_at、strict 不信旧账本、无 SHA1 单列 size_only_unconfirmed 待确认不放行删除、远端否定不被旧账本覆盖、抽检跳过不放行、pickcode 精确匹配、删 STRM 后重验不复用旧结果）
- T04/T07/T08/T18/T27：删除清单完整性（空 STRM 不放行洗版与孤立残留、qB 未知/路径复用不同大小文件保护、task_files 与流水线缺行阻断、跨种子共享 inode 硬链保护）
- T05/T06：调用意图显式区分 preview/manual/auto（未显式开启 auto_cleanup_enabled 或旧 cleanup_dry_run=True 不触发自动删；manual_only 阻断自动但放行明确确认的手动清理）
- T17：MediaSource.TMDB 电影/剧集订阅枚举修复 + 失败队列重试前先与 MP 订阅和 115 账本去重
- 正例：云端 SHA1 一致 + 抽检通过 + 有效 STRM + 无共享硬链 + 显式开启自动清理时，自动清理正常执行（防止全拦死）
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import types
import unittest
from unittest.mock import patch

from support import load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
Collector = _PLUGIN.Collector
Settings = _PLUGIN.Settings
core_config = _PLUGIN.core_config
core_ledger = _PLUGIN.core_ledger
pt_cleanup = _PLUGIN.pt_cleanup
pt_pipeline = _PLUGIN.pt_pipeline
pt_scheduler = _PLUGIN.pt_scheduler
pt_verifier = _PLUGIN.pt_verifier
qb = _PLUGIN.qb

NOW = 1_800_000_000_000


class V0974Batch18PreventFalseDeleteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        pt_pipeline.save_pt_config(self.store, {
            "cleanup_enabled": True,
            "cleanup_dry_run": False,
            "auto_cleanup_enabled": True,
            "cleanup_timing_policy": "after_verified",
            "min_seed_hours": 0,
            "min_ratio": 0.0,
            "delay_cleanup_minutes": 0,
        })

    def _seed_task(
        self,
        ih: str,
        src: Path,
        dest: Path,
        *,
        pickcode: str = "pc888",
        verified: bool = True,
        ffprobe_checked: bool = True,
        ffprobe_ok: bool = True,
    ) -> tuple[str, Path]:
        pid = f"qb-main:{ih}"
        payload = src.read_bytes()
        sha1 = hashlib.sha1(payload).hexdigest()
        strm = self.root / f"{ih[:8]}.strm"
        strm.write_text(
            f"http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode={pickcode}",
            encoding="utf-8",
        )
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": src.name,
                "state": "stalledUP",
                "size": len(payload),
                "completed": len(payload),
                "ratio": 2.0,
                "seeding_time": 800_000,
                "tracker": "https://demo.pt/announce",
                "content_path": str(src),
            }, [], NOW)
            tid = int(db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()["id"])
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, tmdb_id, torrent_task_id, downloader, info_hash, title, media_type, site_name,
                    state, total_bytes, verified_at, created_at, updated_at
                ) VALUES (?, 'movie:300', '300', ?, 'qb-main', ?, 'Test Movie', 'movie', 'DemoPT', ?, ?, ?, ?, ?)
                """,
                (pid, tid, ih, "VERIFIED" if verified else "UPLOADED", len(payload), NOW - 600_000 if verified else 0, NOW, NOW),
            )
            detail = {
                "cloud_exists": verified,
                "size_ok": verified,
                "sha1_ok": verified,
                "sha1_mode": "strict_sha1" if verified else "unavailable",
                "strm": {"exists": True, "readable": True, "matches_cloud": verified},
                "ffprobe": {"checked": ffprobe_checked, "ok": ffprobe_ok},
                "metadata": {"nfo": True, "poster": True, "ok": True},
            }
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, cloud_pickcode, strm_path, size, local_sha1, cloud_sha1, cloud_size,
                    upload_status, verify_status, verify_detail_json,
                    strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'f1', ?, ?, '/115/Movies/Test.mkv', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    pid, tid, str(src), str(dest), pickcode, str(strm), len(payload),
                    sha1 if verified else "", sha1 if verified else "", len(payload) if verified else 0,
                    "SUCCESS" if verified else "WAITING",
                    "VERIFIED" if verified else "PENDING",
                    json.dumps(detail),
                    1 if verified else 0,
                    1 if (ffprobe_checked and ffprobe_ok) else 0,
                    "VERIFIED" if verified else "TRANSFERRED",
                    NOW,
                ),
            )
        return pid, strm

    def test_t02_t25_local_fast_no_ledger_and_size_only_blocks_auto_delete(self) -> None:
        src, dest = self.root / "src.mkv", self.root / "org.mkv"
        src.write_bytes(b"example-data")
        pid, _strm = self._seed_task("1" * 40, src, dest, verified=False, ffprobe_checked=False, ffprobe_ok=False)
        pt_pipeline.save_pt_config(self.store, {"require_ffprobe_for_cleanup": True})

        # local_fast 不回写账本，不放行清理
        fast = pt_verifier.verify_pipeline_task(self.store, pid, local_fast=True, now=NOW - 10)
        self.assertEqual(fast["ledger_synced"], 0)
        self.assertFalse(pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=NOW)["eligible"])

        # strict 无云端 SHA1 但有匹配 pickcode+大小 时走 pickcode_size（适配 MP FileItem）；
        # 但开启 require_ffprobe_for_cleanup=True 且抽检跳过（checked=False）时仍必须阻断清理
        strict = pt_verifier.verify_pipeline_task(
            self.store, pid, local_fast=False, enable_ffprobe=False,
            cloud_lookup=lambda _p: {"exists": True, "size": 12, "sha1": "", "pickcode": "pc888"},
            now=NOW,
        )
        self.assertEqual(strict["state"], "VERIFIED")
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=NOW)
        self.assertFalse(ev["eligible"])
        ffprobe_gate = next(g for g in ev["gates"] if g["key"] == "ffprobe_passed")
        self.assertFalse(ffprobe_gate["passed"])

    def test_t03_remote_not_found_never_overridden_by_stale_ledger(self) -> None:
        src, dest = self.root / "src3.mkv", self.root / "org3.mkv"
        src.write_bytes(b"example-data")
        pid, strm = self._seed_task("3" * 40, src, dest, verified=False)
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, object_id, provider_id, pickcode, size,
                    cloud_path, strm_path, strm_status, updated_at
                ) VALUES ('movie:300', 'movie', '300', 'Demo', 'id', 'id', 'pc888', 12, '/115/Movies/Test.mkv', ?, 'present', ?)
                """,
                (str(strm), NOW - 90 * 86400_000),
            )
        r = pt_verifier.verify_pipeline_task(
            self.store, pid, local_fast=False,
            cloud_lookup=lambda _p: {"exists": False},
            force_reverify=True, now=NOW,
        )
        self.assertEqual(r["state"], "FAILED")
        self.assertFalse(pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=NOW)["eligible"])

    def test_t04_t18_empty_strm_cannot_pass_replacement_or_orphan_cleanup(self) -> None:
        src, dest = self.root / "src4.mkv", self.root / "org4.mkv"
        src.write_bytes(b"example-data")
        pid, strm = self._seed_task("4" * 40, src, dest, verified=False)
        strm.write_bytes(b"")
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, object_id, provider_id, pickcode, size,
                    cloud_path, strm_path, strm_status, updated_at
                ) VALUES ('movie:300', 'movie', '300', 'Demo', 'id2', 'id2', 'pc888', 12, '/115/Movies/other.mkv', ?, 'present', ?)
                """,
                (str(strm), NOW),
            )
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=NOW)
        self.assertFalse(ev["replacement_evidence"]["matched"])
        self.assertFalse(ev["eligible"])

        # T18: 无账本或空 STRM 的孤立视频不得标安全，也不得删除
        lib, strms = self.root / "lib18", self.root / "strm18"
        lib.mkdir()
        strms.mkdir()
        movie = lib / "only_copy.mkv"
        movie.write_bytes(b"my only copy")
        (strms / "only_copy.strm").write_bytes(b"")
        fakecfg = core_config.CoreLoopConfig(local_strm_root=str(strms), u115_library_roots=("/films",))
        with patch.object(pt_cleanup.core_config, "load_core_config", return_value=fakecfg):
            scan = pt_cleanup.scan_orphan_library_residuals(self.store, library_roots=[str(lib)])
            self.assertEqual(scan["safe_video_count"], 0)
            pt_cleanup.clean_orphan_library_residuals(
                self.store, library_roots=[str(lib)], video_paths=[str(movie)], confirmed=True, dry_run=False,
            )
        self.assertTrue(movie.exists())

    def test_t05_t06_explicit_intent_auto_guard_and_manual_only(self) -> None:
        src, dest = self.root / "src5.mkv", self.root / "org5.mkv"
        src.write_bytes(b"example-data")
        pid, _strm = self._seed_task("5" * 40, src, dest, verified=True)

        # T05: auto_cleanup_enabled=False / cleanup_dry_run=True 时 after_verified 不得自动删除
        pt_pipeline.save_pt_config(self.store, {
            "auto_cleanup_enabled": False,
            "cleanup_enabled": False,
            "cleanup_dry_run": True,
            "cleanup_timing_policy": "after_verified",
        })
        calls: list[bool] = []
        with patch.object(pt_cleanup, "_default_qb_deleter", lambda *a: calls.append(a[-1]) or True):
            r = Collector(self.store, Settings())._maybe_run_auto_cleanup(NOW)
        self.assertEqual(r["status"], "skipped")
        self.assertEqual(calls, [])
        self.assertTrue(src.exists())

        # T06: manual_only 阻断自动清理（auto），但放行明确确认的手动清理（manual）
        pt_pipeline.save_pt_config(self.store, {
            "cleanup_timing_policy": "manual_only",
            "auto_cleanup_enabled": True,
            "cleanup_dry_run": False,
        })
        self.assertFalse(pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=NOW)["eligible"])
        self.assertTrue(pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="manual", now=NOW)["eligible"])
        res_manual = pt_cleanup.execute_cleanup(
            self.store, phase="full", confirmed=True, intent="manual",
            pipeline_ids=[pid], dry_run=False, now=NOW,
            qb_deleter=lambda *_: src.unlink() or True,
            qb_checker=lambda *_: False,
        )
        self.assertEqual(res_manual["cleaned_count"], 1)
        self.assertFalse(src.exists())

    def test_t07_t08_t09_t10_t27_cleanup_integrity_and_hardlink_protection(self) -> None:
        # T07: 源文件丢失 + 整理路径被不同大小新文件替换 + qB 复查未知 -> 保留新文件且不标 TORRENT_CLEANED
        src7, dest7 = self.root / "src7.mkv", self.root / "org7.mkv"
        src7.write_bytes(b"example-data")
        pid7, _ = self._seed_task("7" * 40, src7, dest7, verified=True)
        src7.unlink()
        dest7.write_bytes(b"unrelated brand new movie with different length")
        pt_cleanup.execute_cleanup(
            self.store, phase="full", confirmed=True, pipeline_ids=[pid7], dry_run=False, now=NOW,
            qb_deleter=lambda *_: False, qb_checker=lambda *_: None,
        )
        self.assertTrue(dest7.exists())
        with self.store.read() as db:
            st7 = db.execute("SELECT state FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid7,)).fetchone()["state"]
        self.assertNotEqual(st7, "TORRENT_CLEANED")

        # T08: task_files 选中 2 个视频但流水线只有 1 行 -> 阻断整种清理
        src8, dest8 = self.root / "src8.mkv", self.root / "org8.mkv"
        src8.write_bytes(b"example-data")
        pid8, _ = self._seed_task("8" * 40, src8, dest8, verified=True)
        with self.store.write() as db:
            tid8 = db.execute("SELECT torrent_task_id FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid8,)).fetchone()[0]
            for k in ("f1", "f2"):
                db.execute(
                    "INSERT INTO task_files(task_id,file_key,revision,name,full_path,size,selected,complete) VALUES(?,?,1,?,?,12,1,1)",
                    (tid8, k, f"{k}.mkv", str(src8 if k == "f1" else dest8)),
                )
        self.assertFalse(pt_cleanup.evaluate_cleanup_gates(self.store, pid8, phase="full", now=NOW)["eligible"])

        # T09 & T10: pickcode 精确匹配 + 删除 STRM 后重验不复用旧结果
        src9, dest9 = self.root / "src9.mkv", self.root / "org9.mkv"
        src9.write_bytes(b"example-data")
        pid9, strm9 = self._seed_task("9" * 40, src9, dest9, verified=True)
        self.assertFalse(pt_verifier.verify_strm_file(strm9, expected_pickcode="pc88")["matches_cloud"])
        self.assertFalse(pt_verifier.verify_strm_file(strm9, expected_cloud_path="/other/zz.mkv")["matches_cloud"])
        self.assertTrue(pt_verifier.verify_strm_file(strm9, expected_pickcode="pc888")["matches_cloud"])
        strm9.unlink()
        r10 = pt_verifier.verify_pipeline_task(
            self.store, pid9, local_fast=False, enable_ffprobe=True, now=NOW,
            cloud_lookup=lambda _: {"exists": False},
        )
        self.assertEqual(r10["skipped_files"], 0)
        self.assertEqual(r10["state"], "FAILED")
        self.assertFalse(pt_cleanup.evaluate_cleanup_gates(self.store, pid9, phase="full", now=NOW)["eligible"])

        # T27: 其他活动种子共享同一 inode 的不同路径硬链 -> 门禁阻断且不删除对方文件
        src27, dest27 = self.root / "src27.mkv", self.root / "org27.mkv"
        src27.write_bytes(b"example-data")
        os.link(src27, dest27)
        pid27, _ = self._seed_task("a" * 40, src27, dest27, verified=True)
        with self.store.write() as db:
            db.execute("INSERT INTO torrent_tasks(downloader,info_hash,generation,status,last_seen) VALUES('qb-main',?,1,'COMPLETE',1)", ("b" * 40,))
            tid_other = db.execute("SELECT MAX(id) FROM torrent_tasks").fetchone()[0]
            db.execute(
                "INSERT INTO task_files(task_id,file_key,revision,name,full_path,size,selected,complete) VALUES(?,'other',1,'org27.mkv',?,12,1,1)",
                (tid_other, str(dest27)),
            )
        with patch.object(pt_cleanup.os, "walk", return_value=[]):
            ev27 = pt_cleanup.evaluate_cleanup_gates(self.store, pid27, phase="full", now=NOW)
            self.assertFalse(ev27["eligible"])
            pt_cleanup.execute_cleanup(
                self.store, phase="full", confirmed=True, pipeline_ids=[pid27], dry_run=False, now=NOW,
                qb_deleter=lambda *_: src27.unlink() or True, qb_checker=lambda *_: False,
            )
        self.assertTrue(dest27.exists())

    def test_positive_full_evidence_auto_cleanup_succeeds(self) -> None:
        """正例：云端 SHA1 一致 + 抽检通过 + 有效 STRM + 无共享硬链 + 显式开启自动清理 -> 自动清理正常执行。"""
        src, dest = self.root / "pos_src.mkv", self.root / "pos_org.mkv"
        payload = b"valid-movie-payload-bytes"
        src.write_bytes(payload)
        sha1 = hashlib.sha1(payload).hexdigest()
        pid, _strm = self._seed_task("c" * 40, src, dest, verified=True, ffprobe_checked=True, ffprobe_ok=True)
        with self.store.write() as db:
            row = db.execute("SELECT verify_detail_json FROM pt_pipeline_files WHERE pipeline_id=?", (pid,)).fetchone()
            det = json.loads(row[0])
            det["evidence_version"] = 2
            db.execute("UPDATE pt_pipeline_files SET verify_detail_json=? WHERE pipeline_id=?", (json.dumps(det), pid))
        pt_pipeline.save_pt_config(self.store, {
            "auto_cleanup_enabled": True,
            "cleanup_dry_run": False,
            "cleanup_timing_policy": "after_verified",
            "require_ffprobe_for_cleanup": True,
        })
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", intent="auto", now=NOW)
        self.assertTrue(ev["eligible"], ev["blocked_reasons"])

        deleted_calls: list[bool] = []
        def _fake_del(_dl, _ih, del_files):
            deleted_calls.append(del_files)
            if src.exists():
                src.unlink()
            return True

        with patch.object(pt_verifier, "_default_cloud_lookup", return_value={
            "exists": True, "size": len(payload), "sha1": sha1, "pickcode": "pc888",
        }), patch.object(pt_cleanup, "_default_qb_deleter", _fake_del), patch.object(
            pt_cleanup, "_default_qb_torrent_exists", return_value=False,
        ):
            r = Collector(self.store, Settings())._maybe_run_auto_cleanup(NOW)
        self.assertEqual(r["status"], "executed")
        self.assertEqual(r["cleanup"]["cleaned_count"], 1)
        self.assertEqual(deleted_calls, [True])
        self.assertFalse(src.exists())

    def test_t17_tmdb_media_source_enum_and_failed_queue_retry_dedup(self) -> None:
        recorded: list[tuple[object, object, str]] = []

        class _FakeMediaSource:
            TMDB = "themoviedb"
            Douban = "douban"

        class _FakeMediaType:
            MOVIE = "电影"
            TV = "电视剧"

        class _FakeSubscribeChain:
            def add(self, **kw):
                recorded.append((kw["mtype"], kw["media_source"], kw["media_id"]))
                return 701, "ok"

        fake_types = types.ModuleType("app.schemas.types")
        fake_types.MediaSource = _FakeMediaSource
        fake_types.MediaType = _FakeMediaType
        fake_sub = types.ModuleType("app.chain.subscribe")
        fake_sub.SubscribeChain = _FakeSubscribeChain

        with patch.dict(sys.modules, {
            "app": types.ModuleType("app"),
            "app.schemas": types.ModuleType("app.schemas"),
            "app.schemas.types": fake_types,
            "app.chain": types.ModuleType("app.chain"),
            "app.chain.subscribe": fake_sub,
        }):
            sid_m, _ = pt_scheduler._default_subscribe_adder({"media_type": "movie", "tmdb_id": "278", "title": "肖申克的救赎", "year": 1994})
            sid_t, _ = pt_scheduler._default_subscribe_adder({"media_type": "tv", "tmdb_id": "1396", "title": "绝命毒师", "year": 2008})

        self.assertEqual(sid_m, 701)
        self.assertEqual(sid_t, 701)
        self.assertEqual(recorded, [("电影", "themoviedb", "278"), ("电视剧", "themoviedb", "1396")])

        # 失败队列重试前先与 MP 当前订阅和 115 账本去重
        with self.store.write() as db:
            db.execute(
                "INSERT INTO pt_batch_queue(source,media_type,tmdb_id,title,status,created_at,updated_at) VALUES('manual','movie','101','已订阅片','FAILED',?,?)",
                (NOW, NOW),
            )
            db.execute(
                "INSERT INTO pt_batch_queue(source,media_type,tmdb_id,title,status,created_at,updated_at) VALUES('manual','tv','202','未订阅剧','FAILED',?,?)",
                (NOW, NOW),
            )
        ret = pt_scheduler.retry_failed_queue_items(
            self.store,
            subscribe_checker=lambda _m, tid: tid == "101",
            now=NOW,
        )
        self.assertEqual(ret["total_failed"], 2)
        self.assertEqual(ret["skipped_subscribed"], 1)
        self.assertEqual(ret["requeued"], 1)


if __name__ == "__main__":
    unittest.main()
