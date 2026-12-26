"""v0.9.68 第十四批回归测试：
1. core_jobs.get_latest_job 优先返回 status='running' 的活跃执行任务，刷新页面必可恢复进度与取消入口；
2. CoreScreeningTab.vue 执行横幅严格受 isExecRunning (executing && execJob?.status === 'running') 控制，
   启动新任务前清空旧 execJob、轮询带序列号与瞬时容错、onMounted 并行立即恢复 restoreLatestExecJob；
3. Page.vue 切回筛选分段时同步恢复后台执行进度。
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import ROOT, load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_jobs = _PLUGIN.core_jobs

SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"


class V0968Batch14ExecBannerAndRestoreTests(unittest.TestCase):
    def test_1_get_latest_job_prioritizes_running_job_for_refresh_restore(self) -> None:
        with TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "pt115.db")
            store.start()
            self.addCleanup(store.stop)

            running_job = core_jobs.create_job(store, "core_execute", now=1_760_000_000_000)
            newer_done = core_jobs.create_job(store, "core_execute", now=1_760_000_010_000)
            core_jobs.finish_job(
                store,
                newer_done["job_id"],
                status="done",
                phase="done",
                progress={"processed_files": 10, "total_files": 10},
                result={"counts": {"done": 10}},
                now=1_760_000_020_000,
            )

            latest = core_jobs.get_latest_job(store, kind="core_execute")
            self.assertIsNotNone(latest)
            assert latest is not None
            self.assertEqual(latest["job_id"], running_job["job_id"])
            self.assertEqual(latest["status"], "running")

            # 运行中任务完成后，返回最新终态任务
            core_jobs.finish_job(
                store,
                running_job["job_id"],
                status="done",
                phase="done",
                progress={"processed_files": 173, "total_files": 173},
                result={"counts": {"done": 173}},
                now=1_760_000_030_000,
            )
            after_done = core_jobs.get_latest_job(store, kind="core_execute")
            self.assertIsNotNone(after_done)
            assert after_done is not None
            self.assertEqual(after_done["status"], "done")

    def test_2_frontend_exec_banner_cleanup_and_parallel_restore_contracts(self) -> None:
        scr_vue = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
        self.assertIn("const isExecRunning = computed(() => Boolean(executing.value && execJob.value && execJob.value.status === 'running'))", scr_vue)
        self.assertIn('<v-card v-if="isExecRunning"', scr_vue)
        self.assertIn("execJob.value = null", scr_vue)
        self.assertIn("execPollSeq", scr_vue)
        self.assertIn("execPollFailures < 5", scr_vue)
        self.assertIn("Promise.allSettled([", scr_vue)
        self.assertIn("defineExpose({ restoreLatestExecJob })", scr_vue)

        page_vue = (SRC / "Page.vue").read_text(encoding="utf-8")
        self.assertIn("screeningRef.value?.restoreLatestExecJob?.()", page_vue)


if __name__ == "__main__":
    unittest.main()
