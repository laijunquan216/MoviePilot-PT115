#!/bin/bash
source "$(dirname "$0")/env.sh"
w=$PWD/runtime/worker/1797112306143939212-g6auto/work
rev=${PT115_REV:-HEAD}
[[ $rev == HEAD || $rev =~ ^[0-9a-f]{40}$ ]]
git -C "$w" merge-base --is-ancestor "$rev" HEAD
sha=$(git -C "$w" rev-parse --short "$rev")
a=$PWD/runtime/accept96/$sha
[[ -e $a/build.ok ]]
exec 9>"$a/live.lock"; flock -n 9
for v in 3.3.0 3.3.2; do
 n=pt115-accept-${sha}-${v//./}
 b=$a/$v
 [[ ! -f $b/live.ok ]] || continue
 set +e
 (
 set -e
 if ! docker inspect "$n" >/dev/null 2>&1; then
 docker run -d --name "$n" --pull never --network none --cap-drop ALL --security-opt no-new-privileges --pids-limit 512 -v "$b/state:/config" -v "$a/repo:/repo:ro" -w /app -e PLUGIN_LOCAL_REPO_PATHS=/repo -e PLUGIN_MARKET= -e PLUGIN_STATISTIC_SHARE=false -e AUTO_UPDATE_RESOURCE=false -e MOVIEPILOT_AUTO_UPDATE=false -e PYTHONPATH=/app --entrypoint /opt/venv/bin/python3 ghcr.io/jxxghp/moviepilot:$v -B app/main.py
 fi
 [[ $(docker inspect -f '{{.HostConfig.NetworkMode}}' "$n") == none ]]
 if [[ $(docker inspect -f '{{.State.Running}}' "$n") != true ]]; then docker start "$n"; fi
 if [[ ! -f $b/installed ]]; then
 docker exec -i "$n" python3 -B - install <tools/lab/api.py
 touch "$b/installed"
 fi
 cat tools/lab/api.py tools/lab/accept-api.py | docker exec -i "$n" python3 -B - reload
 docker restart -t 25 "$n"
 cat tools/lab/api.py tools/lab/accept-api.py | docker exec -i "$n" python3 -B - check
 cat tools/lab/api.py tools/lab/accept-permissions.py | docker exec -i "$n" python3 -B - check
 docker stats --no-stream --format '{{.CPUPerc}} {{.MemUsage}} {{.PIDs}}' "$n"
 docker run --rm --pull never --network container:"$n" --shm-size=512m -v "$L/wheels:/deps:ro" -e PYTHONPATH=/deps -v "$PWD/runtime/g6-cpa/$v/public:/public:ro" -v "$b/state/.lab-password:/password:ro" -v "$b/screens:/out" -i mcr.microsoft.com/playwright/python:v1.55.0-noble python -B - <tools/lab/accept-browser.py
 ) >"$b/live.log" 2>&1
 rc=$?
 set -e
 echo "$(date +%s) live-$v $rc" >>"$a/events"
 if ((rc==0)); then sha256sum "$b/live.log" >"$b/live.ok"; fi
done
