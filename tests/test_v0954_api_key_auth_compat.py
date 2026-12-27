"""v0.9.54 回归测试：
1. 插件接口鉴权兼容宿主 API_TOKEN（X-API-KEY / apikey / token）与管理员 Bearer JWT；
2. 清理记录 0 项空轮次不写库、list_cleanup_runs 过滤历史存量空记录。
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from support import load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
pt_cleanup = _PLUGIN.pt_cleanup


def _fake_request(*, headers: dict[str, str] | None = None, query_params: dict[str, str] | None = None):
    return SimpleNamespace(
        headers=headers or {},
        query_params=query_params or {},
    )


class V0954Batch7Tests(unittest.TestCase):
    def test_1_require_bearer_rejects_missing_credentials_with_401(self) -> None:
        with self.assertRaises(Exception) as ctx:
            _PLUGIN.require_bearer(_fake_request(), token=None)
        self.assertEqual(getattr(ctx.exception, "status_code", None), 401)

    def test_2_require_bearer_accepts_bearer_and_api_key_variants(self) -> None:
        self.assertIsNone(_PLUGIN.require_bearer(_fake_request(), token="jwt-token"))
        self.assertIsNone(_PLUGIN.require_bearer(_fake_request(headers={"X-API-KEY": "mp-api-token"}), token=None))
        self.assertIsNone(_PLUGIN.require_bearer(_fake_request(query_params={"apikey": "mp-api-token"}), token=None))
        self.assertIsNone(_PLUGIN.require_bearer(_fake_request(query_params={"token": "mp-api-token"}), token=None))

    def test_2b_cancel_and_execute_routes_share_standard_api_token_auth(self) -> None:
        """确认取消任务与执行启动路由均使用标准 require_bearer + superuser 鉴权（与其它接口一致，不放宽匿名访问）。"""
        instance = _PLUGIN.PT115Orchestrator()
        routes = {r["path"]: r for r in instance.get_api()}
        for path in ("/core/jobs/{job_id}/cancel", "/core/execute"):
            self.assertIn(path, routes)
            route = routes[path]
            self.assertEqual(route["auth"], "bear")
            self.assertFalse(route.get("allow_anonymous", False))
            self.assertIs(route["dependencies"][0].dependency, _PLUGIN.require_bearer)
            self.assertIs(route["dependencies"][1].dependency, _PLUGIN.get_current_active_superuser_async)

    def test_3_cleanup_zero_item_run_not_written_and_legacy_empty_rows_filtered(self) -> None:
        with TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "pt115.sqlite3")
            store.start()
            self.addCleanup(store.stop)

            # 1) 0 项空轮次执行不写入 pt_cleanup_runs
            res = pt_cleanup.execute_cleanup(store, phase="full", dry_run=True, now=1_760_000_000_000)
            self.assertTrue(res["skipped_empty_record"])
            with store.read() as db:
                raw_cnt = db.execute("SELECT COUNT(*) FROM pt_cleanup_runs").fetchone()[0]
            self.assertEqual(raw_cnt, 0)

            # 2) 历史存量既有空记录也有有效记录：list_cleanup_runs 仅返回非空记录
            with store.write() as db:
                db.execute(
                    """
                    INSERT INTO pt_cleanup_runs(
                        run_id, phase, mode, status, eligible_count, cleaned_count,
                        blocked_count, logical_bytes, freed_bytes, detail_json, created_at
                    ) VALUES
                        ('clean-empty-1', 'full', 'live', 'completed', 0, 0, 0, 0, 0, '[]', 1760000002000),
                        ('clean-real-1', 'full', 'live', 'completed', 3, 3, 0, 1024, 1024, '[{"title":"A"}]', 1760000001000)
                    """
                )
            listed = pt_cleanup.list_cleanup_runs(store, limit=30)
            self.assertEqual(listed["total"], 1)
            self.assertEqual(listed["items"][0]["run_id"], "clean-real-1")


if __name__ == "__main__":
    unittest.main()
