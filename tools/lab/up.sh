source "$(dirname "$0")/env.sh"
mkdir -p "$L/state"
docker run -d --name "${name:-pt115-mp}" --network none --cap-drop ALL --security-opt no-new-privileges --pids-limit 512  -v "${root:-$L}/state:/config" -v "${root:-$L}/repo:/repo:ro" -w /app  -e PLUGIN_LOCAL_REPO_PATHS=/repo -e PLUGIN_MARKET= -e PLUGIN_STATISTIC_SHARE=false  -e AUTO_UPDATE_RESOURCE=false -e MOVIEPILOT_AUTO_UPDATE=false -e PYTHONPATH=/app  --entrypoint /opt/venv/bin/python3 ghcr.io/jxxghp/moviepilot@sha256:62a519e804812af0d30f91d294fd28b13930b34aef0578620a8893f19a5d6831 -B app/main.py
