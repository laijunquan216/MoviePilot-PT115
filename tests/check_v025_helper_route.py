"""只抽取固定版助手的两个路由函数，所有外部动作由内存计数替身接收。"""
import ast
import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
import subprocess
import unittest
from unittest.mock import AsyncMock, Mock
from pathlib import Path

REF = Path(__file__).resolve().parents[2] / "references/DDSRem-Plugins"
REV = "8cc178621d4be638e46f9b78d574ec9fbf0bd3a7"
FILE = "plugins.v3/p115strmhelper/helper/r302/__init__.py"


class RouteReview(unittest.TestCase):
    def test_branch_only(self):
        src = subprocess.check_output(["git", "-C", str(REF), "show", f"{REV}:{FILE}"])
        functions = {n.name: n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.AsyncFunctionDef)}
        for name in ("get_downurl_open", "get_downurl_cookie"):
            node = functions[name]
            node.returns = None
            for enabled, count, hit, expected in (
                (False, 1, False, 0), (True, 0, False, 0),
                (True, 1, True, 0), (True, 1, False, 1)
            ):
                with self.subTest(route=name, enabled=enabled, count=count, hit=hit):
                    # 复制入口前即截断。缓存命中也在返回前截断。
                    class Stop(Exception):
                        pass
                    client = SimpleNamespace(
                        _acquire_downurl_lock=lambda *args: nullcontext(),
                        get_pickcode_for_copy=AsyncMock(side_effect=Stop),
                        u115openhelper=Mock(), _request_http=AsyncMock(side_effect=Stop))
                    env = dict(rsa_encrypt=lambda _: b"fixture", configer=SimpleNamespace(get_config=lambda key: enabled),
                               r302cacher=SimpleNamespace(get=AsyncMock(return_value="fixture" if hit else None),
                                                        count_by_pick_code=AsyncMock(return_value=count)),
                               logger=Mock(), Url=SimpleNamespace(of=Mock(side_effect=Stop)),
                               unquote=lambda x: x, urlsplit=lambda x: SimpleNamespace(path="fixture"),
                               _COPY_DOWNLOAD_RETRY_DELAYS=(), to_thread=AsyncMock(side_effect=Stop))
                    exec(compile(ast.Module(body=[node], type_ignores=[]), FILE, "exec"), env)
                    with self.assertRaises(Stop):
                        asyncio.run(env[name](client, "mock", "fixture"))
                    self.assertEqual(client.get_pickcode_for_copy.await_count, expected)


if __name__ == "__main__":
    unittest.main()
