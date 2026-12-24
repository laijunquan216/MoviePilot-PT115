"""v0.9.51 回归测试：
1. 真实走 _default_cloud_lookup 回退路径（fake StorageChain、不 mock 限流器对象本身），
   断言调用真实的 core_executor.GLOBAL_115_RATE_LIMITER.pace() 不抛 AttributeError 且同季缓存命中；
2. 断言指向同一 DB 路径的多个 Store 实例共享同一把类级写锁。
"""
from __future__ import annotations

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest

from support import load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_executor = _PLUGIN.core_executor
pt_verifier = _PLUGIN.pt_verifier


class V0951CloudLookupAndStoreLockTests(unittest.TestCase):
    def test_default_cloud_lookup_uses_real_rate_limiter_pace_without_attribute_error(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "pt115.sqlite3")
            store.start()
            self.addCleanup(store.stop)

            cpath_e01 = "/影视资源/电视剧/西部世界 (2016)/Season 2/西部世界 - S02E01.mkv"
            cpath_e02 = "/影视资源/电视剧/西部世界 (2016)/Season 2/西部世界 - S02E02.mkv"
            parent_dir = "/影视资源/电视剧/西部世界 (2016)/Season 2"

            class FakeStorageChain:
                def get_file_item_strict(self, storage_id: str, path: Path):
                    raise RuntimeError("strict lookup transient error")

                def get_file_item(self, storage_id: str, path: Path):
                    if str(path) == parent_dir:
                        return SimpleNamespace(fileid="dir_s02", path=parent_dir, type="dir")
                    return None

                def list_files(self, parent_item, recursion: bool = False):
                    return [
                        SimpleNamespace(
                            name="西部世界 - S02E01.mkv",
                            path=cpath_e01,
                            fileid="fid_e01",
                            pickcode="pcS02E01",
                            size=2048,
                            sha1="aaa111",
                        ),
                        SimpleNamespace(
                            name="西部世界 - S02E02.mkv",
                            path=cpath_e02,
                            fileid="fid_e02",
                            pickcode="pcS02E02",
                            size=4096,
                            sha1="bbb222",
                        ),
                    ]

            # 注入 fake app.chain.storage.StorageChain，但不替换 GLOBAL_115_RATE_LIMITER 本身
            app_mod = ModuleType("app")
            chain_mod = ModuleType("app.chain")
            storage_mod = ModuleType("app.chain.storage")
            storage_mod.StorageChain = FakeStorageChain  # type: ignore[attr-defined]
            saved_mods = {
                k: sys.modules.get(k)
                for k in ("app", "app.chain", "app.chain.storage")
            }
            sys.modules["app"] = app_mod
            sys.modules["app.chain"] = chain_mod
            sys.modules["app.chain.storage"] = storage_mod

            def _restore_mods() -> None:
                for k, v in saved_mods.items():
                    if v is None:
                        sys.modules.pop(k, None)
                    else:
                        sys.modules[k] = v

            self.addCleanup(_restore_mods)

            limiter = core_executor.GLOBAL_115_RATE_LIMITER
            orig_min_interval = limiter._min_interval
            orig_pace = limiter.pace
            pace_calls: list[float | None] = []

            def spy_pace(min_interval: float | None = None) -> float:
                pace_calls.append(min_interval)
                return orig_pace(0.0)

            limiter._min_interval = 0.0
            limiter.reset()
            limiter.pace = spy_pace  # type: ignore[method-assign]

            def _restore_limiter() -> None:
                limiter.pace = orig_pace  # type: ignore[method-assign]
                limiter._min_interval = orig_min_interval
                limiter.reset()

            self.addCleanup(_restore_limiter)

            cloud_cache: dict = {}
            info_e01 = pt_verifier._default_cloud_lookup(
                store, cpath_e01, storage_id="115网盘", cloud_cache=cloud_cache,
            )
            self.assertIsNotNone(info_e01)
            assert info_e01 is not None
            self.assertTrue(info_e01["exists"])
            self.assertEqual(info_e01["pickcode"], "pcS02E01")
            self.assertEqual(info_e01["size"], 2048)
            # 1 次直查 + 1 次父目录 list_files，均走真实 GLOBAL_115_RATE_LIMITER.pace()
            self.assertEqual(len(pace_calls), 2)

            # 同季 S02E02 直接命中父目录缓存，0 次额外 pace() 调用
            info_e02 = pt_verifier._default_cloud_lookup(
                store, cpath_e02, storage_id="115网盘", cloud_cache=cloud_cache,
            )
            self.assertIsNotNone(info_e02)
            assert info_e02 is not None
            self.assertTrue(info_e02["exists"])
            self.assertEqual(info_e02["pickcode"], "pcS02E02")
            self.assertTrue(info_e02.get("_from_cache"))
            self.assertEqual(len(pace_calls), 2)

    def test_store_shares_class_level_write_lock_for_same_db_path(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = root / "same.sqlite3"
            p2 = root / "other.sqlite3"
            s1 = Store(p1)
            s2 = Store(p1)
            s3 = Store(p2)
            self.assertIs(s1._write_lock, s2._write_lock)
            self.assertIsNot(s1._write_lock, s3._write_lock)


if __name__ == "__main__":
    unittest.main()
