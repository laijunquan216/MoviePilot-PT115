"""v0.9.35 契约测试：大包筛选页主视图切换栏、留在原大包子类条件显示与一键回待处理。"""
from __future__ import annotations

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"


class V0935ScreeningViewsTests(unittest.TestCase):
    def test_screening_view_bar_subfilters_and_list_header(self) -> None:
        text = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
        self.assertIn("PRIMARY_VIEW_FILTERS", text)
        self.assertIn("KEEP_SUB_FILTERS", text)
        self.assertIn("isKeepSubFilterVisible", text)
        self.assertIn("resolveViewLabel", text)
        # 明确标注 KPI 可点击筛选
        self.assertIn("pt115-kpi-hint", text)
        self.assertIn("点击筛选", text)
        # 明确主视图切换栏与留在原大包子类筛选栏
        self.assertIn("pt115-view-bar", text)
        self.assertIn("pt115-subfilter-bar", text)
        self.assertIn('v-if="showKeepSubFilters"', text)
        self.assertIn("留在原大包子类筛选：", text)
        # 列表头显示当前视图与一键回待处理入口
        self.assertIn("pt115-list-header", text)
        self.assertIn("当前视图：{{ currentViewLabel }}", text)
        self.assertIn("回到待处理 ({{ pendingCount }})", text)
        self.assertIn("setView('PENDING')", text)
        # 保持 v0.9.34 分页与防 OOM 机制不回退
        self.assertIn("pagedDisplay.items", text)
        self.assertIn("pt115-list-pager", text)


if __name__ == "__main__":
    unittest.main()
