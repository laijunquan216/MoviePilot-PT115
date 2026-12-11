"""将候选版运行文件及 NAS 工具打包到指定输出目录。"""
import hashlib
from pathlib import Path
import shutil
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

root = Path(__file__).resolve().parents[1]
plugin = root / "plugins.v3/pt115orchestrator"
destination = Path(sys.argv[1])
destination.mkdir(parents=True, exist_ok=True)
bundle = destination / "MoviePilot-PT115-v0.2.4-candidate.zip"
members = [root / "package.v3.json", *plugin.glob("*.py"),
           *(p for p in (plugin / "dist").rglob("*") if p.is_file())]
assert (plugin / "dist/assets/remoteEntry.js") in members
with ZipFile(bundle, "x") as archive:
    for source in sorted(members):
        name = source.relative_to(root).as_posix()
        info = ZipInfo(name, date_time=(2026, 12, 11, 0, 0, 0))
        info.external_attr = 0o100644 << 16
        archive.writestr(info, source.read_bytes(), compress_type=ZIP_DEFLATED, compresslevel=9)
with ZipFile(bundle) as archive:
    assert archive.testzip() is None
tool = destination / "pt115-nas-v024.sh"
shutil.copyfile(root / "tools" / tool.name, tool)
(destination / "SHA256SUMS").write_text("".join(
    f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in (bundle, tool)
))
