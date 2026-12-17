#!/bin/bash
set -euo pipefail
umask 077
export XDG_RUNTIME_DIR=/run/user/$(id -u)
test "$(id -un)" = codexdev
test "$(hostname)" = qaz-1
test "$(loginctl show-user codexdev -p Linger --value)" = yes
root=$(realpath "$(dirname "$0")/../..")
test "$(dirname "$PWD")" = "$root/runtime"
unit=$(python3 -IB -c 'import json;print(json.load(open("task.json"))["unit"])')
[[ "$unit" =~ ^pt115-v[0-9]+-[a-z0-9-]+$ ]]
exec systemd-run --user --unit="$unit" --working-directory="$PWD" --property=Restart=on-failure --property=RestartSec=20 --property=StartLimitIntervalSec=3600 --property=StartLimitBurst=3 --property=KillMode=control-group --property=TimeoutStopSec=30 --property=StandardInput=null --property=UMask=0077 --property=Nice=5 --setenv=PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" --setenv=TZ=Asia/Shanghai /usr/bin/python3 -IB "$root/tools/worker/guardian.py"
