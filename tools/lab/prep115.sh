#!/bin/bash
# 只准备全新断网实例。已有实例不自动重装，不读取或刷新任何 115 凭据。
source "$(dirname "$0")/env.sh"
r=$PWD/runtime/real115
a=$PWD/runtime/accept96/6105afe
mp=ghcr.io/jxxghp/moviepilot:3.3.2
docker info --format '{{.SecurityOptions}}' |grep -qw rootless
[[ -f $a/3.3.2/live.ok && -f $a/build.ok ]]
[[ ! -e $r/state/user.db && ! -S $r/bridge/ui.sock ]]
! docker inspect pt115-real-prep >/dev/null 2>&1 || exit 1
mkdir -p "$r"/{state,bridge,fixtures}
python3 -B tools/lab/fixture115.py "$a/media" "$r/fixtures"
docker run -d --name pt115-real-prep --pull never --network none --log-driver none --cap-drop ALL --security-opt no-new-privileges --pids-limit 512 -v "$r/state:/config" -v "$a/repo:/repo:ro" -w /app -e PLUGIN_LOCAL_REPO_PATHS=/repo -e PLUGIN_MARKET= -e PLUGIN_STATISTIC_SHARE=false -e AUTO_UPDATE_RESOURCE=false -e MOVIEPILOT_AUTO_UPDATE=false -e PYTHONPATH=/app --entrypoint /opt/venv/bin/python3 "$mp" -B app/main.py
[[ $(docker inspect -f '{{.HostConfig.NetworkMode}}' pt115-real-prep) == none ]]
docker exec -i pt115-real-prep python3 -B - install <tools/lab/api.py
cat tools/lab/api.py tools/lab/prep-storage.py |docker exec -i pt115-real-prep python3 -B - check
chmod 600 "$r"/state/{user.db*,app.env,logs/*.log}
docker run -d --name pt115-prep-ui --pull never --network container:pt115-real-prep --log-driver none --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 64 --tmpfs /tmp:rw,noexec,nosuid,size=32m -v "$r/bridge:/bridge" -v "$r/fixtures:/sample:ro" -v "$PWD/tools/lab/prep-ui.py:/prep.py:ro" --entrypoint /opt/venv/bin/python3 "$mp" -B /prep.py
for i in {1..20}; do [[ ! -S $r/bridge/ui.sock ]] || break; sleep 1; done
[[ -S $r/bridge/ui.sock ]]
XDG_RUNTIME_DIR=/run/user/$(id -u) systemd-run --user --unit=pt115-prep-web --socket-property=ListenStream=127.0.0.1:19115 /usr/lib/systemd/systemd-socket-proxyd "$r/bridge/ui.sock"
