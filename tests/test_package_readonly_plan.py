import unittest

from support import load_plugin

plugin, _ = load_plugin()
build_readonly_index_plan = plugin.package_plan.build_readonly_index_plan


def file_item(
    object_id: int,
    path: str,
    *,
    size: int = 1000,
    sha1: str | None = None,
    has_pickcode: int = 1,
):
    name = path.rsplit("/", 1)[-1]
    return {
        "id": object_id,
        "provider_id": f"p{object_id}",
        "kind": "file",
        "path": path,
        "original_path": path,
        "name": name,
        "size": str(size),
        "sha1": sha1 or f"{object_id:040x}",
        "sha1_source": "mp_u115_fileitem",
        "has_pickcode": has_pickcode,
    }


class ReadonlyIndexPlanTests(unittest.TestCase):
    def test_end_to_end_conversion_covers_duplicates_coexist_conflicts_and_readonly_gate(self):
        sha_exact_lib = "a" * 40
        sha_exact_pkg = "b" * 40
        sha_size_conflict = "c" * 40

        library_items = [
            file_item(101, "/PT115测试/媒体库/电影/Alpha (2024)/Alpha (2024) - 1080p.mkv",
                      size=5000, sha1=sha_exact_lib),
            file_item(102, "/PT115测试/媒体库/电影/Beta (2023)/Beta (2023) - 2160p.SDR.mkv",
                      size=8000, sha1="1" * 40),
            file_item(103, "/PT115测试/媒体库/电影/Gamma (2022)/Gamma (2022).1080p.mkv",
                      size=4000, sha1="2" * 40),
            file_item(104, "/PT115测试/媒体库/电影/Delta (2021)/Delta (2021) - 1080p.mkv",
                      size=3000, sha1="3" * 40),
            file_item(105, "/PT115测试/媒体库/电影/SizeErr (2020)/SizeErr (2020).mkv",
                      size=9000, sha1=sha_size_conflict),
            file_item(106, "/PT115测试/媒体库/电视剧/ShowA (2024)/Season 1/ShowA - S01E01.mkv",
                      size=2000, sha1="4" * 40),
            file_item(107, "/PT115测试/媒体库/电影/Upgraded (2024)/Upgraded (2024) - 1080p.mkv",
                      size=6000, sha1="5" * 40),
        ]

        package_items = [
            # 1. 精确重复（跨库 SHA1+大小一致）
            file_item(1, "/PT115测试/待处理/首包01/Alpha (2024)/Alpha.2024.1080p.mkv",
                      size=5000, sha1=sha_exact_lib),
            # 2-3. 包内精确重复
            file_item(2, "/PT115测试/待处理/首包01/DupPkg/DupA.2024.1080p.mkv",
                      size=3500, sha1=sha_exact_pkg),
            file_item(3, "/PT115测试/待处理/首包01/DupPkg/DupB.2024.1080p.mkv",
                      size=3500, sha1=sha_exact_pkg),
            # 4. 版本共存（同 TMDB 作品，Dolby Vision vs SDR）
            file_item(4, "/PT115测试/待处理/首包01/Beta (2023)/Beta.2023.2160p.DV.mkv",
                      size=9500, sha1="d" * 40),
            # 5. 疑似重复（未确认 TMDB，但同名同年与库内 Gamma 命中）
            file_item(5, "/PT115测试/待处理/首包01/Gamma (2022)/Gamma.2022.2160p.mkv",
                      size=7000, sha1="e" * 40),
            # 6-7. 批内目标路径冲突（两个独立文件映射到同一目标路径）
            file_item(6, "/PT115测试/待处理/首包01/Clash1/Echo.2024.1080p.mkv",
                      size=4100, sha1="f" * 40),
            file_item(7, "/PT115测试/待处理/首包01/Clash2/Echo.2024.1080p.mkv",
                      size=4200, sha1="0" * 39 + "7"),
            # 8. 同 SHA1 文件大小冲突
            file_item(8, "/PT115测试/待处理/首包01/SizeErr (2020)/SizeErr.2020.mkv",
                      size=9100, sha1=sha_size_conflict),
            # 9. 剧集补集（库内有 S01E01，包内为 S01E02）
            file_item(9, "/PT115测试/待处理/首包01/ShowA (2024)/ShowA.S01E02.1080p.mkv",
                      size=2100, sha1="0" * 39 + "9"),
            # 10. 实测画质升级（音轨顺序不同但不强制共存）
            file_item(10, "/PT115测试/待处理/首包01/Upgraded (2024)/Upgraded.2024.2160p.mkv",
                      size=12000, sha1="0" * 39 + "a"),
            # 11. 独立新增（无重复无冲突，但仍受只读门禁禁止执行）
            file_item(11, "/PT115测试/待处理/首包01/Fresh (2024)/Fresh.2024.1080p.mkv",
                      size=4500, sha1="0" * 39 + "b"),
            # 12. 旧刮削元数据默认忽略（不删除源对象）
            file_item(12, "/PT115测试/待处理/首包01/Alpha (2024)/movie.nfo",
                      size=256, sha1="0" * 39 + "c"),
            # 13. 外挂字幕附件
            file_item(13, "/PT115测试/待处理/首包01/Fresh (2024)/Fresh.2024.chs.srt",
                      size=128, sha1="0" * 39 + "d"),
        ]

        identities = {
            "101": {"tmdb_id": "1001", "media_type": "movie", "title": "Alpha", "year": 2024},
            "1": {"tmdb_id": "1001", "media_type": "movie", "title": "Alpha", "year": 2024},
            "102": {"tmdb_id": "1002", "media_type": "movie", "title": "Beta", "year": 2023},
            "4": {"tmdb_id": "1002", "media_type": "movie", "title": "Beta", "year": 2023},
            "6": {"tmdb_id": "1006", "media_type": "movie", "title": "Echo", "year": 2024},
            "7": {"tmdb_id": "1007", "media_type": "movie", "title": "Echo", "year": 2024,
                  "target": "/PT115测试/媒体库/电影/Echo (2024)/Echo (2024) - 1080p.mkv"},
            "106": {"tmdb_id": "2001", "media_type": "tv", "title": "ShowA", "year": 2024,
                    "season": 1, "episode": 1, "episodes": [1]},
            "9": {"tmdb_id": "2001", "media_type": "tv", "title": "ShowA", "year": 2024,
                  "season": 1, "episode": 2, "episodes": [2]},
            "107": {
                "tmdb_id": "10070", "media_type": "movie", "title": "Upgraded", "year": 2024,
                "ffprobe": {"height": [1080], "video_bps": [10000]},
                "traits": {"height": [1080], "video_bps": [10000], "audio": ["zh", "en"], "codec": ["HEVC"]},
            },
            "10": {
                "tmdb_id": "10070", "media_type": "movie", "title": "Upgraded", "year": 2024,
                "ffprobe": {"height": [2160], "video_bps": [20000]},
                "traits": {"height": [2160], "video_bps": [20000], "audio": ["en", "zh"], "codec": ["HEVC"]},
            },
            "11": {"tmdb_id": "1011", "media_type": "movie", "title": "Fresh", "year": 2024},
        }

        plan = build_readonly_index_plan(
            package_items,
            library_items,
            identities=identities,
            realtime_source_verified=True,
            target_authorized=True,
        )

        self.assertEqual(plan["schema"], "readonly-index-plan:v1")
        self.assertTrue(plan["readonly"])
        self.assertEqual(plan["writes"], 0)
        self.assertEqual(plan["file_content_reads"], 0)
        self.assertEqual(plan["indexed_counts"]["total_files"], 20)
        self.assertEqual(plan["indexed_counts"]["package_files"], 13)
        self.assertEqual(plan["indexed_counts"]["library_files"], 7)

        by_id = {item["object_id"]: item for item in plan["items"]}

        # 逐项审计字段完备且严格禁止执行
        for item in plan["items"]:
            self.assertIn("version_advice", item)
            self.assertIn("preflight", item)
            self.assertIn("conflict_reason", item)
            self.assertIn("manual_review", item)
            self.assertIn("actual_eligible", item)
            self.assertFalse(item["allowed"])
            self.assertFalse(item["preflight"]["allowed"])
            self.assertEqual(item["actual_eligible"], 0)

        # 1. 跨库精确重复
        self.assertEqual(by_id[1]["version_advice"]["action"], "skip")
        self.assertEqual(by_id[1]["duplicates"]["exact_library"], ["lib-101"])
        self.assertIn("命中完全重复对象", by_id[1]["conflict_reason"])

        # 2-3. 包内精确重复
        self.assertEqual(by_id[2]["version_advice"]["action"], "skip")
        self.assertEqual(by_id[2]["duplicates"]["exact_package"], [3])
        self.assertEqual(by_id[3]["duplicates"]["exact_package"], [2])

        # 4. 版本共存
        self.assertEqual(by_id[4]["version_advice"]["action"], "coexist")
        self.assertTrue(by_id[4]["manual_review"])
        self.assertIn("多版本共存待人工复核", by_id[4]["conflict_reason"])

        # 5. 疑似重复
        self.assertEqual(by_id[5]["version_advice"]["action"], "review")
        self.assertEqual(by_id[5]["version_advice"]["relation"], "疑似相同")
        self.assertEqual(by_id[5]["duplicates"]["suspected_library"], ["lib-103"])
        self.assertTrue(by_id[5]["manual_review"])
        self.assertIn("疑似重复待核", by_id[5]["conflict_reason"])

        # 6-7. 批内目标路径冲突
        self.assertIn("same_batch_target_conflict", by_id[6]["preflight"]["conflicts"])
        self.assertIn("本批次目标路径冲突", by_id[6]["conflict_reason"])
        self.assertIn("same_batch_target_conflict", by_id[7]["preflight"]["conflicts"])

        # 8. 同 SHA1 大小冲突
        self.assertIn("size_conflict", by_id[8]["preflight"]["conflicts"])
        self.assertIn("同SHA1文件大小冲突", by_id[8]["conflict_reason"])

        # 9. 剧集补集
        self.assertEqual(by_id[9]["version_advice"]["action"], "episode")
        self.assertIn("无写授权", by_id[9]["conflict_reason"])

        # 10. 实测分辨率升级（音轨乱序不误判共存）
        self.assertEqual(by_id[10]["version_advice"]["action"], "upgrade")
        self.assertTrue(by_id[10]["manual_review"])

        # 11. 独立新增（仅受无写授权与执行资格门禁限制）
        self.assertEqual(by_id[11]["version_advice"]["action"], "add")
        self.assertIn("无写授权", by_id[11]["conflict_reason"])

        # 12. 旧刮削元数据默认忽略
        self.assertEqual(by_id[12]["file_role"], "ignored_metadata")
        self.assertEqual(by_id[12]["version_advice"]["action"], "skip")
        self.assertIn("默认忽略旧元数据附件", by_id[12]["conflict_reason"])
        self.assertNotIn("exact_duplicate", by_id[12]["preflight"]["conflicts"])

        # 13. 外挂字幕附件
        self.assertEqual(by_id[13]["file_role"], "attachment")
        self.assertEqual(by_id[13]["version_advice"]["action"], "review")
        self.assertIn("外挂附件随正片核验", by_id[13]["conflict_reason"])

        # 汇总统计一致性
        summary = plan["summary"]
        self.assertEqual(summary["total_items"], 13)
        self.assertEqual(summary["allowed"], 0)
        self.assertEqual(summary["actual_eligible"], 0)
        self.assertEqual(summary["execution_forbidden"], 13)
        self.assertEqual(summary["version_coexist"], 1)
        self.assertGreaterEqual(summary["exact_duplicates"], 3)
        self.assertGreaterEqual(summary["suspected_duplicates"], 1)
