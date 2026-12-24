"""v0.9.35 / v0.9.36 契约测试：大包筛选页 KPI 唯一视图切换、留在原大包子类条件显示与一键回待处理。"""
from __future__ import annotations

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"


class V0935ScreeningViewsTests(unittest.TestCase):
    def test_screening_kpi_view_switch_subfilters_and_return_to_pending(self) -> None:
        text = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
        self.assertIn("PRIMARY_VIEW_FILTERS", text)
        self.assertIn("KEEP_SUB_FILTERS", text)
        self.assertIn("isKeepSubFilterVisible", text)
        # v0.9.36 去重：KPI 作为唯一视图切换，不再有重复的「视图：」按钮排与「当前视图：」行
        self.assertNotIn("pt115-view-bar", text)
        self.assertNotIn("pt115-list-header", text)
        self.assertNotIn("点击切换到", text)
        self.assertIn("pt115-kpi-compact", text)
        # 留在原大包子类筛选仍仅在全部或留在原大包视图显示
        self.assertIn("pt115-subfilter-bar", text)
        self.assertIn('v-if="showKeepSubFilters"', text)
        self.assertIn("留在原大包子类筛选：", text)
        # 执行栏仅在待处理/待新增/待洗版/全部视图显示执行按钮，并保留「回到待处理」入口
        self.assertIn("showExecuteActions", text)
        self.assertIn("回到待处理 ({{ pendingCount }})", text)
        self.assertIn("setView('PENDING')", text)
        # 保持 v0.9.34 分页与防 OOM 机制不回退
        self.assertIn("pagedDisplay.items", text)
        self.assertIn("pt115-list-pager", text)


if __name__ == "__main__":
    unittest.main()
