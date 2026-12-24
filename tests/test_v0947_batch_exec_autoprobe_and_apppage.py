"""v0.9.47 回归测试：大包分批执行防 413、扫描后自动安全探测开关、AppPagePackages 复用完整 5 页签可滚动工作台。"""
from __future__ import annotations

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"


class V0947BatchExecAndAppPageTests(unittest.TestCase):
    def test_1_screening_tab_uses_chunked_batch_execute_and_auto_probe_switch(self) -> None:
        text = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
        self.assertIn("chunkExecuteTasks", text)
        self.assertIn("EXECUTE_BATCH_SIZE", text)
        self.assertIn("execBatchProgress", text)
        self.assertIn("autoProbeAfterScreen", text)
        self.assertIn("扫描后自动安全探测", text)

    def test_2_app_page_packages_delegates_to_full_five_tab_scrollable_page(self) -> None:
        pkg_text = (SRC / "Packages.vue").read_text(encoding="utf-8")
        self.assertIn("import Page from './Page.vue'", pkg_text)
        self.assertIn("<Page :api=\"api\" :plugin-id=\"pluginId\" />", pkg_text)
        # Page.vue 内含完整 5 页签与可滚动内容区 .pt115-tab-scroll
        page_text = (SRC / "Page.vue").read_text(encoding="utf-8")
        self.assertIn("pt115-tab-scroll", page_text)
        for tab_key in ("library", "screening", "config", "pt_auto", "observe"):
            self.assertIn(f'value="{tab_key}"', page_text)


if __name__ == "__main__":
    unittest.main()
