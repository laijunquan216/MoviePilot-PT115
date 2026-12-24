"""v0.9.34 契约测试：大包筛选页防 OOM 分页、折叠懒渲染、轮询防重绘与大列表分页上限。"""
from __future__ import annotations

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"


class V0934ScreeningPerfTests(unittest.TestCase):
    def test_screening_tab_uses_lazy_pagination_and_shallow_ref(self) -> None:
        text = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
        # 绝不再用 v-show 隐藏折叠组全量挂载上万张卡片
        self.assertNotIn('v-show="!section.grouped', text)
        self.assertIn("shallowRef(null)", text)
        self.assertIn("flattenDisplayRows", text)
        self.assertIn("paginateRows", text)
        self.assertIn("screeningResultSignature", text)
        self.assertIn("pagedDisplay.items", text)
        self.assertIn("pt115-list-pager", text)
        self.assertIn("selectedIdSet", text)

    def test_cleanup_and_executions_tabs_bounded_by_pagination(self) -> None:
        cleanup = (SRC / "PtCleanupTab.vue").read_text(encoding="utf-8")
        self.assertIn("paginateRows", cleanup)
        self.assertIn("pagedEligible.items", cleanup)
        self.assertIn("pagedBlocked.items", cleanup)
        self.assertIn("pagedRuns.items", cleanup)

        execs = (SRC / "CoreExecutionsTab.vue").read_text(encoding="utf-8")
        self.assertIn("paginateRows", execs)
        self.assertIn("pagedRuns.items", execs)
        self.assertIn("pagedStepsFor(run).items", execs)


if __name__ == "__main__":
    unittest.main()
