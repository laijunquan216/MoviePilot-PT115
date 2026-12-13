#!/bin/bash
source "$(dirname "$0")/env.sh"
w=$PWD/runtime/worker/1797112306143939212-g6auto/work
rev=${PT115_REV:-HEAD}
[[ $rev == HEAD || $rev =~ ^[0-9a-f]{40}$ ]]
git -C "$w" merge-base --is-ancestor "$rev" HEAD
sha=$(git -C "$w" rev-parse --short "$rev")
a=$PWD/runtime/accept96/$sha
[[ -d $a/project/tests ]]
exec 9>"$a/g7.lock"; flock -n 9
run(){
 label=$1; shift
 [[ ! -e $a/$label.ok ]] || return 0
 if docker run --rm --pull never --network none --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 -v "$a/project:/project:ro" -w /project/tests --entrypoint /opt/venv/bin/python3 ghcr.io/jxxghp/moviepilot:3.3.2 -B "$@" >"$a/$label.log" 2>&1; then
 sha256sum "$a/$label.log" >"$a/$label.ok"
 fi
}
run g7 -m unittest -v test_package_gold test_package_compare test_package_policy test_package_recommend test_package_plan test_package_review test_package_target test_package_root_source test_package_scope test_package_root_evidence test_cloud_scan test_cloud_verify
for n in 10000 100000;do run page-$n check_preview_scale.py "$n"; done
