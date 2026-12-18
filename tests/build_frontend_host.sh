#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
version=${1:?需要官方前端版本}
runtime=${2:?需要隔离的 npm 依赖目录}
output=${3:?需要输出目录}
source="$repo/../references/pt115-compat/MoviePilot-Frontend-v$version/src"
esbuild="$repo/plugins.v3/pt115orchestrator/node_modules/.bin/esbuild"
if [[ ! -x "$esbuild" ]]; then
    printf '缺少隔离的 esbuild 工具，请先安装插件 npm 依赖\n' >&2
    exit 127
fi
if [[ ! -d "$source" ]]; then
    printf '缺少官方前端参考源码: %s\n' "$(realpath -m "$source")" >&2
    exit 127
fi
export NODE_PATH="$runtime/node_modules"
style_guard=false
if [[ -f "$source/utils/pluginStyleGuard.ts" ]]; then
    style_guard=true
fi
"$esbuild" "$repo/tests/frontend_host.mjs" \
    --bundle --format=esm "--alias:@=$source" --define:process.env.NODE_ENV='"production"' \
    "--define:PT115_HOST_STYLE_GUARD=$style_guard" "--outfile=$output/host.js"
