#!/bin/bash
source "$(dirname "$0")/env.sh"
a=$PWD/runtime/accept96/2f7af2e
exec 9>"$a/soak.lock"; flock -n 9
for i in {1..25}; do
 for v in 3.3.0 3.3.2; do
  n=pt115-accept-2f7af2e-${v//./}
  [[ $(docker inspect -f '{{.HostConfig.NetworkMode}}' "$n") == none ]]
  if timeout 100 docker exec -i "$n" python3 -B - check <tools/lab/api.py >/dev/null 2>&1; then
   echo "$(date +%s) $v $i OK $(docker inspect -f '{{.RestartCount}} {{.State.Health.Status}}' "$n")" >>"$a/soak.log"
  else
   echo "$(date +%s) $v $i FAILED" >>"$a/soak.log"
   python3 -B - "$v" <<'PY'
import sys
sys.path.insert(0,"tools/worker")
import outbox
outbox.enqueue("soak/"+sys.argv[1],"PT115 · 隔离宿主 "+sys.argv[1]+" 持续状态检查异常，详见 soak.log。")
PY
  fi
 done
 if ((i<25)); then sleep 300; fi
done
