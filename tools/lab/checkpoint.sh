# 从当前 Codex 会话调用。仅变更实验室的额度标记，不终止在途事务。
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
mkdir -p runtime/lab
exec 7>runtime/lab/quota.lock
flock 7
marker=runtime/lab/quota.paused
code=0
result=$(python3 -IB tools/lab/quota.py) || code=$?
printf '%s\n' "$result"
case "$code" in
    75)
        if [[ ! -e $marker ]]; then
            printf '%s\n' "$result" >"$marker"
            event=pause
        fi ;;
    0)
        if [[ -f $marker ]]; then
            mv "$marker" "runtime/lab/quota.resumed.$(date -u +%s)"
            event=resume
        fi ;;
    *) echo '额度未知，无法据此确认恢复' >&2; exit 2 ;;
esac
if [[ -n ${event:-} && -f runtime/telegram.json ]]; then
    timeout 12 python3 -IB tools/lab/notify.py "$event" quota || echo "Telegram 额度通知失败" >&2
fi
exit "$code"
