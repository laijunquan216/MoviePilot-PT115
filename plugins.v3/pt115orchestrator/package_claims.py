"""为单个空间内已选电影组计算模拟占用键。不取得占用，不认定已入库。"""

from dataclasses import dataclass, field
import hashlib
import json
import unicodedata
from typing import TYPE_CHECKING, Mapping

from .cloud_index import SHA1, bounded_int
from .package_groups import _CUT_MARKERS, _TRANSFER_MARKERS
from .package_identity import MovieEvidence, compare

if TYPE_CHECKING:
    from .package_compare import GroupEvidence


@dataclass(frozen=True, order=True)
class ClaimKey:
    scope_id: int
    account_generation: int
    kind: str
    fingerprint: str = field(repr=False)


def movie_path_claim(space: tuple[int, int], target_path: str) -> ClaimKey:
    """受信调用方提供空间内单个电影组的影子目标。只保留指纹，不访问文件系统。"""
    if type(target_path) is not str or not 0 < len(target_path) <= 4096:
        raise ValueError("模拟目标路径无效")
    path = unicodedata.normalize("NFKC", target_path).casefold()
    parts = path.split("/")
    if (len(parts) > 128 or any(unicodedata.category(c).startswith("C") or c in "\\:%?#"
                               for c in path)
            or any(not part or part != part.strip() or part.endswith(".")
                   or len(part.encode("utf-8")) > 255 for part in parts)
            or len(path.encode("utf-8")) > 4096):
        raise ValueError("模拟目标须为安全的空间相对路径")
    payload = json.dumps(["pkg-claim-v1", "path", path], separators=(",", ":"))
    return ClaimKey(*space, "path", hashlib.sha256(payload.encode("ascii")).hexdigest())


def _positive(value: int) -> bool:
    return bounded_int(value) is not None and value > 0


def claim_fingerprint(kind: str, *parts: str | int) -> str:
    payload = json.dumps(["pkg-claim-v1", kind, *parts], separators=(",", ":"))
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def movie_claims(space: tuple[int, int], selected: tuple[tuple["GroupEvidence", MovieEvidence], ...],
                 digests: Mapping[tuple[int, int], str]) -> tuple[ClaimKey, ...]:
    """调用方在同一只读快照核实范围、版本标记和可信摘要，按内部对象及修订 ID 提供摘要。

    只接收已选组合。共享附件和多组同一版本在计划内只占一次，任一缺证拒绝整批。
    """
    if not isinstance(space, tuple) or len(space) != 2 or not all(map(_positive, space)) or not selected:
        raise ValueError("缺少空间、账号代次或选中组")
    keys = set()
    seen = set()
    objects = {}
    sizes = {}

    def add(kind: str, *parts: str | int) -> None:
        keys.add(ClaimKey(*space, kind, claim_fingerprint(kind, *parts)))

    for group, source in selected:
        key = group.snapshot_id, group.anchor_id
        if (group.reasons or not all(map(_positive, key)) or key in seen
                or not _positive(source.snapshot_id) or not _positive(source.object_id)
                or key != (source.snapshot_id, source.object_id)):
            raise ValueError("电影组重复、待审或身份绑定有误")
        seen.add(key)
        work = compare(source.candidates).work_key
        if (not work or work[1] != "movie" or source.cut not in _CUT_MARKERS
                or source.transfer not in _TRANSFER_MARKERS):
            raise ValueError("电影身份或版本证据不足")
        add("version", *work, source.cut, source.transfer)

        members = set()
        for role, file in group.members:
            obj, rev = file.object_id, file.revision_id
            if (not _positive(obj) or not _positive(rev) or obj in members
                    or group.snapshot_id not in file.snapshot_ids
                    or role not in ("primary", "subtitle", "audio")
                    or (role == "primary") != (obj == group.anchor_id)):
                raise ValueError("文件归属无效")
            members.add(obj)
            digest = digests.get((obj, rev))
            size = bounded_int(file.verified_size)
            if (file.status not in ("exact", "no_package_match") or size is None
                    or not isinstance(digest, str) or not SHA1.fullmatch(digest)):
                raise ValueError("缺少可信文件内容证据")
            digest = digest.lower()
            if (objects.setdefault(obj, rev) != rev or sizes.setdefault(digest, size) != size):
                raise ValueError("文件修订或摘要大小冲突")
            add("content", digest, size)
        if group.anchor_id not in members:
            raise ValueError("缺少电影主体")
    return tuple(sorted(keys))
