"""构建并校验 MoviePilot-PT115 v0.8.0 正式候选包及 SHA256 清单。"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

EXPECTED_VERSION = "0.9.63"
FORBIDDEN_PARTS = {"__pycache__", "node_modules", "runtime", ".git"}
FORBIDDEN_SUFFIXES = {".pyc", ".pyo", ".sqlite", ".sqlite3", ".db", ".log"}


def verify_version_consistency(root: Path) -> str:
    pkg_v3 = json.loads((root / "package.v3.json").read_text(encoding="utf-8"))
    v3_ver = pkg_v3["PT115Orchestrator"]["version"]
    pkg_json = json.loads((root / "plugins.v3/pt115orchestrator/package.json").read_text(encoding="utf-8"))
    fe_ver = pkg_json["version"]
    lock_json = json.loads((root / "plugins.v3/pt115orchestrator/package-lock.json").read_text(encoding="utf-8"))
    lock_ver = lock_json.get("version", "")
    lock_root_ver = ((lock_json.get("packages") or {}).get("") or {}).get("version", "")
    init_text = (root / "plugins.v3/pt115orchestrator/__init__.py").read_text(encoding="utf-8")
    match = re.search(r'plugin_version\s*=\s*"([^"]+)"', init_text)
    py_ver = match.group(1) if match else ""
    if not (v3_ver == fe_ver == lock_ver == lock_root_ver == py_ver == EXPECTED_VERSION):
        raise ValueError(
            f"版本不一致: package.v3.json={v3_ver}, package.json={fe_ver}, "
            f"package-lock.json={lock_ver}/{lock_root_ver}, __init__.py={py_ver}"
        )
    return v3_ver


def build_candidate(root: Path, destination: Path, *, dist_dir: Path | None = None) -> dict:
    version = verify_version_consistency(root)
    plugin_dir = root / "plugins.v3/pt115orchestrator"
    source_dist = dist_dir or (plugin_dir / "dist")
    if not (source_dist / "assets/remoteEntry.js").is_file():
        raise FileNotFoundError(f"缺少前端构建入口: {source_dist / 'assets/remoteEntry.js'}")

    entries: list[tuple[str, Path]] = [("package.v3.json", root / "package.v3.json")]
    for py_file in sorted(plugin_dir.glob("*.py")):
        entries.append((f"plugins.v3/pt115orchestrator/{py_file.name}", py_file))
    for asset in sorted(p for p in source_dist.rglob("*") if p.is_file()):
        rel = asset.relative_to(source_dist).as_posix()
        entries.append((f"plugins.v3/pt115orchestrator/dist/{rel}", asset))

    for arcname, source in entries:
        parts = set(Path(arcname).parts)
        if parts & FORBIDDEN_PARTS or source.suffix.lower() in FORBIDDEN_SUFFIXES:
            raise ValueError(f"候选包包含禁止文件: {arcname}")
        if "telegram" in arcname.lower() or "secret" in arcname.lower() or "codex-session" in arcname.lower():
            raise ValueError(f"候选包包含疑似敏感或非交付文件: {arcname}")

    destination.mkdir(parents=True, exist_ok=True)
    bundle_name = f"MoviePilot-PT115-v{version}-candidate.zip"
    bundle_path = destination / bundle_name
    if bundle_path.exists():
        bundle_path.unlink()

    file_hashes: dict[str, str] = {}
    with ZipFile(bundle_path, "x") as archive:
        for arcname, source in sorted(entries, key=lambda pair: pair[0]):
            raw = source.read_bytes()
            file_hashes[arcname] = hashlib.sha256(raw).hexdigest()
            info = ZipInfo(arcname, date_time=(2026, 12, 19, 0, 0, 0))
            info.external_attr = 0o100644 << 16
            archive.writestr(info, raw, compress_type=ZIP_DEFLATED, compresslevel=9)

    with ZipFile(bundle_path, "r") as archive:
        if archive.testzip() is not None:
            raise RuntimeError("候选包 ZIP 完整性校验失败")

    bundle_sha256 = hashlib.sha256(bundle_path.read_bytes()).hexdigest()
    sha_path = destination / f"{bundle_name}.sha256"
    sha_path.write_text(f"{bundle_sha256}  {bundle_name}\n", encoding="utf-8")

    manifest = {
        "version": version,
        "bundle": bundle_name,
        "sha256": bundle_sha256,
        "size_bytes": bundle_path.stat().st_size,
        "file_count": len(file_hashes),
        "files": file_hashes,
    }
    manifest_path = destination / f"MoviePilot-PT115-v{version}-candidate.manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 PT115 v0.6.0 正式候选包")
    parser.add_argument("destination", type=Path, help="输出目录")
    parser.add_argument("--dist", type=Path, default=None, help="可选的新鲜前端 dist 目录")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    manifest = build_candidate(root, args.destination, dist_dir=args.dist)
    print(json.dumps({k: v for k, v in manifest.items() if k != "files"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
