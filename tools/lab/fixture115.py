"""Local synthetic tree, manifest stays outside the upload directory."""
import hashlib
from pathlib import Path
import sys
import zipfile

src,out=map(Path,sys.argv[1:])
movie="PT115.Synthetic.2026"
items={}
for ext in ("mkv","srt","nfo"):
    data=(src/("sample."+ext)).read_bytes()
    items[f"Packages/{movie}/{movie}.{ext}"]=data
items[f"Packages/{movie}/poster.jpg"]=(src/"poster.jpg").read_bytes()
items[f"Library/{movie}/{movie}.mkv"]=items[f"Packages/{movie}/{movie}.mkv"]
for i in range(1,202):
    items[f"Packages/Pagination/fixture-{i:03}.txt"]=f"PT115 synthetic page row {i:03}\n".encode()
with zipfile.ZipFile(out/"fixture.zip","x",compression=zipfile.ZIP_DEFLATED) as z:
    for name,value in items.items():
        z.writestr("PT115-Test/"+name,value)
    z.writestr("LOCAL-ONLY.tsv","path\tsize\tsha1\n"+"".join(
        f"{name}\t{len(value)}\t{hashlib.sha1(value).hexdigest()}\n" for name,value in items.items()))
with zipfile.ZipFile(out/"fixture.zip") as z:
    assert z.testzip() is None and len(z.namelist())==207
    assert all(z.read("PT115-Test/"+k)==v for k,v in items.items())
print("206 files + local manifest",hashlib.sha256((out/"fixture.zip").read_bytes()).hexdigest())
