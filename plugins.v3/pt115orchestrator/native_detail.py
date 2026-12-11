"""只在管理员请求时补证；验证前后比较索引修订。"""

from fastapi import HTTPException

from .cloud_index import Item, observe
from .cloud_queries import media_row
from .native_host import ProbeStop
from .native_provider import DETAIL_SOURCE


def verify_detail(store, reader, object_id, now):
    with store.read() as db:
        row = media_row(db, object_id)
        if row is None or row["adapter"] != "native" or row["kind"] != "file" or row["account_invalidated"]:
            raise HTTPException(409, "没有可验证的增强文件身份")
        claim = db.execute("SELECT account_fingerprint FROM cloud_scope_accounts WHERE scope_id=?",
                           (row["scope_id"],)).fetchone()
        if claim is None:
            raise HTTPException(409, "增强索引账号身份待确认")
    try:
        detail = reader.detail(row, claim[0])
    except ProbeStop as exc:
        with store.write() as db:
            if str(exc) == "provider_account_changed":
                db.execute("UPDATE cloud_scope_accounts SET invalidated=1 WHERE scope_id=?", (row["scope_id"],))
            db.execute("INSERT INTO cloud_native_diagnostics(scope_id,reason,checked_at) VALUES (?,?,?)",
                       (row["scope_id"], str(exc), now))
        return {"outcome": "unknown", "reason": str(exc)}
    with store.write() as db:
        current = media_row(db, object_id, row["root_id"])
        if current is None or current["revision_id"] != row["revision_id"] or current["path"] != row["path"]:
            raise HTTPException(409, "文件索引在校验期间发生变化")
        revision = row["revision_id"]
        listed = row["sha1"]
        outcome = "unknown" if detail is None else "matched" if detail == listed else "mismatch" if listed else "detail_only"
        if outcome == "detail_only":
            item = Item(row["provider_id"], row["parent_provider_id"], "file", row["path"], row["size"],
                        row["modified"], detail, row["pickcode"], DETAIL_SOURCE)
            _, revision = observe(db, {"scope_id": row["scope_id"], "id": row["root_id"]}, item, now)
        db.execute("""
            INSERT INTO cloud_native_checks VALUES (?,?,?) ON CONFLICT(revision_id) DO UPDATE SET
            outcome=excluded.outcome,checked_at=excluded.checked_at
        """, (revision, outcome, now))
    return {"outcome": outcome}
