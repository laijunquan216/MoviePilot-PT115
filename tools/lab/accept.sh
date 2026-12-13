#!/bin/bash
source "$(dirname "$0")/env.sh"
d=$PWD/runtime/worker/1797112306143939212-g6auto
w=$d/work
rev=${PT115_REV:-HEAD}
[[ $rev == HEAD || $rev =~ ^[0-9a-f]{40}$ ]]
git -C "$w" merge-base --is-ancestor "$rev" HEAD
sha=$(git -C "$w" rev-parse --short "$rev")
a=$PWD/runtime/accept96/$sha
p=plugins.v3/pt115orchestrator
mkdir -p "$a"
exec 9>"$a/accept.lock"
flock -n 9
[[ $rev != HEAD || -z $(git -C "$w" status --porcelain) ]]
if [[ ! -e $a/project ]]; then
 mkdir "$a/staging"
 git -C "$w" archive "$rev" package.v3.json plugins.v3 tests | tar -xf - -C "$a/staging"
 mv "$a/staging" "$a/project"
fi
mkdir -p "$a"/{ui/node_modules,media,output}
for v in 3.3.0 3.3.2; do mkdir -p "$a/ui/$v" "$a/$v"/{state,screens}; done
mp=ghcr.io/jxxghp/moviepilot
pw=mcr.microsoft.com/playwright/python:v1.55.0-noble
run=(docker run --rm --pull never --network none --cap-drop ALL --security-opt no-new-privileges --pids-limit 512)
build(){
 "${run[@]}" -v "$L/ui/node_modules:/ui/node_modules:ro" -v "$a/ui:/out" -v "$a/project/tests:/project/tests:ro" -v "$a/project/$p:/source:ro" -v "$(realpath ../references/pt115-compat):/references/pt115-compat:ro" -w "/project/$p" node:22-bookworm-slim bash -ec '
 cp -r /source/. .; ln -s /ui/node_modules node_modules
 npm run build; mv dist first; npm run build; diff -qr first dist
 node ../../tests/check_feedback.mjs
 node ../../tests/check_package_preview.mjs
 for v in 3.3.0 3.3.2; do bash ../../tests/build_frontend_host.sh "$v" /ui /out/$v; done
 cp -r dist /out/built'
 mkdir -p "$a/repo/$p"
 cp "$a/project/package.v3.json" "$a/repo/"
 cp -r "$a/project/$p/"*.py "$a/repo/$p/"
 cp -r "$a/ui/built" "$a/repo/$p/dist"
}
contract(){
 "${run[@]}" -v "$a/project:/project:ro" -e PT115_HOST_REFERENCE=/app -e PT115_EXPECT_VERSION=v"$v" -w /app --entrypoint /bin/bash "$mp:$v" -ec '
 /opt/venv/bin/python3 -B /project/tests/check_host_contract.py
 cd /project/tests; /opt/venv/bin/python3 -B -m unittest -v test_g1_migration test_v025.EvidenceTests'
}
browser(){
 "${run[@]}" --shm-size=512m -v "$L/wheels:/deps:ro" -e PYTHONPATH=/deps -v "$a/ui:/ui:ro" -v "$L/ui/node_modules:/ui/node_modules:ro" -v "$a/$v/screens:/screens" -v "$a/project/tests:/project/tests:ro" -v "$a/ui/built:/project/$p/dist:ro" -e PT115_FRONTEND_HOST=/ui/$v -e PT115_FRONTEND_FONT=/ui/node_modules/@fontsource/noto-sans-sc -e PT115_SCREENSHOTS=/screens -e PT115_FIRST_SCREEN="$1" "$pw" python -B /project/tests/check_browser.py
}
media(){
 "${run[@]}" -v "$a/media:/media" -v "$a/output:/output" --entrypoint /bin/bash "$mp:3.3.2" -ec '
 cd /media
 ffmpeg -loglevel error -y -f lavfi -i testsrc2=size=320x180:rate=24 -f lavfi -i sine=frequency=440 -t 3 -c:v mpeg4 -c:a aac sample.mkv
 ffprobe -v error -show_entries stream=codec_name,width,height sample.mkv
 ffmpeg -loglevel error -y -i sample.mkv -frames:v 1 poster.jpg
 echo "<movie><title>PT115 synthetic</title></movie>" >sample.nfo
 printf "1\n00:00:00,000 --> 00:00:01,000\nPT115\n" >sample.srt
 echo /media/sample.mkv >/output/sample.strm'
}
offline(){
 "${run[@]}" -v "$a/project:/project:ro" "${history[@]}" -w /project --entrypoint /opt/venv/bin/python3 "$mp:3.3.2" -B "$@"
}
history=()
scale(){ offline tests/check_package_scale.py "$1" --manual-pause; }
matrix(){ local -a history=(-v "$w/.git:/history:ro" -e GIT_DIR=/history -e GIT_WORK_TREE=/project); offline tests/check_upgrade_matrix.py; }
step(){
 local label=$1; shift
 if [[ -f $a/$label.ok ]]; then sha256sum -c "$a/$label.ok"; return; fi
 echo "$(date +%s) $label" >>"$a/events"
 set +e
 (set -e; "$@") >"$a/$label.log" 2>&1
 rc=$?
 set -e
 echo "$(date +%s) $label $rc" >>"$a/events"
 if ((rc==0)); then sha256sum "$a/$label.log" >"$a/$label.ok"; fi
}
if [[ ${1:-} == browser ]]; then
 base=$PWD/runtime/accept96/2f7af2e
 git -C "$w" diff --exit-code 2f7af2e HEAD -- plugins.v3 package.v3.json tests/frontend_host.mjs tests/build_frontend_host.sh
 sha256sum -c "$base/build.ok"
 cp -rn "$base/ui/." "$a/ui/"
 for v in 3.3.0 3.3.2; do step perf-$v browser 1; done
 for v in 3.3.0 3.3.2; do step browser-$v browser 0; done
 exit 0
fi
step build build
for v in 3.3.0 3.3.2; do step contract-$v contract; done
if [[ ${1:-} != ui ]]; then step media media; fi
if [[ -f $a/build.ok ]]; then
 for v in 3.3.0 3.3.2; do step browser-$v browser 0; step perf-$v browser 1; done
fi
if [[ ${1:-} == ui ]]; then exit 0; fi
step matrix matrix
for count in 10000 100000; do step scale-$count scale "$count"; done
