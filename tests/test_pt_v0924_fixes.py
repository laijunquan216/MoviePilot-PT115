import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_pipeline = plugin.pt_pipeline
pt_verifier = plugin.pt_verifier
core_config = plugin.core_config
core_ledger = plugin.core_ledger
qb = plugin.qb


class PtV0924FixesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.strm_root = self.root / "strm"
        self.strm_root.mkdir(parents=True, exist_ok=True)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        core_config.save_core_config(self.store, {
            "u115_library_roots": ["/影视资源"],
            "local_strm_root": str(self.strm_root),
        })

    def _seed_tv_task(
        self,
        *,
        info_hash: str,
        title: str,
        tmdb_id: str,
        season: int,
        episodes: list[int],
        qb_state: str = "uploading",
        task_qb_status: str = "COMPLETE",
        pipeline_state: str = "UPLOADED",
        last_error: str = "",
        pollute_s01e23: bool = False,
    ) -> str:
        now = 1796900000000
        pid = f"pt:qb:{info_hash}"
        tfiles = []
        paths = []
        for idx, ep in enumerate(episodes):
            fname = f"{title}.S{season:02d}E{ep:02d}.1080p.WEB-DL.mkv"
            fpath = self.root / "downloads" / f"{title}_S{season:02d}" / fname
            fpath.parent.mkdir(parents=True, exist_ok=True)
            fpath.write_bytes(b"V" * (100 + idx))
            paths.append((f"id:{idx}", fname, str(fpath), fpath.stat().st_size, ep))
            tfiles.append(qb.TorrentFile(
                f"id:{idx}", fname, str(fpath), fpath.stat().st_size, True,
                task_qb_status == "COMPLETE",
            ))

        with self.store.write() as db:
            qb.observe(db, "qb", info_hash, {
                "name": f"{title}.S{season:02d}",
                "state": qb_state,
                "total_size": sum(p[3] for p in paths),
                "size": sum(p[3] for p in paths),
                "completed": sum(p[3] for p in paths) if task_qb_status == "COMPLETE" else 10,
                "amount_left": 0 if task_qb_status == "COMPLETE" else 999,
            }, tuple(tfiles), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (info_hash,)).fetchone()[0]
            db.execute("UPDATE torrent_tasks SET status=? WHERE id=?", (task_qb_status, tid))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, state, last_error, created_at, updated_at
                ) VALUES (?, ?, 'tv', ?, ?, '2025', 'qb', ?, ?, ?, ?, ?, ?)
                """,
                (pid, f"tv:{tmdb_id}", tmdb_id, title, info_hash, tid, pipeline_state, last_error, now, now),
            )
            for key, fname, fpath, fsize, ep in paths:
                if pollute_s01e23:
                    cpath = f"/影视资源/国产剧/{title} (2025)/Season 1/{title} - S01E23.mkv"
                    spath = str(self.strm_root / "国产剧" / f"{title} (2025)" / "Season 1" / f"{title} - S01E23.strm")
                    cfid = "cloud-e23"
                    cpc = "pick-e23"
                    csize = 939432347
                    vstat = "VERIFIED"
                    ustat = "SUCCESS"
                    vdetail = json.dumps({
                        "mode": "local_fast",
                        "cloud_exists": True,
                        "size_ok": True,
                        "sha1_ok": True,
                        "strm": {"exists": True, "readable": True, "matches_cloud": True},
                    }, ensure_ascii=False)
                else:
                    cpath = ""
                    spath = ""
                    cfid = ""
                    cpc = ""
                    csize = 0
                    vstat = "PENDING"
                    ustat = "PENDING"
                    vdetail = "{}"
                db.execute(
                    """
                    INSERT INTO pt_pipeline_files(
                        pipeline_id, task_id, file_key, local_src_path,
                        cloud_path, strm_path, cloud_fileid, cloud_pickcode,
                        size, cloud_size, upload_status, verify_status,
                        verify_detail_json, state, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pid, tid, key, fpath, cpath, spath, cfid, cpc,
                        fsize, csize, ustat, vstat, vdetail,
                        "VERIFIED" if vstat == "VERIFIED" else pipeline_state, now,
                    ),
                )
        return pid

    def test_downloading_and_other_season_tv_do_not_false_positive_replacement(self):
        # 资源库中已有《西部世界》第 1 季 S01E01 的 STRM 记录
        s1_strm = self.strm_root / "欧美剧" / "西部世界 (2016)" / "Season 1" / "西部世界 - S01E01.strm"
        s1_strm.parent.mkdir(parents=True, exist_ok=True)
        s1_strm.write_text("http://mp/redirect?pickcode=ww-s01e01", encoding="utf-8")
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, season, episode,
                    object_id, provider_id, pickcode, size, cloud_path, strm_path, strm_status, updated_at
                ) VALUES ('tv:63247:S01E01', 'tv', '63247', '西部世界', 2016, 1, 1,
                          'obj-s1e1', 'prov-s1e1', 'ww-s01e01', 2048,
                          '/影视资源/欧美剧/西部世界 (2016)/Season 1/西部世界 - S01E01.2160p.mkv',
                          ?, 'present', 1796900000000)
                """,
                (str(s1_strm),),
            )

        # 1) 正在下载中的第 2 季任务（DOWNLOADING）绝不能报洗版归档
        pid_dl = self._seed_tv_task(
            info_hash="a" * 40,
            title="西部世界",
            tmdb_id="63247",
            season=2,
            episodes=[1, 2],
            qb_state="downloading",
            task_qb_status="DOWNLOADING",
            pipeline_state="DOWNLOADING",
        )
        # 2) 已完成下载但尚未核验的第 2 季任务（UPLOADED），因库中只有 S01E01，不能跨季误报洗版
        pid_s2 = self._seed_tv_task(
            info_hash="b" * 40,
            title="西部世界",
            tmdb_id="63247",
            season=2,
            episodes=[1, 2],
            qb_state="uploading",
            task_qb_status="COMPLETE",
            pipeline_state="UPLOADED",
        )
        # 3) 确实是第 1 季 S01E01 的旧版 1080p 任务（FAILED），被库里同季同集 2160p 替换 -> 应归档并清空报错
        pid_s1_old = self._seed_tv_task(
            info_hash="c" * 40,
            title="西部世界",
            tmdb_id="63247",
            season=1,
            episodes=[1],
            qb_state="uploading",
            task_qb_status="COMPLETE",
            pipeline_state="FAILED",
            last_error="旧版核验失败",
        )
        with self.store.write() as db:
            db.execute(
                "UPDATE pt_pipeline_files SET cloud_path='/影视资源/欧美剧/西部世界 (2016)/Season 1/西部世界 - S01E01.1080p.mkv' WHERE pipeline_id=?",
                (pid_s1_old,),
            )

        items = {x["pipeline_id"]: x for x in pt_pipeline.list_pipeline_tasks(self.store)["items"]}

        dl_item = items[pid_dl]
        self.assertFalse(dl_item["replacement_archived"])
        self.assertEqual(dl_item["friendly_group"], "in_progress")
        self.assertEqual(dl_item["friendly_error"], "")

        s2_item = items[pid_s2]
        self.assertFalse(s2_item["replacement_archived"])
        self.assertNotIn("洗版", s2_item["friendly_error"])

        s1_item = items[pid_s1_old]
        self.assertTrue(s1_item["replacement_archived"])
        self.assertEqual(s1_item["friendly_group"], "done_seeding")
        self.assertEqual(s1_item["friendly_error"], "")
        self.assertEqual(s1_item["last_error"], "")

    def test_24_episode_tv_does_not_cross_match_s01e23_and_converges_verified(self):
        title = "低智商犯罪"
        tmdb_id = "250001"
        info_hash = "d" * 40
        show_strm_dir = self.strm_root / "国产剧" / f"{title} (2025)" / "Season 1"
        show_strm_dir.mkdir(parents=True, exist_ok=True)
        for ep in range(1, 25):
            sp = show_strm_dir / f"{title} - S01E{ep:02d}.strm"
            sp.write_text(f"http://mp/redirect?pickcode=pick-e{ep:02d}", encoding="utf-8")

        pid = self._seed_tv_task(
            info_hash=info_hash,
            title=title,
            tmdb_id=tmdb_id,
            season=1,
            episodes=list(range(1, 25)),
            pipeline_state="UPLOADED",
            last_error="检测到多个文件复用同一云端文件证据，必须重新核验",
            pollute_s01e23=True,
        )

        # 注入所有现实中会诱发串集到 S01E23 的数据：
        # 1) mp_observations 仅有一条按 info_hash 匹配的 S01E23 整理记录（src 不匹配当前路径）
        # 2) core_library_ledger 有一条缺少 season/episode 的旧记录指向 S01E23
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO mp_observations(
                    record_key, kind, downloader, info_hash, media_type, media_id, title,
                    src, dest, success, occurred_at, first_observed
                ) VALUES ('obs-e23', 'transfer', 'qb', ?, 'tv', ?, ?,
                          '/other/path/S01E23.mkv',
                          '/影视资源/国产剧/低智商犯罪 (2025)/Season 1/低智商犯罪 - S01E23.mkv',
                          1, 1796900001000, 1796900001000)
                """,
                (info_hash, tmdb_id, title),
            )
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, season, episode,
                    object_id, provider_id, pickcode, size, cloud_path, strm_path, strm_status, updated_at
                ) VALUES ('tv:250001', 'tv', ?, ?, 2025, NULL, NULL,
                          'cloud-e23', 'cloud-e23', 'pick-e23', 939432347,
                          '/影视资源/国产剧/低智商犯罪 (2025)/Season 1/低智商犯罪 - S01E23.mkv',
                          ?, 'valid', 1796900002000)
                """,
                (tmdb_id, title, str(show_strm_dir / f"{title} - S01E23.strm")),
            )

        # 执行一次状态同步 + 纯本地核验
        pt_pipeline.sync_pipeline_state(self.store, now=1796900005000)
        res = pt_verifier.verify_pipeline_task(self.store, pid, local_fast=True, sync_ledger=True, now=1796900006000)
        self.assertEqual(res["total_files"], 24)
        self.assertEqual(res["local_matched_files"], 24)
        self.assertEqual(res["cloud_verified_files"], 0)
        self.assertEqual(res["state"], "VERIFIED")
        self.assertEqual(res["last_error"], "")

        item = next(x for x in pt_pipeline.list_pipeline_tasks(self.store)["items"] if x["pipeline_id"] == pid)
        self.assertEqual(item["state"], "VERIFIED")
        self.assertEqual(item["ready_files"], 24)
        self.assertFalse(item["needs_reverify"])
        self.assertEqual(item["friendly_group"], "done_seeding")
        self.assertEqual(item["friendly_error"], "")
        self.assertEqual(item["last_error"], "")

        strm_paths = [str(f.get("strm_path") or "") for f in item["files"]]
        self.assertEqual(len(set(strm_paths)), 24)
        for f in item["files"]:
            expected_se = pt_verifier.extract_season_episode(f["local_src_path"])
            actual_se = pt_verifier.extract_season_episode(f["strm_path"])
            self.assertEqual(actual_se, expected_se, f"file {f['file_key']} 串集: {f['strm_path']}")
            if f.get("cloud_path"):
                self.assertEqual(pt_verifier.extract_season_episode(f["cloud_path"]), expected_se)

    def test_dismiss_single_and_batch_abnormal_and_ui_buttons(self):
        # 26 条已删种/缺失异常任务 + 1 条下载中任务 + 1 条非缺失类校验失败任务
        now = 1796900000000
        missing_pids = []
        with self.store.write() as db:
            for idx in range(26):
                ih = f"{idx:040x}"
                pid = f"pt:qb:{ih}"
                missing_pids.append(pid)
                fname = f"Deleted.Movie.{idx}.mkv"
                missing_path = str(self.root / "gone" / fname)
                qb.observe(db, "qb", ih, {
                    "name": fname, "state": "missingFiles", "total_size": 100,
                    "size": 100, "completed": 100, "amount_left": 0,
                }, (qb.TorrentFile("id:0", fname, missing_path, 100, True, True),), now)
                tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
                if idx < 13:
                    db.execute("UPDATE torrent_tasks SET status='MISSING', missing_count=1 WHERE id=?", (tid,))
                else:
                    db.execute("UPDATE torrent_tasks SET status='ERROR' WHERE id=?", (tid,))
                db.execute(
                    """
                    INSERT INTO pt_pipeline_tasks(
                        pipeline_id, work_key, media_type, tmdb_id, title, year,
                        downloader, info_hash, torrent_task_id, state, last_error, created_at, updated_at
                    ) VALUES (?, ?, 'movie', ?, ?, '2024', 'qb', ?, ?, 'FAILED', 'qBittorrent 任务状态异常 (ERROR)', ?, ?)
                    """,
                    (pid, f"movie:{1000 + idx}", str(1000 + idx), f"已删种电影{idx}", ih, tid, now, now),
                )
                db.execute(
                    """
                    INSERT INTO pt_pipeline_files(
                        pipeline_id, task_id, file_key, local_src_path, size,
                        upload_status, verify_status, verify_detail_json, state, updated_at
                    ) VALUES (?, ?, 'id:0', ?, 100, 'PENDING', 'PENDING', '{}', 'FAILED', ?)
                    """,
                    (pid, tid, missing_path, now),
                )

        # 1 条下载中正常任务
        dl_pid = self._seed_tv_task(
            info_hash="e" * 40,
            title="正常下载剧",
            tmdb_id="300001",
            season=1,
            episodes=[1],
            qb_state="downloading",
            task_qb_status="DOWNLOADING",
            pipeline_state="DOWNLOADING",
        )

        # 先验证单个 dismiss 后立即移出「有异常」（不再被 qb_missing 拉回 abnormal）
        pt_pipeline.dismiss_pipeline_task(self.store, missing_pids[0], now=now + 1000)
        after_one = pt_pipeline.list_pipeline_tasks(self.store, group="abnormal")
        self.assertNotIn(missing_pids[0], [x["pipeline_id"] for x in after_one["items"]])

        # 再验证一键批量忽略剩余全部 25 条已删种/缺失异常
        batch_res = pt_pipeline.dismiss_abnormal_tasks(self.store, now=now + 2000)
        self.assertEqual(batch_res["dismissed_count"], 25)

        after_batch = pt_pipeline.list_pipeline_tasks(self.store, group="abnormal")
        self.assertEqual(after_batch["total"], 0)

        # 下载中任务不受影响
        all_items = {x["pipeline_id"]: x for x in pt_pipeline.list_pipeline_tasks(self.store)["items"]}
        self.assertEqual(all_items[dl_pid]["friendly_group"], "in_progress")

        # 验证前端 PtTasksTab.vue 模板契约：所有卡片始终显示「忽略/移除」按钮 + 有异常筛选栏顶部批量按钮
        vue_src = (Path(__file__).parents[1] / "plugins.v3/pt115orchestrator/src/PtTasksTab.vue").read_text(encoding="utf-8")
        self.assertNotIn("!['TORRENT_CLEANED', 'DISMISSED', 'ARCHIVED'].includes(item.state)", vue_src)
        self.assertIn("忽略/移除", vue_src)
        self.assertIn("一键忽略全部已删种/缺失异常", vue_src)
        self.assertIn("/pt/tasks/dismiss-abnormal", vue_src)


if __name__ == "__main__":
    unittest.main()
