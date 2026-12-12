"""仅经 docker exec 在离线测试容器内运行。"""
import json
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import URLError

plugin = "PT115Orchestrator"
token = ""
password = Path("/config/.lab-password")


def api(path, body=None, method=None):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if isinstance(body, dict):
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    req = Request("http://127.0.0.1:3001/api/v1" + path, body, headers, method=method)
    with urlopen(req, timeout=60) as response:
        result = json.load(response)
    if isinstance(result, dict) and "success" in result:
        if not result["success"]:
            raise RuntimeError(path.split("?")[0] + " failed")
        return result.get("data")
    return result


for _ in range(90):
    try:
        init = api("/login/initialization")
        break
    except URLError:
        time.sleep(1)
else:
    raise RuntimeError("MoviePilot unavailable")
if not init["initialized"]:
    with password.open("w") as out:
        password.chmod(0o600)
        out.write(secrets.token_hex(18) + "!1")
    api("/login/initialization", dict(username="labadmin", password=password.read_text(),
                                      confirm_password=password.read_text(), api_key=secrets.token_hex(24)))
token = api("/login/access-token", urlencode(dict(username="labadmin", password=password.read_text())).encode())["access_token"]
path = "/plugin/" + plugin
if sys.argv[1] == "install":
    source = "local://" + plugin + "?path=%2Frepo&version=v3"
    api("/plugin/install/" + plugin + "?" + urlencode({"repo_url": source}))
    api(path, dict(enabled=True, downloaders="lab-only", history_enabled=True, qb_enabled=False, upload_enabled=False,
                   cloud_enabled=False, cloud_strm_probe=False), "PUT")
status = api(path + "/status")
print(status.get("status"), status.get("remote_probe_policy"))
assert status["remote_probe_policy"] == "disabled_unverified_redirect"
assert status["status"] == "configured" and api(path)["cloud_strm_probe"] is False
