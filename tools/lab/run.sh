source "$(dirname "$0")/env.sh"
mkdir -p "$L/reports"
exec 8>"$L/run.lock"
flock -n 8
run=$(mktemp -d "$L/reports/$(date -u +%Y%m%dT%H%M%SZ).XXXXXXXX")
echo "$run"
echo "$run" >"$L/latest.tmp"
mv "$L/latest.tmp" "$L/latest"
stage=setup
notify() {
    [[ -f runtime/telegram.json ]] || return 0
    timeout 12 python3 -IB tools/lab/notify.py "$1" "$stage" 2>>"$run/telegram.log" ||
        echo "telegram delivery failed $stage" >>"$run/progress"
    return 0
}
finish() {
    code=$?
    echo "$stage exit=$code" >>"$run/progress"
    if ((code)); then notify failed; else notify passed; fi
    exit "$code"
}
trap finish EXIT
notify start
step() {
    stage=$1
    shift
    echo "$stage started" >>"$run/progress"
    "$@" >"$run/$stage.log" 2>&1
    echo "$stage passed" >>"$run/progress"
    case "$stage" in live|recovery|contract) notify passed ;; esac
}
git rev-parse HEAD >"$run/commit"
step python python3 -B -m unittest discover -s tests
step bundle python3 -B tools/build-v025-candidate.py "$run/package"
(cd "$run/package"; sha256sum -c SHA256SUMS)
step baseline bash tools/lab/start.sh
if [[ ! -x $L/ui/node_modules/.bin/vite || ! -d $L/wheels/playwright ]]; then
    step dependencies bash tools/lab/deps.sh
fi
if [[ ${1:-} == g1 ]]; then
    step matrix python3 -B tests/check_upgrade_matrix.py
    step contract bash tools/lab/g1.sh
fi
step live bash tools/lab/live.sh "$run"
step browser bash tools/lab/ui.sh "$run"
if [[ ${1:-} == drill ]]; then step recovery bash tools/lab/drill.sh; fi
step database python3 tools/lab/db.py "$L/state" 0.2.5.2
step logs python3 -B tools/lab/logs.py "$L/state/logs/moviepilot.log"
stage=complete
cat "$run/progress"
