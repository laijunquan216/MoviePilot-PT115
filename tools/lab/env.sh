set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
[[ $(hostname) == qaz-1 && $(id -un) == codexdev && $PWD == /home/codexdev/mp-dev/pt115-workspace/MoviePilot-PT115 ]]
L=$PWD/runtime/lab
export PATH="$L/bin:/usr/sbin:$PATH" XDG_RUNTIME_DIR=/run/user/$(id -u)/pt115 DOCKER_CONFIG="$L/client"
unset DOCKER_CONTEXT DOCKER_TLS_VERIFY
mkdir -p "$XDG_RUNTIME_DIR" "$DOCKER_CONFIG"
export DOCKER_HOST=unix://$XDG_RUNTIME_DIR/docker.sock
