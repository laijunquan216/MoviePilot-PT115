import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_verifier = plugin.pt_verifier
core_config = plugin.core_config


class PhaseP2VerifierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

        self.strm_root = self.root / "strm"
        self.strm_root.mkdir(parents=True, exist_ok=True)
        core_config.save_core_config(self.store, {
            "u115_library_roots": ["/影视资源"],
            "local_strm_root": str(self.strm_root),
        })

    def _seed_task_and_files(self, pipeline_id: str, files: list[dict], *, tmdb_id: str = "555"):
        now = 1796864410000
        ih = pipeline_id.split(":")[-1]
        with self.store.write() as db:
            plugin.qb.observe(db, "qb-main", ih, {
                "name": "测试电影", "state": "uploading", "size": 100, "downloaded": 100,
            }, (), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, site_name, state,
                    total_bytes, downloaded_bytes, created_at, updated_at
                ) VALUES (?, ?, 'movie', ?, '测试电影', '2024', 'qb-main', ?, ?, 'M-Team', 'UPLOADED', 100, 100, ?, ?)
                """,
                (pipeline_id, f"movie:{tmdb_id}", tmdb_id, ih, tid, now, now),
            )
            for idx, f in enumerate(files):
                db.execute(
                    """
                    INSERT INTO pt_pipeline_files(
                        pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                        cloud_path, size, upload_status, verify_status, state, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'SUCCESS', 'PENDING', 'UPLOADED', ?)
                    """,
                    (
                        pipeline_id, tid, f"id:{idx}", f["local_path"], f["local_path"],
                        f["cloud_path"], f["size"], now,
                    ),
                )

    def test_verify_full_pass_and_sync_to_core_library_ledger(self):
        local_video = self.root / "video.mkv"
        payload = b"PT115-VERIFIED-CONTENT-2026" * 1024
        local_video.write_bytes(payload)
        expected_sha1 = hashlib.sha1(payload).hexdigest().lower()
        self.assertEqual(pt_verifier.compute_file_sha1(local_video, chunk_size=4096), expected_sha1)

        cloud_path = "/影视资源/电影/华语电影/测试电影 (2024)/测试电影 (2024).mkv"
        strm_file = self.strm_root / "电影/华语电影/测试电影 (2024)/测试电影 (2024).strm"
        strm_file.parent.mkdir(parents=True, exist_ok=True)
        strm_file.write_text("http://127.0.0.1:3001/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc123456\n", encoding="utf-8")
        (strm_file.parent / "测试电影 (2024).nfo").write_text("<movie/>", encoding="utf-8")
        (strm_file.parent / "poster.jpg").write_bytes(b"JPEG")

        pid = "qb-main:" + "a" * 40
        self._seed_task_and_files(pid, [{
            "local_path": str(local_video),
            "cloud_path": cloud_path,
            "size": len(payload),
        }])

        def fake_cloud(path):
            self.assertEqual(path, cloud_path)
            return {
                "exists": True,
                "file_id": "fid999",
                "pickcode": "pc123456",
                "size": len(payload),
                "sha1": expected_sha1,
                "path": cloud_path,
            }

        def fake_probe(url):
            self.assertIn("pc123456", url)
            return {"ok": True, "parsed": {"resolution": "2160p", "video_codec": "H265"}}

        res = pt_verifier.verify_pipeline_task(
            self.store, pid,
            cloud_lookup=fake_cloud,
            ffprobe_runner=fake_probe,
            enable_ffprobe=True,
            sync_ledger=True,
            now=1796864420000,
        )
        self.assertEqual(res["state"], "VERIFIED")
        self.assertEqual(res["verified_files"], 1)
        self.assertEqual(res["ledger_synced"], 1)

        with self.store.read() as db:
            ledger_row = db.execute(
                "SELECT * FROM core_library_ledger WHERE work_key='movie:555'"
            ).fetchone()
            self.assertIsNotNone(ledger_row)
            self.assertEqual(ledger_row["pickcode"], "pc123456")
            self.assertEqual(ledger_row["sha1"], expected_sha1)

    def test_multi_file_partial_failure_blocks_task_promotion(self):
        v1 = self.root / "ep1.mkv"
        v2 = self.root / "ep2.mkv"
        v1.write_bytes(b"EP1_OK")
        v2.write_bytes(b"EP2_LOCAL")
        sha1_1 = hashlib.sha1(b"EP1_OK").hexdigest().lower()

        c1 = "/影视资源/电影/ep1.mkv"
        c2 = "/影视资源/电影/ep2.mkv"
        (self.strm_root / "电影").mkdir(parents=True, exist_ok=True)
        (self.strm_root / "电影/ep1.strm").write_text("http://mp/redirect_url?pickcode=pc1\n", encoding="utf-8")
        (self.strm_root / "电影/ep2.strm").write_text("http://mp/redirect_url?pickcode=pc2\n", encoding="utf-8")

        pid = "qb-main:" + "b" * 40
        self._seed_task_and_files(pid, [
            {"local_path": str(v1), "cloud_path": c1, "size": 6},
            {"local_path": str(v2), "cloud_path": c2, "size": 9},
        ], tmdb_id="777")

        def fake_cloud(path):
            if path == c1:
                return {"exists": True, "file_id": "1", "pickcode": "pc1", "size": 6, "sha1": sha1_1, "path": c1}
            return {"exists": True, "file_id": "2", "pickcode": "pc2", "size": 9, "sha1": "0" * 40, "path": c2}

        res = pt_verifier.verify_pending_tasks(
            self.store,
            cloud_lookup=fake_cloud,
            ffprobe_runner=lambda _u: {"ok": True},
            enable_ffprobe=True,
            sync_ledger=True,
            now=1796864430000,
        )
        self.assertEqual(res["checked"], 1)
        self.assertEqual(res["verified"], 0)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["ledger_synced"], 0)


if __name__ == "__main__":
    unittest.main()
