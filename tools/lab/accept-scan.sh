#!/bin/bash
source "$(dirname "$0")/env.sh"
a=$PWD/runtime/accept96/6f8cdda
for v in 3.3.0 3.3.2; do
 b=$(mktemp -d "$a/$v/scan.XXXXXXXX")
 n=pt115-scan-${v//./}-${b##*.}
 docker run -d --name "$n" --network none --pull never --cap-drop ALL --security-opt no-new-privileges -v "$b:/fixture" -v "$a/project:/project:ro" -v "$PWD/tools/lab/accept-scan.py:/scan.py:ro" -e PYTHONPATH=/project/tests -w /project/tests --entrypoint /opt/venv/bin/python3 ghcr.io/jxxghp/moviepilot:$v -B /scan.py
 for _ in {1..20}; do [[ ! -f $b/ready ]] || break; sleep 1; done
 if [[ -f $b/ready ]]; then
  docker restart -t 3 "$n"
  code=$(timeout 60 docker wait "$n")
  echo "exit $code" > "$b/result"
 fi
 docker logs "$n" >"$b/scan.log" 2>&1
 tail -5 "$b/scan.log"
done
