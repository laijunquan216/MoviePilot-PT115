"""V0.5 受控写入多重门禁离线框架（默认硬关闭，真实 115 写入恒为 0）。

本模块仅提供离线门禁校验与纯内存 Dry-Run 模拟执行，不接触任何 115 写入接口。
任何真实写入能力均须在实装验收后通过独立版本和显式人工授权另行开启。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Final

from .package_preflight import PersistentExecutor

# V0.4.x / V0.5 离线框架硬开关：禁止任何真实 115 写入。
REAL_115_WRITE_ENABLED: Final[bool] = False
ALLOWED_EXECUTION_ACTIONS: Final[frozenset[str]] = frozenset({"add", "episode", "upgrade"})
MAX_BATCH_HARD_CAP: Final[int] = 50


@dataclass(frozen=True)
class ExecutionGrant:
    """受控执行门禁授权上下文。写令牌仅在内存核验，绝不回显或落盘。"""

    root_proof_verified: bool
    root_proof_expires_at: int
    allowed_target_prefixes: tuple[str, ...]
    explicit_write_token: str | None = field(default=None, repr=False)
    max_batch_size: int = 20
    dry_run_only: bool = True


def evaluate_item_gate(item: dict, grant: ExecutionGrant, *, now: int) -> dict:
    """逐项核验 V0.5 受控写入全部前置门禁，任一条件缺失即阻断。"""
    blockers: list[str] = []
    if not grant.dry_run_only and not REAL_115_WRITE_ENABLED:
        blockers.append("real_write_hard_disabled")
    if not grant.root_proof_verified or int(grant.root_proof_expires_at) <= int(now):
        blockers.append("root_proof_missing_or_expired")
    if not item.get("realtime_source_verified", False):
        blockers.append("realtime_source_unverified")

    target = str(item.get("target") or "").strip()
    prefixes = tuple(str(p) for p in grant.allowed_target_prefixes if p)
    if not target or not prefixes or not any(target.startswith(prefix) for prefix in prefixes):
        blockers.append("target_not_in_allowlist")

    if item.get("review_status") != "approved":
        blockers.append("manual_review_not_approved")

    advice = item.get("version_advice") or {}
    action = str(advice.get("action") or "unknown")
    item_conflicts = list(item.get("conflicts") or [])
    pf_conflicts = list((item.get("preflight") or {}).get("conflicts") or [])
    # 在门禁评估阶段排除纯只读默认标记，仅检查实质业务冲突与动作白名单。
    substantive_conflicts = [
        c for c in set(item_conflicts + pf_conflicts)
        if c not in {"write_unauthorized", "actual_eligible_zero", "target_unauthorized", "realtime_source_unverified"}
    ]
    if substantive_conflicts or action not in ALLOWED_EXECUTION_ACTIONS:
        blockers.append("preflight_or_action_blocked")

    token = grant.explicit_write_token
    if not isinstance(token, str) or len(token.strip()) < 16:
        blockers.append("explicit_write_token_missing")

    blockers = sorted(set(blockers))
    dry_run_allowed = bool(grant.dry_run_only and not blockers)
    return {
        "object_id": str(item.get("object_id", "")),
        "action": action,
        "target": target,
        "dry_run_allowed": dry_run_allowed,
        "real_write_allowed": False,
        "blockers": blockers,
    }


def evaluate_batch_gate(items: list[dict], grant: ExecutionGrant, *, now: int) -> dict:
    """整批核验单批上限、批内目标冲突及逐项门禁，恒定保持 real_115_writes=0。"""
    cap = min(max(1, int(grant.max_batch_size)), MAX_BATCH_HARD_CAP)
    batch_exceeded = len(items) > cap
    target_counts = Counter(str(row.get("target") or "").strip() for row in items if str(row.get("target") or "").strip())

    results: list[dict] = []
    for row in items:
        decision = evaluate_item_gate(row, grant, now=now)
        blockers = list(decision["blockers"])
        if batch_exceeded:
            blockers.append("batch_limit_exceeded")
        if decision["target"] and target_counts[decision["target"]] > 1:
            blockers.append("same_batch_target_conflict")
        blockers = sorted(set(blockers))
        decision["blockers"] = blockers
        decision["dry_run_allowed"] = bool(grant.dry_run_only and not blockers)
        decision["real_write_allowed"] = False
        results.append(decision)

    passed_count = sum(1 for row in results if row["dry_run_allowed"])
    blocked_count = len(results) - passed_count
    return {
        "schema": "v05-execution-gate:v1",
        "real_write_hard_enabled": REAL_115_WRITE_ENABLED,
        "real_115_writes": 0,
        "real_write_allowed": False,
        "dry_run_only": True,
        "batch_limit": cap,
        "batch_passed": bool(results) and blocked_count == 0,
        "passed_count": passed_count,
        "blocked_count": blocked_count,
        "items": results,
    }


def simulate_gated_execution(
    store,
    plan_id: str,
    items: list[dict],
    grant: ExecutionGrant,
    *,
    now: int,
) -> dict:
    """按门禁结果运行纯内存 Dry-Run 模拟并持久化 SQLite 检查点，严禁任何真实 115 写入。"""
    gate = evaluate_batch_gate(items, grant, now=now)
    sim_plan = {
        row["object_id"]: {
            "allowed": row["dry_run_allowed"],
            "conflicts": list(row["blockers"]),
        }
        for row in gate["items"]
    }
    executor = PersistentExecutor(store, plan_id, retries=0, now_fn=lambda: int(now))
    applied: list[str] = []
    state = executor.run(sim_plan, lambda key, _item: applied.append(key))
    return {
        "plan_id": plan_id,
        "real_115_writes": 0,
        "dry_run_only": True,
        "gate": gate,
        "simulated_applied": applied,
        "checkpoint": state,
    }
