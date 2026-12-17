"""只读发现页的服务端证据源。仅由受信核验器装配，不从请求反序列化。"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import BinaryIO, TextIO
import stat
import sqlite3
import time
from _thread import LockType
from threading import Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .store import Store

from .config import absolute_path
from .native_host import ProbeStop, number
from .package_plan import check_final_scan_version, summary_scan_stamp
from .package_snapshot import _package_read_guard, _review_snapshot
from .package_scope import RootProof, _check_proof_types, _guard, require_scope


@dataclass(frozen=True)
class VerifiedBoundary:
    """一次核验覆盖全部活动增强根，代次和版本属于目标包根。"""

    root_id: int
    account_generation: int
    auth_version: int
    verified_at: int
    expires_at: int
    verified: bool
    proofs: tuple[RootProof, ...] = field(repr=False)


@dataclass
class ProofWindow:
    """一次请求内所有已复核根的共同有效区间。"""

    start: int = 0
    end: int | None = None

    last_plan_ms: int | None = None

    def observe_plan_ms(self, now: int) -> None:
        """同一页面跨读事务保留计划与扫描证据的毫秒下界。"""
        if self.last_plan_ms is not None and now < self.last_plan_ms:
            raise PermissionError("模拟报告复核时间回拨")
        self.observe(now // 1000)
        self.last_plan_ms = now

    def include(self, evidence: VerifiedBoundary) -> None:
        self.start = max(self.start, evidence.verified_at)
        self.end = evidence.expires_at if self.end is None else min(self.end, evidence.expires_at)

    def check(self) -> None:
        if self.end is None:
            return
        self.observe(int(time.time()))

    def observe(self, now: int) -> None:
        """将计划复核使用的同一时刻纳入根证据窗口（UTC 整秒）。"""
        if self.end is None or not self.start <= now < self.end:
            raise PermissionError("资源包根证据已失效")
        # 同一请求后续复核不得早于已通过的检查。
        self.start = now


@dataclass(frozen=True)
class PackageRootSource:
    """每次读事务重新检查。未接入可信核验器时保持关闭。"""

    boundary: VerifiedBoundary | None = field(default=None, repr=False)

    # 仅允许读取实例内已核验的快照。读事务内禁止联网、等待采集或写库。
    lookup: Callable[[int], VerifiedBoundary | None] | None = field(default=None, repr=False)

    # 快照可用下界随安装复核推进，独立于授权核对使用的采集开始时间。
    available_at: int = field(default=0, repr=False)

    receipt_digest: str | None = field(default=None, repr=False)

    def resolve(self, db: sqlite3.Connection, root_id: int, *, enabled: bool = False,
                admin: bool = False, window: ProofWindow | None = None) -> tuple[tuple[RootProof, ...], int]:
        _guard(db, root_id, enabled, admin)
        evidence = self.boundary
        if self.lookup is not None:
            try:
                evidence = self.lookup(root_id)
            except Exception:
                # 来源失效时禁止退回旧快照，异常内容可能包含存储信息。
                raise PermissionError("资源包核验结果不可用") from None
        if (type(evidence) is not VerifiedBoundary or evidence.verified is not True
                or type(evidence.root_id) is not int or evidence.root_id != root_id
                or type(evidence.account_generation) is not int or evidence.account_generation <= 0
                or type(evidence.verified_at) is not int or type(evidence.expires_at) is not int
                or not 0 < evidence.verified_at < evidence.expires_at
                or type(evidence.proofs) is not tuple):
            raise PermissionError("缺少当前已核验的资源包范围")
        if window is None:
            window = ProofWindow()
        window.start = max(window.start, self.available_at)
        window.include(evidence)
        window.check()
        try:
            _, grant = require_scope(db, root_id, evidence.proofs, auth_version=evidence.auth_version,
                                     role="package", enabled=enabled, admin=admin)
        except ValueError:
            raise PermissionError("增强根证据无效") from None
        if (grant["account_generation"] != evidence.account_generation
                or grant["granted_at"] > evidence.verified_at):
            raise PermissionError("账号代次或授权时间已变化")
        # 本地授权查询也可能跨越证据截止时间或遇到时钟回退。
        window.check()
        return evidence.proofs, evidence.auth_version


@dataclass(frozen=True, repr=False)
class NativeRootObservation:
    """服务端同批核验的根及逐层原生列表行，首行的父目录必须是虚拟根。"""

    root_id: int
    scope_id: int
    storage: str
    role: str
    path: str
    account_fingerprint: str
    rows: tuple[dict, ...]


_MAX_DIRECTORY_NAME_LENGTH = 1024


def _directory_id(value: object) -> int:
    if type(value) not in (int, str):
        raise PermissionError("原生目录标识类型无效")
    try:
        return number(value)
    except ProbeStop:
        raise PermissionError("缺少原生目录标识") from None


def native_lookup(*, root_id: int, account_generation: int, auth_version: int,
                  verified_at: int, expires_at: int, roots: tuple[NativeRootObservation, ...],
                  verified: bool = False) -> Callable[[int], VerifiedBoundary | None]:
    """事务外冻结一批已核验结果。仅供服务端装配，活动根集合及授权由 resolve 逐次复核。"""

    if verified is not True or type(roots) is not tuple or not roots:
        raise PermissionError("未核验增强根")
    proofs = []
    edges = {}
    children = {}
    seen = set()
    for root in roots:
        if (type(root) is not NativeRootObservation or type(root.root_id) is not int
                or type(root.scope_id) is not int or type(root.path) is not str
                or type(root.storage) is not str or type(root.role) is not str
                or root.root_id in seen or type(root.rows) is not tuple or not root.rows
                or type(root.account_fingerprint) is not str):
            raise PermissionError("增强根记录无效")
        seen.add(root.root_id)
        parent = 0
        chain = []
        names = []
        for row in root.rows:
            if type(row) is not dict:
                raise PermissionError("缺少原生目录记录")
            fid = _directory_id(row.get("fid"))
            pid = _directory_id(row.get("pid"))
            fc = row.get("fc")
            name = row.get("fn")
            if (type(fc) not in (str, int) or str(fc) != "0" or pid != parent or not 0 < fid < 10**24
                    or type(name) is not str or name in ("", ".", "..") or "/" in name
                    or len(name) > _MAX_DIRECTORY_NAME_LENGTH or any(ord(ch) < 32 for ch in name)):
                raise PermissionError("原生目录父链无效")
            # 同账号的共享祖先必须双向一致，目录名仅参与核对。
            account = root.account_fingerprint
            edge = (pid, name)
            if (edges.setdefault((account, fid), edge) != edge
                    or children.setdefault((account, pid, name), fid) != fid):
                raise PermissionError("原生目录证据冲突")
            chain.append(str(fid))
            names.append(name)
            parent = fid
        if root.path != "/" + "/".join(names):
            raise PermissionError("原生目录名称已变化")
        proofs.append(RootProof(root.root_id, root.scope_id, root.storage, root.role,
                                root.path, tuple(chain), root.account_fingerprint))
    if root_id not in seen:
        raise PermissionError("缺少目标增强根")
    boundary = VerifiedBoundary(root_id, account_generation, auth_version, verified_at,
                                expires_at, verified, tuple(proofs))
    return lambda requested: boundary if requested == root_id else None


@dataclass(frozen=True, repr=False)
class CollectionPermit:
    """隔离测试的服务端白名单。每条链显式列出可读 ID，限定同一存储和账号。"""

    root_id: int
    account_generation: int
    auth_version: int
    expires_at: int
    budget: int
    roots: tuple[RootProof, ...]
    receipt_id: str
    # 同一进程内共享一次性收据，失败也不归还预算。不得从请求重建。
    _claim: LockType = field(default_factory=Lock, compare=False)


@dataclass(frozen=True, repr=False)
class DirectoryMetadata:
    """内部适配合同。绑定及父 ID 必须来自独立观测，未知时适配器应拒绝。"""

    storage: str
    scope_id: int
    account_fingerprint: str
    account_generation: int
    row: dict


def _digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(data.encode()).hexdigest()


class _Receipt:
    """同步计算本轮写出的字节摘要，避免安装时重新信任磁盘内容。"""

    def __init__(self, file: TextIO):
        self.file = file
        self.name = file.name
        self.digest = sha256()


def _record(audit: _Receipt, event: str, *, utc: int | None = None, **fields: object) -> None:
    row = dict(event=event, utc=int(time.time()) if utc is None else utc, **fields)
    line = json.dumps(row, sort_keys=True) + "\n"
    audit.file.write(line)
    audit.file.flush()
    os.fsync(audit.file.fileno())
    audit.digest.update(line.encode("ascii"))


def _claim_fields(p: CollectionPermit) -> dict:
    # JSON 会抹去列表与元组、标量子类的差异，先核对原始白名单类型。
    if (type(p) is not CollectionPermit or type(p.receipt_id) is not str
            or not re.fullmatch("[0-9a-f]{32}", p.receipt_id)
            or any(type(n) is not int or n <= 0 for n in
                   (p.root_id, p.account_generation, p.auth_version, p.expires_at, p.budget))):
        raise PermissionError
    _check_proof_types(p.roots)
    if not p.roots:
        raise PermissionError
    binding = _digest([p.root_id, p.account_generation, p.auth_version, p.expires_at,
                       p.budget, [asdict(root) for root in p.roots]])
    return dict(event="claimed", receipt=p.receipt_id, binding=binding,
                budget=p.budget, expires=p.expires_at)


@dataclass(frozen=True)
class AuditCounters:
    """隔离宿主独立累计的回调返回、异常、复核拒绝及禁止调用次数。"""

    returned: int
    error: int
    denied: int
    forbidden: int


@dataclass(frozen=True)
class AuditSummary:
    collected: bool
    attempts: int
    counts: AuditCounters
    digest: str
    expected_ids: int

    @property
    def outcome(self) -> str:
        """只描述已对账的事件。全部返回后仍可能因元数据、生命周期或证明复核中止。"""
        if self.collected:
            return "collected"
        if self.counts.denied:
            return "denied"
        if self.counts.error:
            return "error"
        if self.counts.returned == self.expected_ids:
            return "aborted_after_returns"
        return "incomplete"


@dataclass(frozen=True)
class RootReview:
    """仅反映冻结现场当前可用性，历史收据不能证明曾安装。"""

    audit: AuditSummary
    active: bool


@dataclass(frozen=True)
class RootBatchReview:
    """按脱敏收据标识排序。仅供冻结现场留证，不作为授权。"""

    entries: tuple[tuple[str, RootReview], ...]
    digest: str


def root_batch_commitment(permits: tuple[CollectionPermit, ...], start: AuditCounters) -> str:
    """隔离宿主在 T1 独立保存此摘要。串行顺序决定每段计数的归属。"""
    if (type(permits) is not tuple or not permits or type(start) is not AuditCounters
            or any(type(n) is not int or n < 0 for n in
                   (start.returned, start.error, start.denied, start.forbidden))):
        raise PermissionError("根采集预登记不完整")
    claims = [_claim_fields(p) for p in permits]
    if len({claim["receipt"] for claim in claims}) != len(claims):
        raise PermissionError("根采集收据重复")
    return _digest(["root-batch-v1", claims, asdict(start)])


def _root_owner(store: "Store", permit: CollectionPermit) -> Path:
    key = _digest(["root-receipt", permit.receipt_id])
    return store.path.with_name(f"root-owner-{key}.sha256")


def _reserve_digest(path: Path, digest: str) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write((digest + "\n").encode("ascii"))
        file.flush()
        os.fsync(file.fileno())


def register_root_batch(store: "Store", permits: tuple[CollectionPermit, ...],
                        start: AuditCounters) -> str:
    """冻结采集时先独占全部收据，再写批次完成标记。中断占位保留待查。"""
    with store.guard_session() as check_session:
        return _reserve_root_batch(store, permits, start, check_session)


def _reserve_root_batch(store: "Store", permits: tuple[CollectionPermit, ...],
                        start: AuditCounters, check_session: Callable[[], None]) -> str:
    digest = root_batch_commitment(permits, start)
    # 仅新登记要求预算可执行，旧现场仍可按原摘要诊断。
    for permit in permits:
        _budgeted_targets(permit)
    path = store.path.with_name(f"root-t1-{digest}.sha256")
    owners = sorted(_root_owner(store, permit) for permit in permits)
    receipts = [path.with_name(f"root-{p.receipt_id}.jsonl") for p in permits]
    try:
        for target in [path, *receipts, *owners]:
            try:
                target.lstat()
            except FileNotFoundError:
                continue
            raise PermissionError
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for owner in owners:
                check_session()
                _reserve_digest(owner, digest)
            os.fsync(directory)
            check_session()
            _reserve_digest(path, digest)
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        raise PermissionError("根采集预登记失败") from None
    return digest


def _evidence_stamp(info: os.stat_result) -> tuple[int, ...]:
    # 读取本身可能改变 atime，故仅比较文件身份及内容、链接相关元数据。
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


class _EvidenceAbsentAtOpen(FileNotFoundError):
    """仅表示打开证据时路径已缺失。"""


@contextmanager
def _open_evidence(path: Path) -> Iterator[BinaryIO]:
    """登记与收据共用同一描述符进行类型检查和读取。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise _EvidenceAbsentAtOpen from None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PermissionError
        yield file
        stamp = _evidence_stamp(info)
        if (_evidence_stamp(os.fstat(fd)) != stamp
                or _evidence_stamp(path.lstat()) != stamp):
            raise PermissionError


def _registration_snapshot(path: Path) -> tuple[bytes, tuple[int, ...]]:
    with _open_evidence(path) as file:
        data = file.read(66)
        if not re.fullmatch(rb"[0-9a-f]{64}\n", data):
            raise PermissionError
        return data[:-1], _evidence_stamp(os.fstat(file.fileno()))


def _read_registration_digest(path: Path) -> bytes:
    return _registration_snapshot(path)[0]


def _require_digest(path: Path, digest: str) -> None:
    if _read_registration_digest(path) != digest.encode("ascii"):
        raise PermissionError


@dataclass(frozen=True)
class ReceiptTraces:
    """按归属分列已存在的目录项，含空文件和断链。无法检查的另计。"""
    matched: int = 0
    missing: int = 0
    conflicting: int = 0
    damaged: int = 0
    unknown: int = 0


def _interruption_reference(t1_digest: str) -> str:
    return _digest(["root-interruption-t1-v1", t1_digest])


def _receipt_snapshot(t1_digest: str, stamps: list[tuple[int, ...]]) -> str:
    return _digest(["root-receipt-stat-v1", t1_digest, stamps])


def _receipt_layout(present: list[str], missing: tuple[str, ...]) -> str:
    return _digest(["root-receipt-layout-v1", present, missing])


@dataclass(frozen=True)
class RootRegistrationReport:
    """仅描述冻结现场，不可作为登记或授权凭证。"""
    t1_reference: str  # 仅报告引用比对结果，不返回可回填到验收入口的重算值。
    marker: str
    matched: int
    missing: int
    conflicting: int
    damaged: int
    traces: ReceiptTraces = ReceiptTraces()
    rejected_rounds: int = 0  # 仅统计当前静态预检拒绝的轮次，零不代表授权有效。

    batch_reference: str | None = None
    receipt_layout: str | None = None
    receipt_snapshot: str | None = None

    def matches_interruption_receipts(self, report: "RootBatchInterruption") -> bool:
        """仅核对登记顺序和每轮收据是否存在，不能证明内容未变。"""
        if not self.matches_interruption_batch(report) or self.receipt_layout is None:
            return False
        present = [key for key, _ in report.reconciled]
        if report.unverified is not None:
            present.append(report.unverified)
        return self.receipt_layout == _receipt_layout(present, report.missing)

    def matches_interruption_snapshot(self, report: "RootBatchInterruption") -> bool:
        """比对布局及冻结时的文件属性，属性一致不能证明内容一致。"""
        return (self.matches_interruption_receipts(report)
                and self.receipt_snapshot is not None
                and type(report.receipt_snapshot) is str
                and self.receipt_snapshot == report.receipt_snapshot)

    def matches_interruption_batch(self, report: "RootBatchInterruption") -> bool:
        """仅核对冻结报告所属批次，不证明收据内容、时点或授权有效。"""
        return (self.batch_reference is not None
                and type(report) is RootBatchInterruption
                and type(report.batch_reference) is str
                and self.batch_reference == report.batch_reference)

    @property
    def recovery_state(self) -> str:
        """冻结现场的证据分类。磁盘完整也无法证明宿主收到 T1，任何状态均不触发重试。"""
        if self.t1_reference == "conflicting" or (self.t1_reference == "matched" and self.marker != "matched"):
            return "inconsistent"
        if (self.conflicting or self.damaged or self.traces.unknown
                or self.traces.missing or self.traces.conflicting or self.traces.damaged):
            return "inconsistent"
        if self.marker == "matched" and self.matched and not self.missing:
            return "receipts_present" if self.traces.matched else "registered_on_disk"
        if self.marker == "missing" and not self.traces.matched:
            return "owners_only" if self.matched else "no_evidence"
        return "inconsistent"


def diagnose_root_registration(store: "Store", permits: tuple[CollectionPermit, ...],
                               start: AuditCounters, *, t1_digest: str | None = None,
                               ) -> RootRegistrationReport:
    """用预期清单定位指定占位，即使尚未返回 T1 引用也能排查中断。"""
    digest = root_batch_commitment(permits, start)

    # 保留历史摘要与磁盘分类，另报当前预登记规则无法接受的轮次。
    rejected = 0
    for permit in permits:
        try:
            _budgeted_targets(permit)
        except PermissionError:
            rejected += 1

    reference = "missing"
    if t1_digest is not None:
        reference = "matched" if type(t1_digest) is str and t1_digest == digest else "conflicting"

    def inspect(path: Path) -> tuple[str, tuple[int, ...] | None]:
        try:
            actual, stamp = _registration_snapshot(path)
        except _EvidenceAbsentAtOpen:
            return "missing", None
        except OSError:
            return "damaged", None
        return ("matched" if actual == digest.encode("ascii") else "conflicting"), stamp

    def observe(path: Path) -> tuple[int, ...] | None:
        try:
            return _evidence_stamp(path.lstat())
        except FileNotFoundError:
            return None

    paths = [store.path.with_name(f"root-t1-{digest}.sha256")]
    paths.extend(_root_owner(store, permit) for permit in permits)
    registrations = [inspect(path) for path in paths]
    receipts = [store.path.with_name(f"root-{p.receipt_id}.jsonl") for p in permits]
    observations = {}
    unknown = 0
    for index, path in enumerate(receipts):
        try:
            observations[index] = observe(path)
        except OSError:
            unknown += 1

    # 先复核收据，再按最终登记状态归类，避免沿用已失效的归属。
    present = []
    for index, stamp in observations.items():
        try:
            if observe(receipts[index]) != stamp:
                unknown += 1
            elif stamp is not None:
                present.append(index)
        except OSError:
            unknown += 1

    results = []
    for path, (state, stamp) in zip(paths, registrations):
        try:
            if state != "damaged" and observe(path) != stamp:
                state = "damaged"
        except OSError:
            state = "damaged"
        results.append(state)
    marker, *states = results
    traces = [states[index] for index in present]
    bound = (reference == marker == "matched" and not unknown
             and all(state == "matched" for state in states))
    layout = None
    # 中断报告只能覆盖连续前缀（含可选残片），跳轮现场不生成可匹配摘要。
    count = len(present)
    if bound and present == list(range(count)):
        keys = tuple(_digest(["root-receipt", p.receipt_id]) for p in permits)
        layout = _receipt_layout(list(keys[:count]), keys[count:])
    return RootRegistrationReport(
        reference, marker, states.count("matched"), states.count("missing"),
        states.count("conflicting"), states.count("damaged"),
        ReceiptTraces(traces.count("matched"), traces.count("missing"),
                      traces.count("conflicting"), traces.count("damaged"), unknown),
        rejected_rounds=rejected,
        batch_reference=_interruption_reference(digest) if bound else None,
        receipt_layout=layout,
        receipt_snapshot=_receipt_snapshot(digest, [observations[i] for i in present])
        if layout is not None else None,
    )


def require_root_registration(store: "Store", digest: str,
                              permits: tuple[CollectionPermit, ...]) -> None:
    """只读核对宿主留存的 T1 引用及逐收据归属，不从 T2 参数补建。"""
    if type(digest) is not str or not re.fullmatch("[0-9a-f]{64}", digest):
        raise PermissionError("根采集预登记引用无效")
    if type(permits) is not tuple or not permits:
        raise PermissionError("根采集清单缺失")
    try:
        _require_digest(store.path.with_name(f"root-t1-{digest}.sha256"), digest)
        for permit in permits:
            _claim_fields(permit)
            _require_digest(_root_owner(store, permit), digest)
    except OSError:
        raise PermissionError("根采集预登记缺失或损坏") from None


@contextmanager
def guard_root_batch(store: "Store", digest: str,
                     permits: tuple[CollectionPermit, ...]) -> Iterator[None]:
    """只复核指定批次的目录项，仍要求宿主冻结现场。"""
    with _guard_root_evidence(store, digest, permits):
        yield


@contextmanager
def _guard_root_evidence(store: "Store", digest: str, permits: tuple[CollectionPermit, ...],
                         first_missing: int | None = None) -> Iterator[str]:
    if (type(digest) is not str or not re.fullmatch("[0-9a-f]{64}", digest)
            or type(permits) is not tuple or not permits):
        raise PermissionError("根采集预登记参数无效")
    paths = [store.path.with_name(f"root-t1-{digest}.sha256")]
    absent = []
    receipt_indexes = []
    for index, permit in enumerate(permits):
        _claim_fields(permit)
        paths.append(_root_owner(store, permit))
        receipt = store.path.with_name(f"root-{permit.receipt_id}.jsonl")
        if first_missing is not None and index >= first_missing:
            absent.append(receipt)
        else:
            receipt_indexes.append(len(paths))
            paths.append(receipt)

    def stamps() -> tuple[tuple[int, ...], ...]:
        try:
            for path in absent:
                try:
                    path.lstat()
                except FileNotFoundError:
                    continue
                raise PermissionError("未对账轮次存在收据")
            return tuple(_evidence_stamp(path.lstat()) for path in paths)
        except OSError:
            raise PermissionError("根采集批次证据不可核对") from None

    initial = stamps()
    require_root_registration(store, digest, permits)
    yield _receipt_snapshot(digest, [initial[i] for i in receipt_indexes])
    if stamps() != initial:
        raise PermissionError("根采集批次证据已变化")


def _audit_delta(before: AuditCounters, after: AuditCounters) -> dict[str, int]:
    """累计读数不得回退，禁止调用次数必须保持不变。"""
    if type(before) is not AuditCounters or type(after) is not AuditCounters:
        raise PermissionError("根采集计数边界无效")
    delta = {}
    for name in ("returned", "error", "denied", "forbidden"):
        start, end = getattr(before, name), getattr(after, name)
        if type(start) is not int or type(end) is not int or not 0 <= start <= end:
            raise PermissionError("根采集累计计数无效")
        delta[name] = end - start
    if delta["forbidden"]:
        raise PermissionError("根采集出现禁止调用")
    return delta


def _collection_path(root: RootProof) -> PurePosixPath:
    """显式路径仅用于排除矛盾，采集目标始终来自 ID 链。"""
    try:
        path = absolute_path(root.path)
    except (TypeError, ValueError):
        raise PermissionError("根采集路径无效") from None
    if (str(path) != root.path or len(path.parts) - 1 != len(root.chain)
            or any(len(part) > _MAX_DIRECTORY_NAME_LENGTH for part in path.parts[1:])):
        raise PermissionError("根采集路径无效")
    return path


def _budgeted_targets(permit: CollectionPermit) -> tuple[str, ...]:
    """按首次出现顺序计费，同轮共享的父 ID 只读一次。"""
    roots = {root.root_id: root for root in permit.roots}
    target = roots.get(permit.root_id)
    if target is None or len(roots) != len(permit.roots):
        raise PermissionError("根采集目标缺失或根标识重复")
    # 采集入口只复核资源包授权，其他活动根仍须参与边界核验。
    if target.role != "package" or any(root.role not in ("package", "library", "pt")
                                       for root in permit.roots):
        raise PermissionError("根采集角色无效")
    if not target.chain:
        raise PermissionError("根采集缺少父链")
    target_path = _collection_path(target)
    target_ids = set(target.chain)
    parents: dict[str, str] = {}
    names: dict[str, str] = {}
    children: dict[tuple[str, str], str] = {}
    for root in permit.roots:
        if (root.scope_id != target.scope_id or root.storage != target.storage
                or root.account_fingerprint != target.account_fingerprint):
            raise PermissionError("根采集绑定不一致")
        if not root.chain:
            raise PermissionError("根采集缺少父链")
        parent = "0"
        for fid in root.chain:
            try:
                if type(fid) is not str or fid == "0" or str(number(fid)) != fid:
                    raise PermissionError("根采集目录标识无效")
            except ProbeStop:
                raise PermissionError("根采集目录标识无效") from None
            # 从虚拟根出发，链内首次重复也必然对应不同的父 ID。
            if parents.setdefault(fid, parent) != parent:
                raise PermissionError("根采集父关系冲突")
            parent = fid
        # 允许共享上级目录，但任何一方的根都不能落在另一方的父链上。
        path = target_path if root is target else _collection_path(root)
        if root is not target and (
                parent in target_ids or target.chain[-1] in root.chain
                or path.is_relative_to(target_path) or target_path.is_relative_to(path)):
            raise PermissionError("根采集范围重合")
        # 同一 ID 只读取一条元数据，必须同时满足所有链声明的名称。
        for fid, name in zip(root.chain, path.parts[1:], strict=True):
            if names.setdefault(fid, name) != name:
                raise PermissionError("根采集目录名称冲突")
            # 同轮账号已核对，父 ID 与名称也必须唯一对应一个子 ID。
            if children.setdefault((parents[fid], name), fid) != fid:
                raise PermissionError("根采集同名目录标识冲突")
    if not parents or len(parents) > permit.budget:
        raise PermissionError("根采集目标为空或超出预算")
    return tuple(parents)


def _audit_targets(permit: CollectionPermit, delta: dict[str, int]) -> tuple[str, ...]:
    """每个唯一目标最多尝试一次，异常或拒绝立即结束本轮。"""
    targets = _budgeted_targets(permit)
    terminal = delta["error"] + delta["denied"]
    if terminal > 1 or delta["returned"] + terminal > len(targets):
        raise PermissionError("根采集目标与计数不符")
    return targets


def require_root_batch_binding(permits: tuple[CollectionPermit, ...],
                               checkpoints: tuple[AuditCounters, ...], t1_digest: str) -> None:
    """在访问批次证据前核对宿主留存的 T1 与有序清单、起始读数。"""
    if (type(permits) is not tuple or not permits or type(checkpoints) is not tuple
            or len(checkpoints) != len(permits) + 1):
        raise PermissionError("根采集轮次或计数边界缺失")
    if type(t1_digest) is not str or root_batch_commitment(permits, checkpoints[0]) != t1_digest:
        raise PermissionError("根采集批次与预登记不符")
    for permit, before, after in zip(permits, checkpoints, checkpoints[1:]):
        _audit_targets(permit, _audit_delta(before, after))


@dataclass(frozen=True)
class RootBatchInterruption:
    """只留存连续前缀的历史账目，不判断证明有效性，不签发批次摘要。"""

    reconciled: tuple[tuple[str, AuditSummary], ...]
    missing: tuple[str, ...]
    batch_reference: str  # 仅供比对独立留存的 T1，不返回可回填的登记摘要。
    unverified: str | None = None
    unverified_delta: AuditCounters | None = None
    missing_delta: tuple[str, AuditCounters] | None = None
    receipt_snapshot: str | None = None


def reconcile_root_interruption(store: "Store", permits: tuple[CollectionPermit, ...],
                                checkpoints: tuple[AuditCounters, ...], *,
                                t1_digest: str, unverified: str | None = None,
                                unverified_end: AuditCounters | None = None,
                                missing_end: tuple[str, AuditCounters] | None = None,
                                ) -> RootBatchInterruption:
    """冻结后核对完整登记及连续缺失的尾部，拒绝跳轮或隐藏已有收据。"""
    if (type(permits) is not tuple or type(checkpoints) is not tuple
            or not 1 <= len(checkpoints) <= len(permits)
            or type(t1_digest) is not str
            or root_batch_commitment(permits, checkpoints[0]) != t1_digest):
        raise PermissionError("中断批次与预登记不符")
    completed = len(checkpoints) - 1
    for permit, before, after in zip(permits, checkpoints, checkpoints[1:]):
        _audit_targets(permit, _audit_delta(before, after))
    keys = tuple(_digest(["root-receipt", p.receipt_id]) for p in permits)
    # 独立读数只能绑定前缀后的首轮。缺件时仍须前后核对整个缺失尾部。
    key = keys[completed]
    first_missing = completed
    end = unverified_end
    if missing_end is not None:
        if (unverified is not None or unverified_end is not None
                or type(missing_end) is not tuple or len(missing_end) != 2
                or type(missing_end[0]) is not str or missing_end[0] != key
                or type(missing_end[1]) is not AuditCounters):
            raise PermissionError("缺失收据读数与中断轮次不符")
        end = missing_end[1]
    elif unverified is not None:
        if type(unverified) is not str or unverified != key:
            raise PermissionError("未核对收据与中断轮次不符")
        first_missing += 1
    elif unverified_end is not None:
        raise PermissionError("中断轮次结束读数缺少对应收据标识")
    independent = None
    if end is not None:
        delta = _audit_delta(checkpoints[-1], end)
        _audit_targets(permits[completed], delta)
        independent = AuditCounters(**delta)
    with _guard_root_evidence(store, t1_digest, permits, first_missing) as snapshot:
        if unverified is not None:
            path = store.path.with_name(f"root-{permits[completed].receipt_id}.jsonl")
            try:
                with _open_evidence(path):
                    pass
            except OSError:
                raise PermissionError("中断轮次收据不可核对") from None
        rows = tuple((keys[i], reconcile_root_audit(
            store, permits[i], before=checkpoints[i], after=checkpoints[i + 1],
        )) for i in range(completed))
    return RootBatchInterruption(
        rows, keys[first_missing:],
        batch_reference=_interruption_reference(t1_digest),
        receipt_snapshot=snapshot,
        unverified=unverified,
        unverified_delta=independent if unverified is not None else None,
        missing_delta=(key, independent) if missing_end is not None and independent is not None else None,
    )


def review_root_batch(permits: tuple[CollectionPermit, ...],
                      checkpoints: tuple[AuditCounters, ...],
                      review: Callable[..., RootReview], *, t1_digest: str) -> RootBatchReview:
    """服务端按预登记顺序核对串行轮次，共用相邻轮次的计数边界。"""
    require_root_batch_binding(permits, checkpoints, t1_digest)
    entries = {}
    for index, permit in enumerate(permits):
        key = _digest(["root-receipt", permit.receipt_id])
        entries[key] = review(permit, before=checkpoints[index], after=checkpoints[index + 1])
    ordered = tuple(sorted(entries.items()))
    return RootBatchReview(ordered, _digest([[key, asdict(row)] for key, row in ordered]))


def reconcile_root_audit(store: "Store", permit: CollectionPermit, *,
                         before: AuditCounters, after: AuditCounters) -> AuditSummary:
    """只读核对已冻结的单收据现场。中止即使账目一致也不得放行。"""
    try:
        claim = _claim_fields(permit)
        delta = _audit_delta(before, after)
        targets = _audit_targets(permit, delta)
        counts = dict.fromkeys(delta, 0)
        path = store.path.with_name(f"root-{permit.receipt_id}.jsonl")
        digest = sha256()
        attempts = 0
        previous = 0
        with _open_evidence(path) as audit:
            def read_event() -> dict:
                nonlocal previous
                raw = audit.readline(1024)
                row = json.loads(raw.decode("ascii"))
                # 精确核对写入格式，拒绝重复键、布尔序号以及截断的尾行。
                if raw != (json.dumps(row, sort_keys=True) + "\n").encode():
                    raise ValueError
                utc = row.pop("utc")
                if type(utc) is not int or not 0 < utc < permit.expires_at or utc < previous:
                    raise ValueError
                previous = utc
                digest.update(raw)
                return row

            if _digest(read_event()) != _digest(claim):
                raise ValueError
            row = read_event()
            for seq, fid in enumerate(targets, 1):
                if row == {"event": "aborted"}:
                    break
                expected = dict(event="attempt", seq=seq, target=_digest([permit.receipt_id, fid]))
                if _digest(row) != _digest(expected):
                    raise ValueError
                attempts += 1
                outcome = read_event()
                event = outcome["event"]
                if event not in ("returned", "denied", "error") or _digest(outcome) != _digest(
                        dict(event=event, seq=seq)):
                    raise ValueError
                counts[event] += 1
                row = read_event()
                if event != "returned":
                    break
            collected = row == {"event": "collected"}
            if (audit.read(1) or (collected and counts["returned"] != len(targets))
                    or (not collected and row != {"event": "aborted"})
                    or delta != counts):
                raise ValueError
        return AuditSummary(collected, attempts, AuditCounters(**counts), digest.hexdigest(), len(targets))
    except Exception:
        raise PermissionError("根采集审计对账失败，保留现场并停止") from None


class _CollectionClock:
    """单次采集内按对账规则核验 UTC 秒，保留真实异常时间。"""

    def __init__(self, expires_at: int):
        self.previous = 1
        self.expires_at = expires_at

    def check(self, utc: int | None = None) -> int:
        current = int(time.time()) if utc is None else utc
        if not self.previous <= current < self.expires_at:
            raise PermissionError
        self.previous = current
        return current


class RootCollector:
    """单次离线采集，失败也消耗本次机会。没有默认适配器或自动重试。"""

    def __init__(self, permit: CollectionPermit, read_id: Callable[[str], DirectoryMetadata],
                 *, before_read: Callable[[], None] | None = None,
                 check_active: Callable[[], None] | None = None):
        self._check_active = check_active
        self._before_read = before_read
        self._permit = permit
        self._read_id = read_id

    def collect(self, store: "Store", *, enabled: bool = False) -> PackageRootSource:
        if (enabled is not True or type(self._permit) is not CollectionPermit
                or not self._permit._claim.acquire(blocking=False)):
            raise PermissionError("未启用采集或采集已结束")
        try:
            clock = _CollectionClock(self._permit.expires_at)
            # 无事务观察连接覆盖收据关闭及交付，终态落盘后不再改写。
            with _package_read_guard(store) as check_round:
                result = self._collect_once(store, check_round, clock)
            # 活动检查和观察连接退出均可能等待，交付时仍沿用整轮时钟。
            return replace(result, available_at=clock.check())
        except Exception:
            raise PermissionError("增强根采集未通过") from None

    def _collect_once(self, store: "Store", check_round: Callable[[], None],
                      clock: _CollectionClock) -> PackageRootSource:
        p = self._permit
        if type(p.receipt_id) is not str or not re.fullmatch("[0-9a-f]{32}", p.receipt_id):
            raise PermissionError
        # 同一隔离数据目录以独占创建占用收据。即使中断或写入失败也不回收。
        path = store.path.with_name(f"root-{p.receipt_id}.jsonl")
        with path.open("x", encoding="utf-8", newline="") as file:
            audit = _Receipt(file)
            os.fchmod(file.fileno(), 0o600)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            try:
                result = self._collect(store, audit, clock, check_round)
                clock.check()
                # 最后一次读取或最终快照期间轮次可能失效，保留返回记录并中止采集。
                if self._check_active is not None:
                    self._check_active()
                check_round()
                finished = clock.check()
            except Exception:
                _record(audit, "aborted")
                raise
            # 完成时间取最终读连接关闭后的核验时刻，落盘不代表已安装。
            _record(audit, "collected", utc=finished)
        # 收据已终结，落盘期间被替代时只拒绝交付快照，不再追加 aborted。
        clock.check()
        if self._check_active is not None:
            self._check_active()
            clock.check()
        return replace(result, receipt_digest=audit.digest.hexdigest())

    def _collect(self, store: "Store", audit: _Receipt,
                 clock: _CollectionClock, check_round: Callable[[], None]) -> PackageRootSource:
        p = self._permit
        claimed = int(time.time())
        _record(audit, utc=claimed, **_claim_fields(p))
        clock.check(claimed)
        started = clock.check()

        def check(*, before_read: Callable[[], None] | None = None) -> RootProof:
            # 收据落盘期间可能已有新轮次安装，打开授权连接前再次核对。
            if self._check_active is not None:
                self._check_active()
            with store.read() as db:
                with _review_snapshot(db):
                    stamp = summary_scan_stamp(db, None, (), enabled=True, admin=True)
                    target, grant = require_scope(db, p.root_id, p.roots, auth_version=p.auth_version,
                                                  role="package", enabled=True, admin=True)
                    if (grant["account_generation"] != p.account_generation
                            or grant["granted_at"] > started):
                        raise PermissionError
                    clock.check()
                # 独立撤权可能被授权快照遮住，释放后在原连接核对并发提交。
                db.rollback()
                # 在事务外等待生命周期锁，让末次版本核对覆盖等待期间的撤权。
                if before_read is not None:
                    before_read()
                    clock.check()
                check_final_scan_version(db, stamp)
            # 关闭读连接期间也可能跨越许可期限或发生时钟回拨。
            clock.check()
            return target

        target = check()
        for root in p.roots:
            if (type(root) is not RootProof or type(root.root_id) is not int
                    or type(root.scope_id) is not int or root.scope_id != target.scope_id
                    or root.storage != target.storage or root.account_fingerprint != target.account_fingerprint
                    or type(root.chain) is not tuple):
                raise PermissionError
        _budgeted_targets(p)

        cache = {}
        observations = []
        for root in p.roots:
            parent = "0"
            rows = []
            for fid, name in zip(root.chain, root.path.split("/")[1:], strict=True):
                if fid not in cache:
                    sequence = len(cache) + 1
                    attempted = clock.check()
                    # 初验退出或遍历缓存期间轮次可能已失效，未开始的读取不计入尝试。
                    if self._check_active is not None:
                        self._check_active()
                    _record(audit, "attempt", utc=attempted, seq=sequence,
                            target=_digest([p.receipt_id, fid]))
                    try:
                        # 始终对照采集开始时的会话和版本，不能在两次读取间重建基准。
                        check_round()
                        check(before_read=self._before_read)
                        if self._check_active is not None:
                            self._check_active()
                        check_round()
                        clock.check()
                    except Exception:
                        _record(audit, "denied", seq=sequence)
                        raise
                    try:
                        item = self._read_id(fid)
                    except Exception:
                        _record(audit, "error", seq=sequence)
                        raise
                    returned = int(time.time())
                    _record(audit, "returned", utc=returned, seq=sequence)
                    clock.check(returned)
                    # 保留已返回计数，失效轮次不再发起下一次授权查询。
                    if self._check_active is not None:
                        self._check_active()
                    if (type(item) is not DirectoryMetadata or type(item.scope_id) is not int
                            or type(item.account_generation) is not int
                            or type(item.storage) is not str or type(item.account_fingerprint) is not str
                            or item.account_generation != p.account_generation
                            or item.scope_id != root.scope_id or item.storage != root.storage
                            or item.account_fingerprint != root.account_fingerprint or type(item.row) is not dict):
                        raise PermissionError
                    cache[fid] = item.row.copy()
                row = cache[fid]
                if (type(row.get("fn")) is not str
                        or str(_directory_id(row.get("fid"))) != fid
                        or str(_directory_id(row.get("pid"))) != parent
                        or type(row.get("fc")) not in (int, str) or str(row["fc"]) != "0"
                        or row.get("fn") != name):
                    raise PermissionError
                rows.append(row)
                parent = fid
            observations.append(NativeRootObservation(root.root_id, root.scope_id, root.storage,
                root.role, root.path, root.account_fingerprint, tuple(rows)))
        result = PackageRootSource(lookup=native_lookup(root_id=p.root_id,
            account_generation=p.account_generation, auth_version=p.auth_version,
            verified_at=started, expires_at=p.expires_at, roots=tuple(observations), verified=True))
        # 最终授权复核与采集共用时间下界，覆盖进入和退出读连接两侧。
        window = ProofWindow(start=clock.previous)
        check_round()
        with store.read() as db:
            with _review_snapshot(db):
                stamp = summary_scan_stamp(db, None, (), enabled=True, admin=True)
                result.resolve(db, p.root_id, enabled=True, admin=True, window=window)
                clock.check(window.start)
            # 采集完成前排除最终证明快照期间提交的撤权。
            db.rollback()
            check_final_scan_version(db, stamp)
        return result
