"""V0.4-P0 只读预检和内存模拟执行器。"""
from __future__ import annotations

from copy import deepcopy
import json
import re
from time import time


REASON_LABELS = {
    "empty_target": "目标路径为空",
    "target_out_of_scope": "目标路径超出授权范围",
    "same_batch_target_conflict": "本批次目标路径冲突",
    "existing_library_or_version_protection": "已有库或版本保护",
    "existing_library_hit": "命中现有媒体库",
    "exact_duplicate": "命中完全重复对象",
    "suspected_duplicate": "疑似重复待核",
    "version_coexist_review": "多版本共存待人工复核",
    "version_review_required": "版本决策待人工复核",
    "identity_unconfirmed": "作品身份待确认",
    "ignored_metadata": "默认忽略旧元数据附件",
    "attachment_followup": "外挂附件随正片核验",
    "size_conflict": "同SHA1文件大小冲突",
    "realtime_source_unverified": "缺失实时源核验",
    "target_unauthorized": "目标未授权",
    "write_unauthorized": "无写授权",
    "actual_eligible_zero": "执行资格为0",
}


def build(items: list[dict], *, allowed_prefixes: tuple[str, ...] = ("/影视资源/",)) -> dict[str, dict]:
    """根据已脱敏模拟结果生成稳定、不可执行的预检计划。"""
    prefixes = tuple(str(p) for p in allowed_prefixes if p)
    seen: set[str] = set()
    targets: dict[str, list[str]] = {}
    for row in items:
        oid = str(row.get("object_id", ""))
        target = row.get("target") or ""
        targets.setdefault(target, []).append(oid)
    result = {}
    for row in items:
        oid = str(row.get("object_id", "")); target = row.get("target") or ""
        advice = row.get("version_advice") or {}
        advice_action = advice.get("action") or "unknown"
        conflicts = list(row.get("conflicts") or [])
        if not target:
            conflicts.append("empty_target")
        if target and prefixes and not any(target.startswith(prefix) for prefix in prefixes):
            conflicts.append("target_out_of_scope")
        if target and len(targets.get(target, [])) > 1:
            conflicts.append("same_batch_target_conflict")
        if row.get("protected") or row.get("version_review"):
            conflicts.append("existing_library_or_version_protection")
        # 兼容封存报告中不同的正式库命中标记，命中即拒绝预检执行。
        if row.get("existing_library") or row.get("library_hit") or row.get("cross_library") in (True, "命中", "hit"):
            conflicts.append("existing_library_hit")
        if row.get("identity_confirmed") is False:
            conflicts.append("identity_unconfirmed")
        if advice_action == "skip" and advice.get("relation") != "忽略旧元数据":
            conflicts.append("exact_duplicate")
        elif advice_action == "coexist":
            conflicts.append("version_coexist_review")
        elif advice_action == "review":
            conflicts.append("version_review_required")
        if row.get("suspected_duplicate") or advice.get("relation") == "疑似相同":
            conflicts.append("suspected_duplicate")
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
        conflicts = sorted(set(str(c) for c in conflicts if str(c).strip()))
        reasons = list(dict.fromkeys(REASON_LABELS.get(c, c) for c in conflicts))
        # 预检动作必须来自独立的版本建议，不能混入模拟整理动作。
        # 两者可能同名，也可能分别是 add/skip 与 keep/upgrade。
        actual_eligible = bool(row.get("actual_eligible")) and not conflicts
        # 本函数只生成只读计划，即使实时核验通过也不会放行执行。
        execution_status = ("forbidden_actual_eligible_zero" if not actual_eligible
                            else "forbidden_readonly_preflight")
        conflict_reason = "、".join(reasons)
        reason = ("P0只读预检禁止执行：" + conflict_reason if conflict_reason
                  else "P0只读预检禁止执行：仅生成只读计划")
        manual_review = (
            bool(row.get("manual_review"))
            or bool(advice.get("manual_review"))
            or advice_action in ("review", "coexist", "upgrade")
            or bool(conflicts)
        )
        result[oid] = {
            "action": advice_action, "target": target,
            "manual_review": manual_review,
            "actual_eligible": int(actual_eligible), "allowed": False,
            "passed": False, "execution_status": execution_status,
            "conflict_reason": conflict_reason,
            "reason": reason,
            "recovery": "保持源对象不变，修复冲突后重新预检并由授权流程复核",
            "conflicts": conflicts,
            "relation": advice.get("relation", "unknown"),
        }
        seen.add(oid)
    return result


def summarize(plan: dict[str, dict]) -> dict:
    """按逐项预检结果汇总可审计统计，确保禁止执行门禁可核对。"""
    actions: dict[str, int] = {}
    statuses: dict[str, int] = {}
    conflict_counts: dict[str, int] = {}
    for item in plan.values():
        action = str(item.get("action") or "unknown")
        actions[action] = actions.get(action, 0) + 1
        status = str(item.get("execution_status") or "unknown")
        statuses[status] = statuses.get(status, 0) + 1
        for conflict in item.get("conflicts") or ():
            conflict_counts[conflict] = conflict_counts.get(conflict, 0) + 1
    return {
        "total": len(plan),
        "allowed": sum(1 for item in plan.values() if item.get("allowed")),
        "passed": sum(1 for item in plan.values() if item.get("passed")),
        "manual_review": sum(1 for item in plan.values() if item.get("manual_review")),
        "actual_eligible": sum(int(bool(item.get("actual_eligible"))) for item in plan.values()),
        "execution_forbidden": sum(1 for item in plan.values() if not item.get("allowed")),
        "actions": dict(sorted(actions.items())),
        "execution_statuses": dict(sorted(statuses.items())),
        "conflict_counts": dict(sorted(conflict_counts.items())),
    }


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


_CHECKPOINT_DDL = """
CREATE TABLE IF NOT EXISTS pkg_plan_checkpoints (
    plan_id TEXT PRIMARY KEY,
    state_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL
)
"""


def _default_checkpoint() -> dict:
    return {"done": [], "failed": [], "log": [], "unknown": []}


def load_plan_checkpoint(store, plan_id: str) -> dict:
    """从插件 SQLite 持久化表回读计划检查点，重启后可精确恢复。"""
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise ValueError("无效的计划标识")
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pkg_plan_checkpoints'"
        ).fetchone()
        if not exists:
            return _default_checkpoint()
        row = db.execute(
            "SELECT state_json FROM pkg_plan_checkpoints WHERE plan_id=?",
            (plan_id,),
        ).fetchone()
    if row is None:
        return _default_checkpoint()
    loaded = json.loads(row[0])
    state = _default_checkpoint()
    for key in ("done", "failed", "log", "unknown"):
        if isinstance(loaded.get(key), list):
            state[key] = loaded[key]
    return state


def save_plan_checkpoint(store, plan_id: str, state: dict, now: int | None = None) -> None:
    """在单次 SQLite 事务内原子持久化计划检查点。"""
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise ValueError("无效的计划标识")
    stamp = int(time() * 1000) if now is None else int(now)
    normalized = {
        key: list(state.get(key) or [])
        for key in ("done", "failed", "log", "unknown")
    }
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    with store.write() as db:
        db.execute(_CHECKPOINT_DDL)
        db.execute(
            """
            INSERT INTO pkg_plan_checkpoints(plan_id, state_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(plan_id) DO UPDATE SET
              state_json=excluded.state_json,
              updated_at=excluded.updated_at
            """,
            (plan_id, payload, stamp),
        )


class PersistentExecutor(MemoryExecutor):
    """基于 SQLite 事务检查点的可恢复、可逆序回滚执行模拟器（严守 allowed 门禁）。"""

    def __init__(self, store, plan_id: str, *, retries: int = 2, now_fn=None):
        self.store = store
        self.plan_id = plan_id
        self.now_fn = now_fn or (lambda: int(time() * 1000))
        super().__init__(checkpoint=load_plan_checkpoint(store, plan_id), retries=retries)

    def _persist(self) -> None:
        save_plan_checkpoint(self.store, self.plan_id, self.state, now=self.now_fn())

    def run(self, plan, apply):
        for key, item in plan.items():
            if (key in self.state["done"] or key in self.state["unknown"]
                    or item.get("conflicts") or not item.get("allowed")):
                continue
            for attempt in range(self.retries + 1):
                try:
                    apply(key, item)
                    self.state["done"].append(key)
                    self.state["log"].append([key, "done"])
                    self._persist()
                    break
                except Exception:
                    if attempt >= self.retries:
                        self.state["failed"].append(key)
                        self.state["log"].append([key, "failed"])
                        self._persist()
        return deepcopy(self.state)

    def rollback(self, plan, revert):
        """按成功逆序回滚并原子落盘，冲突或失败项记入 unknown 防止误删。"""
        for key in reversed(list(self.state["done"])):
            item = plan.get(key, {})
            if item.get("conflicts") or item.get("unknown"):
                self.state["unknown"].append(key)
                self.state["log"].append([key, "rollback_unknown"])
                self._persist()
                continue
            try:
                revert(key, item)
                self.state["log"].append([key, "rolled_back"])
            except Exception:
                self.state["unknown"].append(key)
                self.state["log"].append([key, "rollback_failed"])
            self._persist()
        self.state["done"] = []
        self._persist()
        return deepcopy(self.state)

    def reconcile(self, completed):
        result = super().reconcile(completed)
        self._persist()
        return result


_PLAN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DRY_RUN_MODES = ("run", "rollback", "reconcile")


def list_plan_checkpoints(store, *, limit: int = 50) -> list[dict]:
    """只读列出 SQLite 中已持久化的模拟检查点，便于前端查看断点与回滚预览。"""
    if not 1 <= int(limit) <= 200:
        raise ValueError("limit 必须在 1 到 200 之间")
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pkg_plan_checkpoints'"
        ).fetchone()
        if not exists:
            return []
        rows = db.execute(
            "SELECT plan_id, state_json, updated_at FROM pkg_plan_checkpoints ORDER BY updated_at DESC, plan_id ASC LIMIT ?",
            (int(limit),),
        ).fetchall()
    result = []
    for row in rows:
        loaded = json.loads(row["state_json"])
        done = list(loaded.get("done") or [])
        failed = list(loaded.get("failed") or [])
        unknown = list(loaded.get("unknown") or [])
        log = list(loaded.get("log") or [])
        result.append({
            "plan_id": row["plan_id"],
            "updated_at": row["updated_at"],
            "done": done,
            "failed": failed,
            "unknown": unknown,
            "log": log[-50:],
            "rollback_preview": list(reversed(done)),
            "counts": {
                "done": len(done),
                "failed": len(failed),
                "unknown": len(unknown),
                "log": len(log),
            },
        })
    return result


def run_dry_run_simulation(
    store,
    plan_id: str,
    item_ids: list[str | int],
    *,
    mode: str = "run",
    fail_ids: list[str | int] | tuple[str | int, ...] = (),
    unknown_ids: list[str | int] | tuple[str | int, ...] = (),
    now: int | None = None,
) -> dict:
    """在内存模拟目标上执行 Dry-Run / 逆序回滚 / 对账，仅持久化本地 SQLite 检查点，真实 115 写入恒为 0。"""
    pid = str(plan_id or "").strip()
    if not _PLAN_ID_RE.fullmatch(pid):
        raise ValueError("无效的模拟计划标识")
    if mode not in DRY_RUN_MODES:
        raise ValueError("模拟模式必须为 run、rollback 或 reconcile")
    if not isinstance(item_ids, list) or not 1 <= len(item_ids) <= 100:
        raise ValueError("模拟条目列表长度须在 1 到 100 之间")
    normalized_ids = []
    for raw in item_ids:
        text = str(raw).strip()
        if not text or len(text) > 64:
            raise ValueError("模拟条目 ID 无效")
        if text not in normalized_ids:
            normalized_ids.append(text)
    fail_set = {str(x).strip() for x in fail_ids}
    unknown_set = {str(x).strip() for x in unknown_ids}

    sim_plan = {
        key: {
            "allowed": True,
            "conflicts": [],
            "unknown": key in unknown_set,
        }
        for key in normalized_ids
    }
    executor = PersistentExecutor(
        store,
        pid,
        retries=0,
        now_fn=(lambda: int(now)) if now is not None else None,
    )
    events: list[tuple[str, str]] = []
    if mode == "run":
        def sim_apply(key, _item):
            if key in fail_set:
                raise RuntimeError("dry_run_simulated_failure")
            events.append((key, "simulated_apply"))
        state = executor.run(sim_plan, sim_apply)
    elif mode == "rollback":
        def sim_revert(key, _item):
            if key in fail_set:
                raise RuntimeError("dry_run_simulated_rollback_failure")
            events.append((key, "simulated_revert"))
        state = executor.rollback(sim_plan, sim_revert)
    else:
        state = executor.reconcile(set(normalized_ids))
        events.append((pid, "reconciled"))

    return {
        "plan_id": pid,
        "mode": mode,
        "dry_run": True,
        "writes": 0,
        "real_115_writes": 0,
        "events": [list(e) for e in events],
        "checkpoint": state,
        "rollback_preview": list(reversed(state["done"])),
    }
