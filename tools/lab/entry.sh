source "$(dirname "$0")/env.sh"
old=plugins.v3/pt115orchestrator/dist/assets/remoteEntry.js
new=$L/ui/built/assets/remoteEntry.js
if ! cmp -s "$old" "$new"; then
    echo '联邦入口与签入版本不同，仅接受已验证的 r2 构建组合'
    sha256sum -c <<HASH
fe98389258cd6276f0cc7ada473954c1877bde3faf1e678cd57621fdfe27dda6  $old
af003e42ad6102434a8989ab2fd362687437fc6884e2feda487a3d722d5e62ec  $new
HASH
fi
