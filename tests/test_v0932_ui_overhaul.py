"""v0.9.32 前端视觉重构（仿 P115StrmHelper 蓝白粉主题 + 固定弹窗尺寸）契约测试。"""
from __future__ import annotations

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"
VITE_CFG = ROOT / "plugins.v3" / "pt115orchestrator" / "vite.config.js"


class V0932UiOverhaulTests(unittest.TestCase):
    def test_fixed_modal_geometry_and_theme_tokens(self) -> None:
        css = (SRC / "workspace.css").read_text(encoding="utf-8")
        # 蓝白粉多主题与深色模式适配
        self.assertIn("--pt115-blue: #5bcffa;", css)
        self.assertIn("--pt115-pink: #f5abb9;", css)
        self.assertIn('[data-pt115-theme="dark"]', css)
        self.assertIn('[data-pt115-transparent="true"]', css)
        # 固定弹窗宽高与防抖动滚动槽位
        self.assertIn("width: min(1400px, 96vw);", css)
        self.assertIn("height: min(920px, 90dvh);", css)
        self.assertIn("min-height: min(920px, 90dvh);", css)
        self.assertIn("max-height: min(920px, 90dvh);", css)
        self.assertIn("scrollbar-gutter: stable;", css)
        # 固定高标题栏、页签栏、底部栏
        self.assertIn("height: 62px;", css)
        self.assertIn("height: 48px;", css)
        self.assertIn("height: 50px;", css)

    def test_page_and_config_shells_preserve_architecture(self) -> None:
        page = (SRC / "Page.vue").read_text(encoding="utf-8")
        self.assertIn("useThemeAdapter", page)
        self.assertIn("pt115-aurora", page)
        self.assertIn("pt115-main-tabs-bar", page)
        self.assertIn("pt115-window-footer", page)
        # 保留 5 主页签与筛选/执行分段
        for tab_val in ('value="library"', 'value="screening"', 'value="config"', 'value="pt_auto"', 'value="observe"'):
            self.assertIn(tab_val, page)
        self.assertIn("v-show=\"screeningSegment === 'screening'\"", page)

        core_cfg = (SRC / "CoreConfigTab.vue").read_text(encoding="utf-8")
        self.assertIn("pt115-config-split", core_cfg)
        self.assertIn("pt115-config-rail", core_cfg)
        self.assertIn("pt115-module-grid", core_cfg)
        self.assertIn("pt115-topology-flow", core_cfg)
        self.assertIn(':disabled="saving || !loaded"', core_cfg)
        self.assertIn("@click=\"saveConfig\"", core_cfg)
        self.assertIn("@click=\"importFromHelper\"", core_cfg)

        cfg = (SRC / "Config.vue").read_text(encoding="utf-8")
        self.assertIn("useThemeAdapter", cfg)
        self.assertIn("pt115-config-split", cfg)
        self.assertIn("pt115-window-footer", cfg)
        self.assertIn("emit('save'", cfg)
        self.assertIn("emit('close')", cfg)
        self.assertIn("emit('switch')", cfg)

    def test_federation_exposes_preserved(self) -> None:
        vite = VITE_CFG.read_text(encoding="utf-8")
        for expose in ("'./Page'", "'./Config'", "'./AppPageCloudIndex'", "'./AppPagePackages'"):
            self.assertIn(expose, vite)


if __name__ == "__main__":
    unittest.main()
