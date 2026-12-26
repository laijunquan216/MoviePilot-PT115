"""v0.9.64 第十一批回归测试：
1. 执行错误分类处理：
   - 目标文件已存在：skipped_exists 不回滚不计失败，并自动标为 executed 防止重复提交；筛选阶段提前按账本目标路径判重；
   - 源文件不存在：执行前预检 source_missing，自动从待处理剔除并标注原因；
   - scrape_failed：自动重试一次，仍失败则降级保留 115 文件、本地 STRM 与账本，不回滚整项；
2. 打码路径（如 /刮削完电影/13【洪金宝】/1*******/八両金.mkv）通过 115 file_id 定位并正常移动入库；
3. P5 检查按钮收纳至「更多操作」下拉菜单，执行步骤状态标签全中文。
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from support import ROOT, load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_config = _PLUGIN.core_config
core_executor = _PLUGIN.core_executor
core_ledger = _PLUGIN.core_ledger
core_mp_adapter = _PLUGIN.core_mp_adapter

SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"


class _FakeLiveSandbox(core_executor.SandboxCloudStorage):
    is_real_storage = True


class V0964Batch11ExecErrorsMaskedPathAndP5MenuTests(unittest.TestCase):
    def _new_store(self, root: Path):
        store = Store(root / "pt115.db")
        store.start()
        self.addCleanup(store.stop)
        return store

    def test_1_target_exists_and_source_missing_classified_and_synced(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            strm_root = root / "strm"
            strm_root.mkdir()
            store = self._new_store(root)
            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                u115_package_roots=["/大包"],
                local_strm_root=str(strm_root),
                strm_helper_origin="http://127.0.0.1:3001",
                priority_rule_group="PT115",
                real_115_write_enabled=True,
            )
            adapter = core_mp_adapter.MPNativeAdapter(
                scrape_fn=lambda p, rec: {"scraped": True},
            )
            dst_exists = "/影视资源/电影/外语电影/敢死队 (2010)/敢死队 (2010).mkv"
            src_exists = "/大包/Expendables.2010.mkv"
            src_missing = "/大包/AlreadyGone.2010.mkv"
            dst_missing = "/影视资源/电影/外语电影/已消失片 (2010)/已消失片 (2010).mkv"

            storage = _FakeLiveSandbox({
                src_exists: {"path": src_exists, "pickcode": "pc_ex1"},
                dst_exists: {"path": dst_exists, "pickcode": "pc_dst1"},
            })
            tasks = [
                {
                    "object_id": "oid_ex", "provider_id": "1001", "work_key": "movie:27578",
                    "media_type": "movie", "tmdb_id": "27578", "title": "敢死队", "year": 2010,
                    "decision": "ADD", "name": "Expendables.2010.mkv",
                    "source_path": src_exists, "pickcode": "pc_ex1", "sha1": "s1", "size": 1000,
                    "target": {"target_path": dst_exists},
                },
                {
                    "object_id": "oid_miss", "provider_id": "1002", "work_key": "movie:99901",
                    "media_type": "movie", "tmdb_id": "99901", "title": "已消失片", "year": 2010,
                    "decision": "ADD", "name": "AlreadyGone.2010.mkv",
                    "source_path": src_missing, "pickcode": "pc_ms1", "sha1": "s2", "size": 1000,
                    "target": {"target_path": dst_missing},
                },
            ]
            res = core_executor.execute_core_tasks(
                store, tasks, cfg, adapter, storage=storage, dry_run=False, now=1_760_000_000_000,
            )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["counts"]["failed"], 0)
            self.assertEqual(res["counts"]["rolled_back"], 0)
            self.assertEqual(res["counts"]["skipped_exists"], 1)
            self.assertEqual(res["counts"]["source_missing"], 1)
            by_oid = {s["object_id"]: s for s in res["steps"]}
            self.assertEqual(by_oid["oid_ex"]["status"], "skipped_exists")
            self.assertEqual(by_oid["oid_miss"]["status"], "source_missing")

            # 同步回筛选结果：目标已存在标 executed=True；源缺失自动踢出待处理（KEEP_IN_PACKAGE）
            enriched = core_executor.enrich_screening_with_executions(store, {"items": tasks, "summary": {}})
            e_by_oid = {it["object_id"]: it for it in enriched["items"]}
            self.assertTrue(e_by_oid["oid_ex"]["executed"])
            self.assertFalse(e_by_oid["oid_miss"]["executed"])
            self.assertEqual(e_by_oid["oid_miss"]["decision"], "KEEP_IN_PACKAGE")
            self.assertFalse(e_by_oid["oid_miss"]["manual_eligible"])
            self.assertEqual(enriched["summary"]["add"], 0)

            # 筛选阶段提前按账本目标路径判重
            with store.write() as db:
                core_ledger.ensure_ledger_schema(db)
                db.execute(
                    """
                    INSERT INTO core_library_ledger(
                        work_key, media_type, tmdb_id, title, year, object_id, provider_id,
                        pickcode, sha1, size, cloud_path, rule_group, priority_rank, priority_label,
                        pri_order, strm_path, strm_status, updated_at
                    ) VALUES (
                        'movie:77777', 'movie', '77777', '同路径旧作', 2010, 'o77', 'p77',
                        'pc77', 'other_sha1', 2000, ?, 'PT115', 1, 'P1', 100, '', 'present', 100
                    )
                    """,
                    (dst_exists,),
                )
            scr_adapter = core_mp_adapter.MPNativeAdapter(
                recognize_fn=lambda path, **kw: {"media_type": "movie", "tmdb_id": "27578", "title": "敢死队", "year": 2010},
                priority_fn=lambda name, **kw: {"rule_group": "PT115", "priority_rank": 1, "pri_order": 100, "label": "P1"},
            )
            scr_adapter.recommend_target = lambda *a, **kw: {"target_path": dst_exists, "category": "外语电影"}  # type: ignore[method-assign]
            scr_out = core_ledger.screen_package_files(
                store,
                [{"id": "p1", "provider_id": "p1", "kind": "file", "path": src_exists, "size": 1000, "sha1": "new_sha1", "pickcode": "pc1"}],
                cfg,
                scr_adapter,
            )
            self.assertEqual(scr_out["items"][0]["decision"], "KEEP_IN_PACKAGE")
            self.assertIn("目标路径已在 115 资源库账本中存在", scr_out["items"][0]["reason"])

    def test_2_scrape_failed_retries_then_degrades_keeping_115_and_strm(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            strm_root = root / "strm"
            strm_root.mkdir()
            store = self._new_store(root)
            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                u115_package_roots=["/大包"],
                local_strm_root=str(strm_root),
                strm_helper_origin="http://127.0.0.1:3001",
                priority_rule_group="PT115",
                real_115_write_enabled=True,
            )
            scrape_calls = {"n": 0}

            def always_fail_scrape(strm_p: str, rec: dict):
                scrape_calls["n"] += 1
                return {"scraped": False, "error": "tmdb_sp_not_found"}

            adapter = core_mp_adapter.MPNativeAdapter()
            adapter.scrape_strm = always_fail_scrape  # type: ignore[method-assign]
            src = "/大包/Legal.High.SP.2013.mkv"
            dst = "/影视资源/电影/外语电影/胜者即是正义 SP (2013)/胜者即是正义 SP (2013).mkv"
            storage = _FakeLiveSandbox({src: {"path": src, "pickcode": "pcsp1234567890"}})
            tasks = [
                {
                    "object_id": "oid_sp", "provider_id": "2001", "work_key": "movie:201301",
                    "media_type": "movie", "tmdb_id": "201301", "title": "胜者即是正义 SP", "year": 2013,
                    "decision": "ADD", "name": "Legal.High.SP.2013.mkv",
                    "source_path": src, "pickcode": "pcsp1234567890", "sha1": "sha_sp", "size": 2048,
                    "target": {"target_path": dst},
                }
            ]
            res = core_executor.execute_core_tasks(
                store, tasks, cfg, adapter, storage=storage, dry_run=False, now=1_760_000_000_000,
            )
            # 重试 1 次（共调 2 次）后仍失败 -> 降级保留 115 文件与 STRM，不回滚整项
            self.assertEqual(scrape_calls["n"], 2)
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["counts"]["done"], 1)
            self.assertEqual(res["counts"]["rolled_back"], 0)
            self.assertEqual(res["steps"][0]["status"], "done")
            self.assertFalse(res["steps"][0]["scraped"])
            self.assertIn("降级保留STRM", res["steps"][0]["error"])
            self.assertTrue(storage.exists(dst))
            self.assertFalse(storage.exists(src))
            self.assertEqual(len(list(strm_root.rglob("*.strm"))), 1)
            ledger = {r["work_key"]: r for r in core_ledger.list_library_ledger(store)["items"]}
            self.assertIn("movie:201301", ledger)
            self.assertEqual(ledger["movie:201301"]["strm_status"], "present")

    def test_3_masked_path_with_asterisks_located_and_moved_by_file_id(self) -> None:
        # 复现 NAS 真实打码路径：按路径 get_item_strict 必返回 None，按 file_id 查 /open/folder/get_info 成功并正常移动重命名
        masked_src = "/刮削完电影/13【洪金宝】/1*******/八両金.mkv"
        target_dst = "/影视资源/电影/华语电影/八两金 (1989)/八两金 (1989).mkv"

        api_calls: list[tuple] = []
        moved_state = {"moved": False, "renamed_to": ""}

        class FakeU115Client:
            def get_item_strict(self, path_obj: Path):
                p = path_obj.as_posix()
                if "*" in p:
                    return None
                if p == "/影视资源/电影/华语电影/八两金 (1989)":
                    return SimpleNamespace(fileid="555001", type="dir", name="八两金 (1989)")
                if p == target_dst:
                    if moved_state["moved"] and moved_state["renamed_to"] == "八两金 (1989).mkv":
                        return SimpleNamespace(
                            fileid="99887766", type="file", name="八两金 (1989).mkv",
                            pickcode="pc_blj_real", size=4096,
                        )
                    return None
                return None

            def _request_api(self, method: str, endpoint: str, *args, **kwargs):
                api_calls.append((method, endpoint, kwargs))
                if endpoint == "/open/folder/get_info":
                    fid = (kwargs.get("params") or {}).get("file_id")
                    if fid == 99887766:
                        return {
                            "file_id": "99887766",
                            "file_name": "八両金.mkv",
                            "pick_code": "pc_blj_real",
                            "size_byte": 4096,
                            "file_category": "1",
                            "paths": [{"file_id": "0"}, {"file_id": "444001"}],
                        }
                    return None
                if endpoint == "/open/ufile/move":
                    data = kwargs.get("data") or {}
                    if data.get("file_ids") == 99887766 and data.get("to_cid") == 555001:
                        moved_state["moved"] = True
                        return {"state": True}
                    return {"state": False}
                return {"state": False}

            def rename(self, fileitem, new_name: str) -> bool:
                if str(getattr(fileitem, "fileid", "")) == "99887766":
                    moved_state["renamed_to"] = new_name
                    return True
                return False

        mp_storage = core_executor.MPStorageAdapter("u115")
        mp_storage._pace = lambda: None  # type: ignore[method-assign]
        mp_storage._client = FakeU115Client()

        self.assertTrue(mp_storage.exists(masked_src, file_id="99887766", pickcode="pc_blj_real"))
        out = mp_storage.move_and_rename(masked_src, target_dst, file_id="99887766", pickcode="pc_blj_real")
        self.assertEqual(out["path"], target_dst)
        self.assertEqual(out["fileid"], "99887766")
        self.assertEqual(out["pickcode"], "pc_blj_real")
        self.assertTrue(any(ep == "/open/folder/get_info" and (kw.get("params") or {}).get("file_id") == 99887766 for _, ep, kw in api_calls))

    def test_4_p5_audit_button_folded_into_more_menu_and_exec_cn_labels(self) -> None:
        lib_vue = (SRC / "CoreLibraryTab.vue").read_text(encoding="utf-8")
        self.assertIn("更多操作", lib_vue)
        self.assertIn("<v-menu", lib_vue)
        self.assertIn("检查纯杜比 P5 漏网", lib_vue)
        self.assertNotIn("检查纯杜比 P5 漏网\n        </v-btn>", lib_vue)

        exec_vue = (SRC / "CoreExecutionsTab.vue").read_text(encoding="utf-8")
        self.assertIn("目标已存在·已入库", exec_vue)
        self.assertIn("源已缺失·已剔除", exec_vue)

    def test_5_rate_limit_or_query_error_never_marks_source_missing_or_demotes(self) -> None:
        masked_src = "/刮削完电影/13【洪金宝】/1*******/八両金.mkv"
        normal_src = "/大包/Normal.2024.mkv"
        target_dst = "/影视资源/电影/华语电影/八两金 (1989)/八两金 (1989).mkv"

        class RateLimitClient:
            def __init__(self, mode: str = "raise"):
                self.mode = mode

            def get_item_strict(self, path_obj: Path):
                return None

            def _request_api(self, method: str, endpoint: str, *args, **kwargs):
                if self.mode == "raise":
                    raise RuntimeError("115 rate limit 403")
                if self.mode == "none":
                    return None
                return {"state": False, "code": 20004, "data": {}}

        # 1) _request_api 抛限流异常：打码路径与普通路径回退 file_id 均必须向上抛错，绝不返回 False
        st_raise = core_executor.MPStorageAdapter("u115")
        st_raise._pace = lambda: None  # type: ignore[method-assign]
        st_raise._client = RateLimitClient("raise")
        with self.assertRaises(RuntimeError):
            st_raise.exists(masked_src, file_id="123456")
        with self.assertRaises(RuntimeError):
            st_raise.exists(normal_src, file_id="123456")

        # 2) _request_api 返回 None（请求失败/状态未知）：同样抛错，绝不误判不存在
        st_none = core_executor.MPStorageAdapter("u115")
        st_none._pace = lambda: None  # type: ignore[method-assign]
        st_none._client = RateLimitClient("none")
        with self.assertRaises(RuntimeError):
            st_none.exists(masked_src, file_id="123456")

        # 3) _request_api 返回明确不存在业务码 20004 字典：返回 False（确认不存在）
        st_notfound = core_executor.MPStorageAdapter("u115")
        st_notfound._pace = lambda: None  # type: ignore[method-assign]
        st_notfound._client = RateLimitClient("not_found")
        self.assertFalse(st_notfound.exists(masked_src, file_id="123456"))

        # 4) 端到端 execute_core_tasks + enrich：限流异常绝不产生 source_missing，且待处理项不被剔除
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            strm_root = root / "strm"
            strm_root.mkdir()
            store = self._new_store(root)
            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                u115_package_roots=["/大包"],
                local_strm_root=str(strm_root),
                strm_helper_origin="http://127.0.0.1:3001",
                priority_rule_group="PT115",
                real_115_write_enabled=True,
            )
            adapter = core_mp_adapter.MPNativeAdapter()
            tasks = [
                {
                    "object_id": "oid_rl", "provider_id": "123456", "work_key": "movie:88801",
                    "media_type": "movie", "tmdb_id": "88801", "title": "八两金", "year": 1989,
                    "decision": "ADD", "name": "八両金.mkv",
                    "source_path": masked_src, "pickcode": "pcblj123456789", "sha1": "s_rl", "size": 4096,
                    "target": {"target_path": target_dst},
                }
            ]
            res = core_executor.execute_core_tasks(
                store, tasks, cfg, adapter, storage=st_raise, dry_run=False, now=1_760_000_000_000,
            )
            self.assertEqual(res["counts"]["source_missing"], 0)
            self.assertEqual(res["steps"][0]["status"], "rolled_back")
            self.assertIn("115 rate limit 403", res["steps"][0]["error"])

            enriched = core_executor.enrich_screening_with_executions(store, {"items": tasks, "summary": {}})
            self.assertEqual(enriched["items"][0]["decision"], "ADD")
            self.assertFalse(enriched["items"][0]["executed"])
            self.assertEqual(enriched["summary"]["add"], 1)


if __name__ == "__main__":
    unittest.main()
