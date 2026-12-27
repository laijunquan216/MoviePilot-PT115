"""v0.9.50 回归测试：
1. 问题 2：已下载完成但未整理文件（如西部世界 S03E04 nlink=1）检测、告警、手动补整理与后台限频自动补整理；
2. 问题 3：upload_status='SUCCESS' 但 strm_path=''（如 S03E02）的三级自愈与自动补生兼容 P115StrmHelper .strm；
3. 问题 4：SQLite 进程内写互斥锁、30s busy_timeout 及 execute_core_tasks 遇瞬时 database is locked 自动重试不误回滚。
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from support import load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
cfg_mod = _PLUGIN.config
core_config = _PLUGIN.core_config
core_mp_adapter = _PLUGIN.core_mp_adapter
core_executor = _PLUGIN.core_executor
pt_pipeline = _PLUGIN.pt_pipeline
pt_verifier = _PLUGIN.pt_verifier
collector_mod = _PLUGIN.collector


class _FakeAdapter(core_mp_adapter.MPNativeAdapter):
    def scrape_strm(self, strm_path: str, media_info: dict) -> dict:
        return {"scraped": True}


class V0950RegressionTests(unittest.TestCase):
    def _new_store(self, root: Path) -> Store:
        store = Store(root / "pt115.sqlite3")
        store.start()
        self.addCleanup(store.stop)
        return store

    def test_problem2_untransferred_detection_manual_and_auto_retransfer(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self._new_store(root)
            dl_dir = root / "media" / "tv" / "Westworld.S03"
            link_dir = root / "media" / "link" / "tv" / "Season 3"
            dl_dir.mkdir(parents=True)
            link_dir.mkdir(parents=True)

            e01_src = dl_dir / "Westworld.S03E01.mkv"
            e01_src.write_bytes(b"e01-data")
            e01_link = link_dir / "Westworld - S03E01.mkv"
            e01_link.hardlink_to(e01_src)  # nlink == 2

            e04_src = dl_dir / "Westworld.S03E04.mkv"
            e04_src.write_bytes(b"e04-data")  # nlink == 1，未被硬链整理

            now = 1_760_000_000_000
            with store.write() as db:
                db.execute(
                    """
                    INSERT INTO torrent_tasks(
                        id, downloader, info_hash, generation, title, status,
                        last_seen, missing_count, added_at, completed_at
                    ) VALUES (1, 'qb', 'hash_ww_s03', 1, 'Westworld S03', 'COMPLETE', ?, 0, ?, ?)
                    """,
                    (now, now - 3_600_000, now - 1_800_000),
                )
                db.execute(
                    """
                    INSERT INTO task_files(task_id, file_key, revision, name, full_path, size, selected, complete)
                    VALUES
                        (1, 'e01', 1, 'Westworld.S03E01.mkv', ?, 8, 1, 1),
                        (1, 'e04', 1, 'Westworld.S03E04.mkv', ?, 8, 1, 1)
                    """,
                    (str(e01_src), str(e04_src)),
                )
                # 仅 E01 有整理记录，E04 无整理记录
                db.execute(
                    """
                    INSERT INTO mp_observations(
                        kind, record_key, first_observed, downloader, info_hash,
                        media_type, media_id, title, year, src, dest, success
                    ) VALUES ('transfer', 'tr_e01', ?, 'qb', 'hash_ww_s03', 'tv', '63247', '西部世界', '2016', ?, ?, 1)
                    """,
                    (now - 1_500_000, str(e01_src), str(e01_link)),
                )

            pt_pipeline.sync_pipeline_state(store, now=now)

            # 1. 不再被单集 tr_obs 掩盖为静默 TRANSFERRED，应保持 DOWNLOADED 且 list_pipeline_tasks 精确告警 E04
            listed = pt_pipeline.list_pipeline_tasks(store, page=1, page_size=20)
            self.assertEqual(listed["total"], 1)
            item = listed["items"][0]
            self.assertEqual(item["state"], "DOWNLOADED")
            self.assertEqual(item["untransferred_count"], 1)
            self.assertIn("Westworld.S03E04.mkv", item["untransferred_warning"])
            untr_keys = [u["file_key"] for u in item["untransferred_files"]]
            self.assertEqual(untr_keys, ["e04"])
            self.assertEqual(item["untransferred_files"][0]["nlink"], 1)

            # 2. 手动触发补整理接口只处理 E04，不碰已整理的 E01
            called: list[str] = []

            def fake_runner(task: dict, finfo: dict) -> tuple[bool, str]:
                called.append(finfo["file_key"])
                return True, "ok"

            res = pt_pipeline.retransfer_untransferred_files(
                store, item["pipeline_id"], transfer_runner=fake_runner, now=now + 1000,
            )
            self.assertEqual(res["detected"], 1)
            self.assertEqual(res["succeeded"], 1)
            self.assertEqual(called, ["e04"])

            # 3. 后台 Collector 自动补整理带冷却与上限保护
            col = collector_mod.Collector(store, cfg_mod.Settings())
            auto_called: list[str] = []

            def auto_runner(task: dict, finfo: dict) -> tuple[bool, str]:
                auto_called.append(finfo["file_key"])
                return True, "auto-ok"

            r1 = col._maybe_auto_retransfer_untransferred(now + 2000, cooldown_seconds=1800.0, transfer_runner=auto_runner)
            self.assertEqual(r1["triggered"], 1)
            self.assertEqual(r1["succeeded"], 1)
            # 冷却期内不重复触发
            r2 = col._maybe_auto_retransfer_untransferred(now + 3000, cooldown_seconds=1800.0, transfer_runner=auto_runner)
            self.assertEqual(r2["triggered"], 0)
            self.assertEqual(auto_called, ["e04"])

    def test_problem3_empty_strm_path_self_heals_and_generates_strm(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self._new_store(root)
            strm_root = root / "strm"
            strm_root.mkdir(parents=True)
            local_e02 = root / "dl" / "Westworld.S03E02.mkv"
            local_e02.parent.mkdir(parents=True)
            payload = b"westworld-s03e02-payload"
            local_e02.write_bytes(payload)

            core_config.save_core_config(
                store,
                {
                    "u115_storage": "115网盘",
                    "u115_library_roots": ["/影视资源"],
                    "local_strm_root": str(strm_root),
                    "strm_helper_origin": "http://127.0.0.1:3001",
                    "strm_url_format": "pickcode",
                },
            )

            cloud_path = "/影视资源/电视剧/西部世界 (2016)/Season 3/西部世界 - S03E02.mkv"
            now = 1_760_000_000_000
            with store.write() as db:
                db.execute(
                    """
                    INSERT INTO pt_pipeline_tasks(
                        pipeline_id, work_key, media_type, tmdb_id, title, year,
                        downloader, info_hash, state, total_bytes, downloaded_bytes,
                        uploaded_bytes, ratio, seeding_time_sec, estimated_pt_bytes,
                        retry_count, last_error, created_at, updated_at
                    ) VALUES ('pt:ww-s03e02', 'tv:63247', 'tv', '63247', '西部世界', '2016',
                              'qb', 'hash_e02', 'UPLOADED', ?, ?, 0, 0, 0, 0, 0, '', ?, ?)
                    """,
                    (len(payload), len(payload), now, now),
                )
                # S03E02 已 upload SUCCESS，但 strm_path 为空且磁盘尚未生成 .strm
                db.execute(
                    """
                    INSERT INTO pt_pipeline_files(
                        pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                        cloud_path, strm_path, size, upload_status, verify_status, state, updated_at
                    ) VALUES ('pt:ww-s03e02', NULL, 'e02', ?, '', ?, '', ?, 'SUCCESS', 'PENDING', 'UPLOADED', ?)
                    """,
                    (str(local_e02), cloud_path, len(payload), now),
                )

            import hashlib
            payload_sha1 = hashlib.sha1(payload).hexdigest()

            def fake_cloud_lookup(path: str) -> dict | None:
                if path == cloud_path:
                    return {
                        "exists": True,
                        "file_id": "fid_e02",
                        "pickcode": "pcE02Valid999",
                        "size": len(payload),
                        "sha1": payload_sha1,
                        "path": cloud_path,
                    }
                return None

            res = pt_verifier.verify_pipeline_task(
                store,
                "pt:ww-s03e02",
                cloud_lookup=fake_cloud_lookup,
                local_fast=False,
                enable_ffprobe=False,
                sync_ledger=False,
                now=now + 10_000,
            )
            self.assertEqual(res["state"], "VERIFIED")
            self.assertEqual(res["verified_files"], 1)

            expected_strm = strm_root / "电视剧" / "西部世界 (2016)" / "Season 3" / "西部世界 - S03E02.strm"
            self.assertTrue(expected_strm.is_file())
            self.assertIn("pickcode=pcE02Valid999", expected_strm.read_text(encoding="utf-8"))

            with store.read() as db:
                frow = db.execute("SELECT strm_path, verify_status FROM pt_pipeline_files WHERE pipeline_id='pt:ww-s03e02'").fetchone()
            self.assertEqual(frow["strm_path"], str(expected_strm))
            self.assertEqual(frow["verify_status"], "VERIFIED")

    def test_problem4_sqlite_lock_retry_in_execute_core_tasks_and_concurrent_writes(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self._new_store(root)
            strm_root = root / "strm"
            strm_root.mkdir(parents=True)

            # 1. 多线程并发写 Store 不应抛出 database is locked
            errors: list[BaseException] = []

            def worker(idx: int) -> None:
                try:
                    for j in range(15):
                        with store.write() as db:
                            Store.cursor(db, f"worker_{idx}", str(j), idx * 100 + j)
                except BaseException as exc:
                    errors.append(exc)

            threads = [Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])

            # 2. execute_core_tasks 写账本遇到瞬时 database is locked 时自动重试，绝不错误 rolled_back
            orig_write = store.write
            lock_inject_count = {"n": 0, "calls": 0}

            @contextmanager
            def flaky_write():
                lock_inject_count["calls"] += 1
                # 第 3、4 次写库（对应步骤 5 写账本阶段）注入瞬时 database is locked
                if lock_inject_count["calls"] in (3, 4):
                    lock_inject_count["n"] += 1
                    raise sqlite3.OperationalError("database is locked")
                with orig_write() as db:
                    yield db

            store.write = flaky_write  # type: ignore[method-assign]
            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                local_strm_root=str(strm_root),
                strm_helper_origin="http://127.0.0.1:3001",
                real_115_write_enabled=True,
            )
            src = "/大包/Movie.2025.mkv"
            dst = "/影视资源/电影/华语电影/测试片 (2025)/测试片 (2025) 2160p.mkv"
            storage = core_executor.SandboxCloudStorage({src: {"path": src, "pickcode": "pc123456"}})
            tasks = [{
                "object_id": "obj1",
                "work_key": "movie:99999",
                "media_type": "movie",
                "tmdb_id": "99999",
                "title": "测试片",
                "year": 2025,
                "decision": "ADD",
                "source_path": src,
                "pickcode": "pc123456",
                "size": 1024,
                "target": {"target_path": dst},
            }]
            out = core_executor.execute_core_tasks(
                store,
                tasks,
                cfg,
                _FakeAdapter(),
                storage=storage,
                dry_run=False,
                now=1_760_000_000_000,
            )
            self.assertEqual(lock_inject_count["n"], 2)
            self.assertEqual(out["status"], "completed")
            self.assertEqual(out["counts"]["done"], 1)
            self.assertEqual(out["counts"]["failed"], 0)
            self.assertEqual(out["counts"]["rolled_back"], 0)
            self.assertTrue(storage.exists(dst))


if __name__ == "__main__":
    unittest.main()
