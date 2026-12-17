"""本地电影模拟意见。管理员身份、范围和当前证据由受信调用方提供。"""

from dataclasses import asdict, dataclass, field, replace
import sqlite3
from typing import Iterable, Mapping
from types import MappingProxyType

from .package_compare import (LibraryMovieReview, LibraryMovieEvidence, LibraryRef, MovieQuality,
                              _has_identity_dispute, _package_read_guard, _rank_movies, _review_library_rows)
from .package_plan import Limits, HardPolicy, _deadline, _library_result, _policy_input, _selection_result

from .cloud_scan import now_ms
from .package_plan import (
    REPORT_VERSION, Selection, _check_choice_sources, _history_digest_matches, _history_members,
    _history_state, _review_snapshot, _verify_movie_choice,
)
from .package_policy import GroupKey
from .package_compare import (_current_movie_manifest, MovieDraftItem, PackageRef, TimedMovieEvidence, _draft_items,
                              _file_rows, _group_evidence, _read_packages)
from .package_groups import group_tree
from .package_identity import Candidate, HintCheck, IdentityResult, MovieEvidence, check_movie_hint, compare
from .package_plan import _archive_movie, _choice_hash
from .package_snapshot import checked_manifest
from .package_scope import RootProof, require_scope
from .store import Store


def _checked_review_history(db: sqlite3.Connection, plan_id: int, created: int, expires: int,
                            binding: tuple[str, str, str] | None) -> sqlite3.Row | None:
    rows = db.execute("""
        SELECT revision,actor_id,opinion,reason,reviewed_at,report_version,report_digest,evidence_digest
        FROM pkg_review WHERE plan_id=? ORDER BY revision
    """, (plan_id,))
    last = None
    previous = created
    for expected, row in enumerate(rows, start=1):
        if row["revision"] != expected or not previous <= row["reviewed_at"] < expires:
            raise ValueError("复核历史序号或时间异常")
        if binding is None or row[5:] != binding:
            raise ValueError("复核意见与计划不匹配")
        previous = row["reviewed_at"]
        last = row
    return last


def review_movie_choice(store: Store, plan_id: int, candidates: Selection, chosen: GroupKey,
                        proofs: tuple[RootProof, ...], *, actor_id: int, expected_revision: int,
                        report_version: str, report_digest: str, evidence_digest: str,
                        opinion: str, reason: str, enabled: bool = False, admin: bool = False,
                        **options) -> int:
    """追加意见并返回序号。只允许当前末条的相同请求重放，不续期或授权执行。"""
    if enabled is not True or admin is not True or type(actor_id) is not int or not 0 < actor_id < 2**63:
        raise PermissionError("资源包复核未启用或权限不足")
    if (type(plan_id) is not int or not 0 < plan_id < 2**63
            or type(expected_revision) is not int or not 0 <= expected_revision < 2**63 - 1
            or any(type(v) is not str for v in (report_version, report_digest, evidence_digest, opinion, reason))
            or report_version != REPORT_VERSION
            or not ((opinion == "acknowledged" and reason == "checked")
                    or (opinion == "needs_revision" and reason in ("identity", "coverage", "selection", "evidence")))):
        raise ValueError("复核版本或意见无效")
    with store.write() as db:
        with _review_snapshot(db):
            started = now_ms()
            if _verify_movie_choice(db, plan_id, candidates, chosen, proofs, enabled=enabled,
                                    admin=admin, **options) != "matched":
                raise ValueError("计划无法复核")
            row = db.execute("""
                SELECT p.report_digest,a.evidence_digest,p.expires_at,p.created_at FROM pkg_plan p
                JOIN pkg_choice_archive a ON a.plan_id=p.id WHERE p.id=?
            """, (plan_id,)).fetchone()
            if row[:2] != (report_digest, evidence_digest):
                raise ValueError("复核摘要不匹配")
            last = _checked_review_history(db, plan_id, row["created_at"], row["expires_at"],
                                           (report_version, report_digest, evidence_digest))
            stamp = now_ms()
        if not started <= stamp < row[2] or (last and last[4] > stamp):
            raise ValueError("复核时间无效")
        revision = expected_revision + 1
        if last and last[:4] == (revision, actor_id, opinion, reason):
            return revision
        if expected_revision != (last[0] if last else 0):
            raise ValueError("复核版本已变化")
        result = db.execute("""
            INSERT INTO pkg_review(plan_id,revision,report_version,report_digest,evidence_digest,
                                   actor_id,opinion,reason,reviewed_at) VALUES(?,?,?,?,?,?,?,?,?)
        """, (plan_id, revision, report_version, report_digest, evidence_digest,
              actor_id, opinion, reason, stamp))
        with _review_snapshot(db):
            if result.rowcount != 1 or not stamp <= now_ms() < row[2]:
                raise ValueError("复核未保存")
        return revision


@dataclass(frozen=True)
class SavedReview:
    revision: int
    actor_id: int
    opinion: str
    reason: str
    reviewed_at: int
    report_version: str
    report_digest: str
    evidence_digest: str


@dataclass(frozen=True)
class ReviewPage:
    plan_id: int
    state: str
    items: tuple[SavedReview, ...]
    next_after: int | None


def movie_review_history(store: Store, plan_id: int, proofs: tuple[RootProof, ...], *,
                         enabled: bool = False, admin: bool = False, after: int = 0,
                         limit: int = 100) -> ReviewPage:
    """按计划的追加序号升序读取历史。只展示原意见，不重新认定推荐或占用有效。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包复核历史未启用或权限不足")
    if (type(plan_id) is not int or not 0 < plan_id < 2**63
            or type(after) is not int or not 0 <= after < 2**63
            or type(limit) is not int or not 1 <= limit <= 200):
        raise ValueError("无效的计划或分页参数")
    with _package_read_guard(store):
        return _read_review_page(store, plan_id, proofs, enabled, admin, after, limit)


def _read_review_page(store: Store, plan_id: int, proofs: tuple[RootProof, ...],
                      enabled: bool, admin: bool, after: int, limit: int) -> ReviewPage:
    with store.read() as db, _review_snapshot(db):
        plan = db.execute("SELECT * FROM pkg_plan WHERE id=?", (plan_id,)).fetchone()
        if not plan:
            raise PermissionError("计划来源不可用")
        # 复核意见只支持封存根证据的 v2 报告。空页也不能将旧报告按当前格式解释。
        if plan["report_version"] != REPORT_VERSION or plan["root_count"] is None:
            raise PermissionError("模拟计划报告版本或根证据不可用")
        _, roots_ok, manifests = _history_members(db, plan, proofs, enabled, admin)
        if not roots_ok:
            raise PermissionError("计划来源不可用")
        # 推荐还涉及未拟选的竞争包。即使计划已经释放，也须核对其原授权。
        dependencies = db.execute("""
            SELECT DISTINCT s.grant_id,g.root_id,g.auth_version FROM pkg_choice_dependency d
            JOIN pkg_snapshot s ON s.id=d.snapshot_id
            JOIN pkg_scope g ON g.id=s.grant_id WHERE d.plan_id=?
        """, (plan_id,))
        for grant_id, root, version in dependencies:
            _, grant = require_scope(db, root, proofs, auth_version=version, role="package",
                                     enabled=enabled, admin=admin)
            if (grant["id"] != grant_id or grant["scope_id"] != plan["scope_id"]
                    or grant["account_generation"] != plan["account_generation"]):
                raise PermissionError("计划来源不可用")
        # 仅检查现存依赖会让缺行缩小授权范围。每页都按封存输入核对完整来源。
        _check_choice_sources(db, plan_id)
        # 策略与自身摘要一致仍须绑定原报告，释放后也只使用封存成员。
        if not _history_digest_matches(db, plan, proofs, manifests):
            raise PermissionError("模拟计划报告摘要不匹配")
        archive = db.execute("""
            SELECT evidence_digest FROM pkg_choice_archive WHERE plan_id=? AND report_digest=?
        """, (plan_id, plan["report_digest"])).fetchone()
        binding = (plan["report_version"], plan["report_digest"], archive[0]) if archive else None
        # 游标仅限制展示范围。空续页也在同一读事务内核验整条意见链。
        _checked_review_history(db, plan_id, plan["created_at"], plan["expires_at"], binding)
        rows = db.execute("""
            SELECT revision,actor_id,opinion,reason,reviewed_at,report_version,report_digest,evidence_digest
            FROM pkg_review WHERE plan_id=? AND revision>? ORDER BY revision LIMIT ?
        """, (plan_id, after, limit + 1)).fetchall()
        items = tuple(SavedReview(*row) for row in rows[:limit])
        next_after = items[-1].revision if len(rows) > limit else None
    return ReviewPage(plan_id, _history_state(plan, now_ms()), items, next_after)


def _correction_target(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...],
                       auth_version: int, snapshot_id: int, object_id: int, revision_id: int,
                       enabled: bool, admin: bool) -> tuple[sqlite3.Row, bool]:
    job, count = checked_manifest(db, root_id, proofs, auth_version=auth_version,
                                  snapshot_id=snapshot_id, enabled=enabled, admin=admin,
                                  max_members=10000)
    current = None
    # 完整消费迭代器，保留目录和关联行数核验。
    for row in _file_rows(db, job, snapshot_id, count):
        if row["object_id"] == object_id and row["revision_id"] == revision_id:
            current = bool(row["is_current"])
    if current is None:
        raise ValueError("纠错对象已失效")
    newer = db.execute("""
        SELECT 1 FROM pkg_snapshot WHERE grant_id=? AND target_id=? AND id>?
    """, (job["grant_id"], job["target_id"], snapshot_id)).fetchone()
    return job, current and newer is None


@dataclass(frozen=True)
class SavedReplacement:
    actor_id: int
    recorded_at: int
    original_digest: str = field(repr=False)
    proposed_key: tuple[str, str, str] = field(repr=False)


@dataclass(frozen=True)
class SavedCorrection:
    version: int
    actor_id: int
    action: str
    recorded_at: int
    replacement: SavedReplacement | None = None


@dataclass(frozen=True)
class CorrectionPage:
    snapshot_id: int
    object_id: int
    revision_id: int
    target_current: bool
    latest_version: int
    disputed: bool
    items: tuple[SavedCorrection, ...]
    next_after: int | None
    current_replacement: SavedReplacement | None = None


_CORRECTION_ROWS = """
    SELECT c.version,c.actor_id,c.action,c.recorded_at,
           r.actor_id AS proposer,r.recorded_at AS proposed_at,r.original_digest,r.source,r.native_id,c.revision_id
    FROM pkg_correction c LEFT JOIN pkg_movie_replacement r USING(snapshot_id,object_id,version)
    WHERE c.snapshot_id=? AND c.object_id=?
"""


def _saved_replacement(row: sqlite3.Row) -> SavedReplacement | None:
    if row["proposer"] is None:
        return None
    return SavedReplacement(row["proposer"], row["proposed_at"], row["original_digest"],
                            (row["source"], "movie", row["native_id"]))


def _check_correction_window(rows: Iterable[sqlite3.Row], first: int, revision_id: int,
                             sealed_at: int) -> sqlite3.Row | None:
    last = None
    earliest = sealed_at
    for version, row in enumerate(rows, first):
        action = "dispute_identity" if version % 2 else "withdraw"
        if (row["version"] != version or row["revision_id"] != revision_id
                or row["action"] != action or row["recorded_at"] < earliest):
            raise ValueError("纠错历史版本、对象或时间异常")
        earliest = row["recorded_at"]
        if row["proposer"] is not None:
            if action != "dispute_identity" or row["proposed_at"] < earliest:
                raise ValueError("纠错历史提案时间或版本异常")
            earliest = row["proposed_at"]
        last = row
    return last


def _checked_subject_history(db: sqlite3.Connection, key: tuple[int, int], revision_id: int,
                             sealed_at: int) -> sqlite3.Row | None:
    """仅核对当前对象，首次纠错允许无历史，但不能有孤立提案。"""
    rows = db.execute(_CORRECTION_ROWS + " ORDER BY c.version", key)
    try:
        last = _check_correction_window(rows, 1, revision_id, sealed_at)
    except ValueError as exc:
        raise ValueError(f"主体快照{exc}") from exc
    if db.execute("""
        SELECT 1 FROM pkg_movie_replacement r
        LEFT JOIN pkg_correction c USING(snapshot_id,object_id,version)
        WHERE r.snapshot_id=? AND r.object_id=? AND c.version IS NULL LIMIT 1
    """, key).fetchone():
        raise ValueError("主体快照纠错历史存在孤立提案")
    return last


def correction_history(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                       auth_version: int, snapshot_id: int, object_id: int, revision_id: int,
                       enabled: bool = False, admin: bool = False, after: int = 0,
                       limit: int = 100) -> CorrectionPage:
    """当前提案只表示最新异议仍在当前文件上，复核前须另验原证据摘要和时效。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包纠错历史未启用或权限不足")
    if (any(type(v) is not int or not 0 < v < 2**63
            for v in (root_id, auth_version, snapshot_id, object_id, revision_id))
            or type(after) is not int or not 0 <= after < 2**63
            or type(limit) is not int or not 1 <= limit <= 200):
        raise ValueError("纠错对象或分页参数无效")
    with _package_read_guard(store), store.read() as db, _review_snapshot(db):
        job, current = _correction_target(db, root_id, proofs, auth_version, snapshot_id,
                                        object_id, revision_id, enabled, admin)
        key = (snapshot_id, object_id)
        # 每页都返回最新异议状态，在同一读事务内先逐行核验完整主体历史。
        last = _checked_subject_history(db, key, revision_id, job["sealed_at"])
        rows = db.execute(_CORRECTION_ROWS + " AND c.version>? ORDER BY c.version LIMIT ?",
                          (*key, after, limit + 1)).fetchall()
        items = tuple(SavedCorrection(*row[:4], _saved_replacement(row)) for row in rows[:limit])
        disputed = bool(last and last["action"] == "dispute_identity")
        return CorrectionPage(snapshot_id, object_id, revision_id, current, last["version"] if last else 0,
                              disputed, items, items[-1].version if len(rows) > limit else None,
                              _saved_replacement(last) if current and disputed else None)


def correct_identity(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                     auth_version: int, snapshot_id: int, object_id: int, revision_id: int,
                     expected_version: int, actor_id: int, action: str,
                     enabled: bool = False, admin: bool = False) -> int:
    """提交或撤回单个文件的身份异议。保留原证据，不指定替代身份。"""
    if enabled is not True or admin is not True or type(actor_id) is not int or not 0 < actor_id < 2**63:
        raise PermissionError("资源包纠错未启用或权限不足")
    if (any(type(v) is not int or not 0 < v < 2**63
            for v in (root_id, auth_version, snapshot_id, object_id, revision_id))
            or type(expected_version) is not int or not 0 <= expected_version < 2**63 - 1
            or type(action) is not str or action not in ("dispute_identity", "withdraw")):
        raise ValueError("纠错参数无效")
    with store.write() as db:
        job, current = _correction_target(db, root_id, proofs, auth_version, snapshot_id,
                                          object_id, revision_id, enabled, admin)
        if not current:
            raise ValueError("纠错对象已失效")
        last = _checked_subject_history(db, (snapshot_id, object_id), revision_id, job["sealed_at"])
        version = expected_version + 1
        stamp = now_ms()
        if stamp < job["sealed_at"] or (last and stamp < last["recorded_at"]):
            raise ValueError("纠错时间无效")
        if last and last[:3] == (version, actor_id, action):
            if last["proposed_at"] is not None and stamp < last["proposed_at"]:
                raise ValueError("纠错时间无效")
            return version
        if expected_version != (last[0] if last else 0):
            raise ValueError("纠错版本已变化")
        if action == (last[2] if last else "withdraw"):
            raise ValueError("纠错状态未变化")
        db.execute("""
            INSERT INTO pkg_correction(snapshot_id,object_id,revision_id,version,actor_id,action,recorded_at)
            VALUES(?,?,?,?,?,?,?)
        """, (snapshot_id, object_id, revision_id, version, actor_id, action, stamp))
        return version


@dataclass(frozen=True)
class ReplacementPreview:
    original_digest: str
    original: IdentityResult
    proposed_key: tuple[str, str, str] | None = field(repr=False)
    conflicts: tuple[str, ...]


def preview_replacement(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                        auth_version: int, snapshot_id: int, object_id: int, revision_id: int,
                        expected_version: int, evidence: TimedMovieEvidence,
                        replacement: tuple[str, str, str] | None = None,
                        expected_digest: str | None = None, enabled: bool = False,
                        admin: bool = False) -> ReplacementPreview:
    """先取争议文件的摘要，再携摘要预览替代作品键。原证据仅由受信服务提供。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包纠错预览未启用或权限不足")
    with _package_read_guard(store):
        with store.read() as db, _review_snapshot(db):
            preview, stamp = _checked_replacement(db, root_id, proofs, auth_version, snapshot_id, object_id,
                                                  revision_id, expected_version, evidence, replacement,
                                                  expected_digest, enabled, admin)
            _check_replacement_time(stamp, evidence.expires_at)
        _check_replacement_time(stamp, evidence.expires_at)
        return preview


def _check_replacement_time(stamp: int, deadline: int) -> None:
    if not stamp <= now_ms() < deadline:
        raise ValueError("纠错证据时效无效")


def propose_replacement(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                        auth_version: int, snapshot_id: int, object_id: int, revision_id: int,
                        expected_version: int, evidence: TimedMovieEvidence, actor_id: int,
                        replacement: tuple[str, str, str], expected_digest: str,
                        enabled: bool = False, admin: bool = False) -> int:
    """在当前异议下记录唯一提案，返回异议版本。撤回异议后提案仅供追溯。"""
    if enabled is not True or admin is not True or type(actor_id) is not int or not 0 < actor_id < 2**63:
        raise PermissionError("资源包纠错未启用或权限不足")
    if replacement is None:
        raise ValueError("缺少替代电影身份")
    with store.write() as db:
        with _review_snapshot(db):
            preview, stamp = _checked_replacement(db, root_id, proofs, auth_version, snapshot_id, object_id,
                                                   revision_id, expected_version, evidence, replacement,
                                                   expected_digest, enabled, admin)
        key = (snapshot_id, object_id, expected_version)
        values = (actor_id, preview.original_digest, replacement[0], replacement[2])
        saved = db.execute("""
            SELECT actor_id,original_digest,source,native_id FROM pkg_movie_replacement
            WHERE snapshot_id=? AND object_id=? AND version=?
        """, key).fetchone()
        if saved:
            if tuple(saved) != values:
                raise ValueError("本次异议已有替代提案")
        else:
            db.execute("""
                INSERT INTO pkg_movie_replacement(snapshot_id,object_id,version,actor_id,original_digest,
                                                  source,native_id,recorded_at)
                VALUES(?,?,?,?,?,?,?,?)
            """, (*key, *values, stamp))
        with _review_snapshot(db):
            _check_replacement_time(stamp, evidence.expires_at)
        return expected_version


def _checked_replacement(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...],
                         auth_version: int, snapshot_id: int, object_id: int, revision_id: int,
                         expected_version: int, evidence: TimedMovieEvidence,
                         replacement: tuple[str, str, str] | None, expected_digest: str | None,
                         enabled: bool, admin: bool) -> tuple[ReplacementPreview, int]:
    source = evidence.source
    if (any(type(v) is not int or not 0 < v < 2**63
            for v in (root_id, auth_version, snapshot_id, object_id, revision_id, expected_version,
                      source.snapshot_id, source.object_id, evidence.observed_at, evidence.expires_at))
            or (source.snapshot_id, source.object_id) != (snapshot_id, object_id)):
        raise ValueError("纠错证据与文件不匹配")
    if replacement is not None:
        if (type(replacement) is not tuple or len(replacement) != 3
                or any(type(v) is not str for v in replacement) or replacement[1] != "movie"
                or type(expected_digest) is not str):
            raise ValueError("替代电影身份或摘要无效")
        proposed = Candidate("", *replacement)
        if compare((proposed,)).work_key is None:
            raise ValueError("替代电影身份无效")
    job, current = _correction_target(db, root_id, proofs, auth_version, snapshot_id,
                                      object_id, revision_id, enabled, admin)
    last = _checked_subject_history(db, (snapshot_id, object_id), revision_id, job["sealed_at"])
    if not current or not last or last["version"] != expected_version or last["action"] != "dispute_identity":
        raise ValueError("异议已变化或对象失效")
    digest = _choice_hash(["movie-replacement:v1", root_id, auth_version, job["grant_id"],
                           job["digest"], revision_id, expected_version, _archive_movie(source),
                           evidence.observed_at, evidence.expires_at])
    now = now_ms()
    if (not job["sealed_at"] <= evidence.observed_at <= now < evidence.expires_at
            or last["recorded_at"] > now
            or (last["proposed_at"] is not None and last["proposed_at"] > now)):
        raise ValueError("纠错证据时效无效")
    if expected_digest is not None and (type(expected_digest) is not str or expected_digest != digest):
        raise ValueError("纠错证据已变化")
    original = compare(source.candidates)
    if replacement is None:
        return ReplacementPreview(digest, original, None, ()), now
    if original.work_key == replacement:
        raise ValueError("电影身份未变化")
    # 保留与原证据的分歧供复核，不将人工输入混入原候选或赋予计划资格。
    conflicts = compare((*source.candidates, proposed)).reasons
    return ReplacementPreview(digest, original, replacement, conflicts), now


@dataclass(frozen=True)
class PeerImpact:
    """只描述给定候选是否进入同作品同版本比较，绝不据此推荐。"""

    key: GroupKey
    before: str
    after: str
    change: str


def _relation(subject: MovieEvidence, other: MovieEvidence, check: HintCheck, peer_check: HintCheck) -> str:
    first, second = compare(subject.candidates), compare(other.candidates)
    if not first.work_key or not second.work_key:
        return "insufficient"
    if first.work_key[0] != second.work_key[0]:
        return "source_unmapped"
    if first.work_key[1] != "movie" or second.work_key[1] != "movie":
        return "insufficient"
    if first.work_key != second.work_key:
        return "other_movie"
    if (check.status != "consistent" or peer_check.status != "consistent"
            or compare(subject.candidates + other.candidates).reasons):
        return "insufficient"
    if (subject.cut, subject.transfer) != (other.cut, other.transfer):
        return "other_version"
    return "comparable"


@dataclass(frozen=True)
class SimulationImpact:
    review: LibraryMovieReview
    recommendation_reason: str

    def fingerprint(self) -> str:
        return _choice_hash([self.recommendation_reason, _library_result(self.review),
                             [asdict(root) for root in self.review.coverage],
                             _selection_result(self.review.competition)])


@dataclass(frozen=True)
class ReplacementSimulation:
    """源包及指定同空间候选的影响范围。只标记待复核组，不生成可提交的计划或占用键。"""

    version: int
    proposal: SavedReplacement
    original: IdentityResult
    conflicts: tuple[str, ...]
    before: HintCheck
    after: HintCheck
    group_reasons: tuple[str, ...]
    items: tuple[MovieDraftItem, ...]
    expires_at: int
    simulation_digest: str
    peers: tuple[PeerImpact, ...] = ()
    original_impact: SimulationImpact | None = None
    proposed_impact: SimulationImpact | None = None


def simulate_replacement(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                         auth_version: int, snapshot_id: int, object_id: int, revision_id: int,
                         expected_version: int, evidence: TimedMovieEvidence,
                         replacement: tuple[str, str, str], expected_digest: str,
                         peers: Selection = (),
                         quality: Mapping[GroupKey, MovieQuality] | None = None,
                         weights: Mapping[str, int | float] = MappingProxyType({}),
                         hard: HardPolicy = HardPolicy(), target_bytes: int | None = None,
                         limits: Limits = Limits(), libraries: tuple[LibraryRef, ...] = (),
                         library_evidence: tuple[LibraryMovieEvidence, ...] = (),
                         enabled: bool = False, admin: bool = False) -> ReplacementSimulation:
    """在同一只读视图中以提案单独核对版本线索，保留原始冲突和附件歧义。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包纠错模拟未启用或权限不足")
    if replacement is None:
        raise ValueError("缺少替代电影身份")
    with _package_read_guard(store):
        with store.read() as db, _review_snapshot(db):
            preview, stamp = _checked_replacement(db, root_id, proofs, auth_version, snapshot_id,
                                                   object_id, revision_id, expected_version, evidence,
                                                   replacement, expected_digest, enabled, admin)
            row = db.execute(_CORRECTION_ROWS + " AND c.version=?",
                             (snapshot_id, object_id, expected_version)).fetchone()
            saved = _saved_replacement(row)
            if (saved is None or saved.proposed_key != replacement
                    or saved.original_digest != preview.original_digest or saved.recorded_at > stamp):
                raise ValueError("替代提案缺失或已变化")
            if db.execute("SELECT 1 FROM pkg_source_extra WHERE snapshot_id=? LIMIT 1",
                          (snapshot_id,)).fetchone():
                raise ValueError("源包出现清单外成员，请重新扫描")

            # 只排除已核验的当前异议，早期版本须完整撤回，孤立提案仍按整份快照检查。
            if _has_identity_dispute(db, snapshot_id, as_of=stamp,
                                     simulated_dispute=(object_id, expected_version)):
                raise ValueError("主体快照存在未解决的异议、纠错历史异常或孤立提案")
            trees = {}
            ref = PackageRef(root_id, auth_version, snapshot_id)
            if not isinstance(peers, tuple) or len(peers) > 99:
                raise ValueError("比较包数量无效")
            ordered = sorted(peers, key=lambda pair: pair[0].snapshot_id)
            refs = (ref,) + tuple(peer for peer, _ in ordered)
            files, _ = _read_packages(db, refs, proofs, enabled, admin, 10000, trees)
            by_snapshot = {r.snapshot_id: {} for r in refs}
            for item in files:
                for sid in item.snapshot_ids:
                    by_snapshot[sid][item.object_id] = item
            by_object = by_snapshot[snapshot_id]
            tree = group_tree(*trees[snapshot_id])
            group, anchor = _group_evidence(tree, object_id, by_object)
            if anchor.assignment.status != "primary" or anchor.review:
                raise ValueError("仅支持独立电影主视频纠错模拟")
            source = evidence.source
            hypothetical = replace(source, candidates=(Candidate("", *saved.proposed_key),))
            before = check_movie_hint(anchor, source)
            after = check_movie_hint(anchor, hypothetical)
            # 归组中的歧义和未匹配附件也需要复核，不能把它们视为已选中。
            items = tuple(sorted((
                replace(item, disposition="review", reason="identity_dispute")
                if item.disposition == "proposed" else item
                for item in _draft_items(tree, group, by_object)
            ), key=lambda item: item.object_id))
            digest = _choice_hash(["movie-replacement-simulation:v1", expected_version, asdict(saved),
                                   asdict(preview), asdict(before), asdict(after), group.reasons,
                                   [asdict(item) for item in items]])
            impacts = []
            bound = []
            deadline = evidence.expires_at
            for peer, timed in ordered:
                sid, other = peer.snapshot_id, timed.source
                if (type(sid) is not int or type(other.snapshot_id) is not int or other.snapshot_id != sid
                        or type(timed.observed_at) is not int or type(timed.expires_at) is not int):
                    raise ValueError("比较证据与快照不符")
                manifest = _current_movie_manifest(db, sid, timed, stamp)
                deadline = min(deadline, timed.expires_at)
                related, row = _group_evidence(group_tree(*trees[sid]), other.object_id, by_snapshot[sid])
                hint = check_movie_hint(row, other)
                if related.reasons or row.review or group.reasons:
                    hint = HintCheck("review")
                old = _relation(source, other, before, hint)
                new = _relation(hypothetical, other, after, hint)
                if {"source_unmapped", "insufficient"}.intersection((old, new)):
                    change = "review"
                elif old == new:
                    change = "unchanged"
                else:
                    change = "entered" if new == "comparable" else "left" if old == "comparable" else "unchanged"
                impact = PeerImpact((sid, other.object_id), old, new, change)
                impacts.append(impact)
                bound.append((asdict(peer), manifest, asdict(timed), asdict(impact)))
            if bound:
                digest = _choice_hash(["movie-replacement-peers:v1", digest, bound])
            original_impact = proposed_impact = None
            if quality is None:
                if libraries or library_evidence or weights or target_bytes is not None or (
                        hard != HardPolicy() or limits != Limits()):
                    raise ValueError("重算需要候选质量证据")
            else:
                facts = {key: replace(value, utilities=dict(value.utilities)) for key, value in quality.items()}
                if set(facts) != {(snapshot_id, object_id), *(p.key for p in impacts)} or any(
                        type(n) is not int for key in facts for n in key):
                    raise ValueError("质量证据与模拟组不匹配")
                weights = dict(weights)
                policy = _policy_input(hard, weights, target_bytes, limits)

                def evaluate(movie: MovieEvidence, relations: list[str]) -> SimulationImpact:
                    # 分别读取子集，避免退出组的内容冲突或重复标记污染另一侧。
                    subset = [(ref, movie)] + [
                        (peer, timed.source) for (peer, timed), relation in zip(ordered, relations, strict=True)
                        if relation == "comparable"]
                    subset.sort(key=lambda pair: pair[0].snapshot_id)
                    rows, manifests = [], {}
                    members, space = _read_packages(db, tuple(r for r, _ in subset), proofs,
                                                    enabled, admin, 10000, manifests, rows)
                    inputs = {(r.snapshot_id, m.object_id): facts[r.snapshot_id, m.object_id]
                              for r, m in subset}
                    ranked = _rank_movies(subset, members, space, manifests, inputs, weights,
                                          hard, target_bytes, limits)
                    result = _review_library_rows(db, ranked, space, rows, proofs, libraries,
                                                  library_evidence, stamp, enabled, admin, 10000)
                    if len(subset) == 1:
                        ranked = replace(ranked, selection=None,
                                         reasons=tuple(sorted(set(ranked.reasons) | {"no_comparable_peer"})))
                        result = replace(result, competition=ranked,
                                         reasons=tuple(sorted(set(result.reasons) | set(ranked.reasons))))
                    return SimulationImpact(result, ranked.recommendation_reason)

                original_impact = evaluate(source, [p.before for p in impacts])
                proposed_impact = evaluate(hypothetical, [p.after for p in impacts])
                deadline = min(deadline, _deadline(((ref, evidence),), original_impact.review.coverage))
                for item in library_evidence:
                    if type(item.expires_at) is int and stamp < item.expires_at:
                        deadline = min(deadline, item.expires_at)
                digest = _choice_hash(["movie-replacement-impact:v1", digest, policy,
                                       [(key, asdict(row)) for key, row in sorted(facts.items())],
                                       sorted(_choice_hash(asdict(item)) for item in library_evidence),
                                       original_impact.fingerprint(), proposed_impact.fingerprint()])
            _check_replacement_time(stamp, deadline)
        _check_replacement_time(stamp, deadline)
        return ReplacementSimulation(expected_version, saved, preview.original, preview.conflicts,
                                     before, after, group.reasons, items, deadline, digest, tuple(impacts),
                                     original_impact, proposed_impact)
