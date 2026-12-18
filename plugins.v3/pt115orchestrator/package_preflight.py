"""V0.4-P0 只读预检和内存模拟执行器。"""
from __future__ import annotations

from copy import deepcopy


def build(items: list[dict]) -> dict[str, dict]:
    """根据已脱敏模拟结果生成稳定、不可执行的预检计划。"""
    seen: set[str] = set()
    targets: dict[str, list[str]] = {}
    for row in items:
        oid = str(row.get("object_id", ""))
        target = row.get("target") or ""
        targets.setdefault(target, []).append(oid)
    result = {}
    for row in items:
        oid = str(row.get("object_id", "")); target = row.get("target") or ""
        conflicts = list(row.get("conflicts") or [])
        if not target:
            conflicts.append("empty_target")
        if target and not target.startswith("/影视资源/"):
            conflicts.append("target_out_of_scope")
        if target and len(targets.get(target, [])) > 1:
            conflicts.append("same_batch_target_conflict")
        if row.get("protected") or row.get("version_review"):
            conflicts.append("existing_library_or_version_protection")
        # 兼容封存报告中不同的正式库命中标记，命中即拒绝预检执行。
        if row.get("existing_library") or row.get("library_hit") or row.get("cross_library") in (True, "命中", "hit"):
            conflicts.append("existing_library_hit")
        # 三项授权门槛分别留痕，便于管理员判断恢复路径。
        if not row.get("realtime_source_verified", False):
            conflicts.append("realtime_source_unverified")
        if not row.get("target_authorized", False):
            conflicts.append("target_unauthorized")
        if not row.get("write_authorized", False):
            conflicts.append("write_unauthorized")
        if not row.get("actual_eligible", False):
            conflicts.append("actual_eligible_zero")
        # 真实源和目标均未授权，故永远禁止执行。
        conflicts = sorted(set(str(c) for c in conflicts))
        reason_labels = {
            "empty_target": "目标路径为空",
            "target_out_of_scope": "目标路径超出授权范围",
            "same_batch_target_conflict": "本批次目标路径冲突",
            "existing_library_or_version_protection": "已有库或版本保护",
            "existing_library_hit": "命中现有媒体库",
            "realtime_source_unverified": "缺失实时源核验",
            "target_unauthorized": "目标未授权",
            "write_unauthorized": "无写授权",
            "actual_eligible_zero": "执行资格为0",
        }
        reasons = [reason_labels[c] for c in conflicts if c in reason_labels]
        if not reasons:
            reasons.append("存在预检冲突")
        # 预检动作必须来自独立的版本建议，不能混入模拟整理动作。
        # 两者可能同名，也可能分别是 add/skip 与 keep/upgrade。
        advice = row.get("version_advice") or {}
        actual_eligible = bool(row.get("actual_eligible")) and not conflicts
        # 本函数只生成只读计划，即使实时核验通过也不会放行执行。
        execution_status = ("forbidden_actual_eligible_zero" if not actual_eligible
                            else "forbidden_readonly_preflight")
        conflict_reason = "、".join(reasons)
        result[oid] = {
            "action": advice.get("action") or "unknown", "target": target,
            "manual_review": bool(row.get("manual_review")) or bool(conflicts),
            "actual_eligible": int(actual_eligible), "allowed": False,
            "passed": False, "execution_status": execution_status,
            "conflict_reason": conflict_reason,
            "reason": "P0只读预检禁止执行：" + conflict_reason,
            "recovery": "保持源对象不变，修复冲突后重新预检并由授权流程复核",
            "conflicts": conflicts,
            "relation": advice.get("relation", "unknown"),
        }
        seen.add(oid)
    return result


class MemoryExecutor:
    """仅用于测试的幂等、有限重试和崩溃恢复模拟器。"""
    def __init__(self, checkpoint=None, retries=2):
        self.state = deepcopy(checkpoint or {"done": [], "failed": [], "log": [], "unknown": []})
        for key in ("done", "failed", "log", "unknown"):
            self.state.setdefault(key, [])
        self.retries = max(0, int(retries))

    @property
    def checkpoint(self):
        return deepcopy(self.state)

    def run(self, plan, apply):
        for key, item in plan.items():
            if (key in self.state["done"] or key in self.state["unknown"]
                    or item.get("conflicts") or not item.get("allowed")):
                continue
            for attempt in range(self.retries + 1):
                try:
                    apply(key, item); self.state["done"].append(key); self.state["log"].append((key, "done")); break
                except Exception:
                    if attempt >= self.retries:
                        self.state["failed"].append(key); self.state["log"].append((key, "failed"))
        return deepcopy(self.state)

    def rollback(self, plan, revert):
        """按成功逆序回滚，冲突或未知状态一律保留并记录。"""
        for key in reversed(list(self.state["done"])):
            item = plan.get(key, {})
            if item.get("conflicts") or item.get("unknown"):
                self.state["unknown"].append(key)
                self.state["log"].append((key, "rollback_unknown"))
                continue
            try:
                revert(key, item)
                self.state["log"].append((key, "rolled_back"))
            except Exception:
                self.state["unknown"].append(key)
                self.state["log"].append((key, "rollback_failed"))
        self.state["done"] = []
        return deepcopy(self.state)

    def reconcile(self, completed):
        completed = set(completed)
        self.state["done"] = sorted(set(self.state["done"]) & completed)
        self.state["unknown"] = sorted(set(self.state["unknown"]) - completed)
        return deepcopy(self.state)
