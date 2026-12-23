import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_pipeline = plugin.pt_pipeline
core_ledger = plugin.core_ledger
qb = plugin.qb
ROOT = Path(__file__).parents[1]


class PtV0925UiPolishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_1_replacement_archived_file_details_use_neutral_note_without_red_errors(self):
        now = 1796950000000
        ih = "f" * 40
        pid = f"pt:qb:{ih}"
        src = self.root / "My.People.My.Homeland.2020.1080p.mkv"
        src.write_bytes(b"M" * 64)
        new_strm = self.root / "strm" / "电影" / "我和我的家乡 (2020)" / "我和我的家乡 (2020) 2160p.strm"
        new_strm.parent.mkdir(parents=True, exist_ok=True)
        new_strm.write_text("http://mp/redirect?pickcode=homeland-2160p", encoding="utf-8")

        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            qb.observe(db, "qb", ih, {
                "name": src.name, "state": "uploading", "total_size": 64,
                "size": 64, "completed": 64, "amount_left": 0,
            }, (qb.TorrentFile("id:0", src.name, str(src), 64, True, True),), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, state, last_error, created_at, updated_at
                ) VALUES (?, 'movie:735110', 'movie', '735110', '我和我的家乡', '2020',
                          'qb', ?, ?, 'FAILED', '115云端文件不存在', ?, ?)
                """,
                (pid, ih, tid, now, now),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, cloud_path, size,
                    upload_status, verify_status, verify_detail_json, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, '', 64, 'PENDING', 'FAILED', ?, 'FAILED', ?)
                """,
                (
                    pid, tid, str(src),
                    json.dumps({"reasons": ["115 云端文件不存在", "STRM 与云端对象不匹配"]}, ensure_ascii=False),
                    now,
                ),
            )
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, object_id, provider_id,
                    pickcode, size, cloud_path, strm_path, strm_status, updated_at
                ) VALUES ('movie:735110', 'movie', '735110', '我和我的家乡', 2020,
                          'obj-new', 'prov-new', 'homeland-2160p', 256,
                          '/影视资源/电影/我和我的家乡 (2020)/我和我的家乡 (2020) 2160p.mkv',
                          ?, 'present', ?)
                """,
                (str(new_strm), now),
            )

        item = next(x for x in pt_pipeline.list_pipeline_tasks(self.store)["items"] if x["pipeline_id"] == pid)
        self.assertTrue(item["replacement_archived"])
        self.assertEqual(item["friendly_group"], "done_seeding")
        self.assertEqual(item["friendly_error"], "")
        self.assertEqual(item["last_error"], "")
        self.assertEqual(len(item["files"]), 1)
        fdetail = item["files"][0]["verify_detail"]
        self.assertTrue(fdetail["replacement_archived"])
        self.assertEqual(fdetail["reasons"], [])
        self.assertIn("该作品已被更高版本洗版替换，资源库与STRM已指向新版，旧PT记录已自动归档", fdetail["replacement_note"])

    def test_2_and_3_tasks_tab_three_row_layout_replacement_badge_and_5s_notice_auto_dismiss(self):
        src = (ROOT / "plugins.v3/pt115orchestrator/src/PtTasksTab.vue").read_text(encoding="utf-8")
        # 1) 洗版归档徽章与中性说明
        self.assertIn("已洗版归档", src)
        self.assertIn("该作品已被更高版本洗版替换，资源库与STRM已指向新版，旧PT记录已自动归档", src)
        self.assertIn("v-else-if=\"item.total_files > 0\"", src)
        # 2) 固定三行结构：row-1 仅放标题徽章，row-2 左侧进度条右侧右对齐按钮，row-3 放指标
        self.assertIn("pt-task-row-1", src)
        self.assertIn("pt-task-row-2", src)
        self.assertIn("pt-task-row-3", src)
        row1_pos = src.index("pt-task-row-1")
        row2_pos = src.index("pt-task-row-2")
        row3_pos = src.index("pt-task-row-3")
        self.assertLess(row1_pos, row2_pos)
        self.assertLess(row2_pos, row3_pos)
        # 操作按钮位于 row-2 而非 row-1
        row1_block = src[row1_pos:row2_pos]
        row2_block = src[row2_pos:row3_pos]
        self.assertNotIn("核验完整", row1_block)
        self.assertIn("核验完整", row2_block)
        self.assertIn("justify-end", row2_block)
        self.assertIn("ms-auto", row2_block)
        # 3) 顶部操作成功提示条 5 秒自动消失
        self.assertIn("watch(notice", src)
        self.assertIn("5000", src)
        self.assertIn("onBeforeUnmount", src)

    def test_4_and_5_cleanup_tab_right_aligned_rows_and_policy_linked_settings_footer(self):
        src = (ROOT / "plugins.v3/pt115orchestrator/src/PtCleanupTab.vue").read_text(encoding="utf-8")
        # 4) 列表左右对齐结构：右侧统一右对齐站点徽章 + 预计腾出 + 技术详情
        self.assertIn("pt-cleanup-row", src)
        row_start = src.index("pt-cleanup-row")
        row_end = src.index("v-expand-transition", row_start)
        row_block = src[row_start:row_end]
        right_start = row_block.index("justify-end ga-2 ms-auto")
        right_block = row_block[right_start:]
        self.assertIn("item.site_name", right_block)
        self.assertIn("预计腾出", right_block)
        self.assertIn("技术详情", right_block)
        # 5) 最低保种时长与最低分享率仅在 after_seed 时显示，切到 after_verified/manual_only 隐藏
        self.assertIn("v-if=\"cfg.cleanup_timing_policy === 'after_seed'\"", src)
        self.assertNotIn(":disabled=\"cfg.cleanup_timing_policy === 'manual_only'\"", src)
        # 底部固定工具栏，保存按钮固定在右下角 ms-auto
        self.assertIn("pt-cleanup-settings-footer", src)
        footer_start = src.index("pt-cleanup-settings-footer")
        footer_block = src[footer_start:footer_start + 1200]
        self.assertIn("ms-auto", footer_block)
        self.assertIn("保存保种与清理设置", footer_block)
        # 顶部成功提示条 5 秒自动消失
        self.assertIn("watch(notice", src)
        self.assertIn("5000", src)


if __name__ == "__main__":
    unittest.main()
