source "$(dirname "$0")/env.sh"
exec 9>"$L/drill.lock"
flock -n 9
b=$(mktemp -d "$L/backup.XXXXXXXX")
echo "$b"
name=pt115-drill-${b##*.}
check() { docker exec -i "$1" python3 -B - "$2" <tools/lab/api.py; }
resume() {
    docker start pt115-mp
    check pt115-mp check
}
trap resume EXIT
docker stop -t 45 pt115-mp
cp -a "$L/state" "$L/repo" "$b/"
(cd "$b"; find state repo -type f -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)
root=$(mktemp -d "$L/trial.XXXXXXXX")
restore() {
    (cd "$b"; sha256sum --quiet -c SHA256SUMS)
    cp -a "$b/state" "$b/repo" "$root/"
    (cd "$root"; sha256sum --quiet -c "$b/SHA256SUMS")
}
restore
sed -i 's/"0\.2\.5\.2"/"0.2.5.99"/' "$root/repo/package.v3.json" "$root/repo/plugins.v3/pt115orchestrator/__init__.py"
name=$name root=$root bash tools/lab/up.sh
trap 'docker stop -t 45 "$name"; resume' EXIT
check "$name" install
python3 tools/lab/db.py "$root/state" 0.2.5.99
docker stop -t 45 "$name"
trap resume EXIT
# 注入仅针对试验副本的收据不匹配，保留失败现场。
if python3 tools/lab/db.py "$root/state" 0.2.5.2 2>/dev/null; then exit 1; fi
echo '版本不符，恢复完整快照'
root=$(mktemp -d "$L/recovered.XXXXXXXX")
restore
name=$name-back
name=$name root=$root bash tools/lab/up.sh
trap 'docker stop -t 45 "$name"; resume' EXIT
check "$name" check
python3 tools/lab/db.py "$root/state" 0.2.5.2
docker stop -t 45 "$name"
trap resume EXIT
