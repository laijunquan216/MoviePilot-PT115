# Appended to the isolated api.py login harness, never takes external credentials.
from urllib.error import HTTPError
from time import perf_counter
password_file=Path("/config/.fixture-viewer")
if not password_file.exists():
    with password_file.open("x") as f:
        password_file.chmod(0o600)
        f.write(secrets.token_hex(18)+"!1")
    api("/user/",dict(name="fixtureviewer",password=password_file.read_text(),is_superuser=False,is_active=True))
samples=[]
for i in range(20):
    start=perf_counter()
    api(path+"/status")
    samples.append(round((perf_counter()-start)*1000,3))
print("status HTTP 200 ms",sorted(samples))
token=api("/login/access-token",urlencode(dict(username="fixtureviewer",password=password_file.read_text())).encode())["access_token"]
for suffix in ("/status","/packages/preview?root_id=1"):
    try:
        api(path+suffix)
    except HTTPError as exc:
        print("viewer",suffix,exc.code)
        assert exc.code==403
    else:
        raise AssertionError("ordinary user allowed")
