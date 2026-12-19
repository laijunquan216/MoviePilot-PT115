import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin

plugin, _ = load_plugin()
gate_mod = plugin.package_execution_gate
ExecutionGrant = gate_mod.ExecutionGrant


def approved_item(oid: int, target: str, *, action: str = "add", review_status: str = "approved",
                  realtime: bool = True, conflicts=None) -> dict:
    return {
        "object_id": oid,
        "target": target,
        "version_advice": {"action": action},
        "review_status": review_status,
        "realtime_source_verified": realtime,
        "conflicts": list(conflicts or []),
        "preflight": {"conflicts": ["write_unauthorized", "actual_eligible_zero"]},
    }


class V05ExecutionGateTests(unittest.TestCase):
    def test_all_gates_pass_only_for_dry_run_and_never_enable_real_writes_or_echo_token(self):
        secret_token = "fixture-scoped-token-9876543210"
        grant = ExecutionGrant(
            root_proof_verified=True,
            root_proof_expires_at=5000,
            allowed_target_prefixes=("/PT115测试/媒体库/",),
            explicit_write_token=secret_token,
            max_batch_size=10,
            dry_run_only=True,
        )
        items = [
            approved_item(1, "/PT115测试/媒体库/电影/A (2024)/A (2024).mkv", action="add"),
            approved_item(2, "/PT115测试/媒体库/电视剧/B (2024)/Season 1/B - S01E01.mkv", action="episode"),
        ]
        with TemporaryDirectory() as directory:
            store = plugin.Store(Path(directory) / "pt115.sqlite3")
            store.start()
            try:
                result = gate_mod.simulate_gated_execution(store, "v05-gate-1", items, grant, now=1000)
                self.assertEqual(result["real_115_writes"], 0)
                self.assertTrue(result["dry_run_only"])
                self.assertFalse(result["gate"]["real_write_allowed"])
                self.assertTrue(result["gate"]["batch_passed"])
                self.assertEqual(result["simulated_applied"], ["1", "2"])
                self.assertEqual(result["checkpoint"]["done"], ["1", "2"])
                # 令牌绝不出现在序列化输出中
                self.assertNotIn(secret_token, json.dumps(result, ensure_ascii=False))
            finally:
                store.stop()

    def test_each_gate_blocks_when_precondition_missing_or_real_write_requested(self):
        # 1. 硬开关阻止非 dry-run 真实写入请求
        real_grant = ExecutionGrant(
            root_proof_verified=True,
            root_proof_expires_at=5000,
            allowed_target_prefixes=("/PT115测试/媒体库/",),
            explicit_write_token="fixture-scoped-token-9876543210",
            dry_run_only=False,
        )
        res_real = gate_mod.evaluate_batch_gate(
            [approved_item(1, "/PT115测试/媒体库/电影/A (2024)/A (2024).mkv")],
            real_grant,
            now=1000,
        )
        self.assertFalse(res_real["batch_passed"])
        self.assertFalse(res_real["real_write_allowed"])
        self.assertEqual(res_real["real_115_writes"], 0)
        self.assertIn("real_write_hard_disabled", res_real["items"][0]["blockers"])

        # 2. RootProof 过期、无令牌、未人工核对、目标越界、动作非法、批内冲突与超批限
        bad_grant = ExecutionGrant(
            root_proof_verified=True,
            root_proof_expires_at=999,
            allowed_target_prefixes=("/PT115测试/媒体库/",),
            explicit_write_token="short",
            max_batch_size=1,
            dry_run_only=True,
        )
        items = [
            approved_item(1, "/other/A.mkv", action="skip", review_status="pending", realtime=False),
            approved_item(2, "/other/A.mkv", action="add", review_status="approved", realtime=True),
        ]
        res_bad = gate_mod.evaluate_batch_gate(items, bad_grant, now=1000)
        self.assertFalse(res_bad["batch_passed"])
        self.assertEqual(res_bad["passed_count"], 0)
        b0 = set(res_bad["items"][0]["blockers"])
        self.assertTrue({
            "root_proof_missing_or_expired",
            "realtime_source_unverified",
            "target_not_in_allowlist",
            "manual_review_not_approved",
            "preflight_or_action_blocked",
            "explicit_write_token_missing",
            "batch_limit_exceeded",
            "same_batch_target_conflict",
        } <= b0)
