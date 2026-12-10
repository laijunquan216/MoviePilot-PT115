#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
version=${1:?需要官方前端版本}
runtime=${2:?需要隔离的 npm 依赖目录}
output=${3:?需要输出目录}
source=$(realpath "$repo/../references/pt115-compat/MoviePilot-Frontend-v$version/src")
export NODE_PATH="$runtime/node_modules"
style_guard=false
if [[ -f "$source/utils/pluginStyleGuard.ts" ]]; then
    style_guard=true
fi
"$repo/plugins.v3/pt115orchestrator/node_modules/.bin/esbuild" "$repo/tests/frontend_host.mjs" \
    --bundle --format=esm "--alias:@=$source" --define:process.env.NODE_ENV='"production"' \
    "--define:PT115_HOST_STYLE_GUARD=$style_guard" "--outfile=$output/host.js"
