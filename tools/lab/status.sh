set -eu
cd "$(dirname "$0")/../.."
git status -sb
git log -1 --oneline
if [[ -f runtime/lab/latest ]]; then
    report=$(cat runtime/lab/latest)
    [[ $report == "$PWD"/runtime/lab/reports/* ]]
    echo "$report"
    cat "$report/commit" "$report/progress"
    find "$report" -maxdepth 1 -name '*.png' | wc -l
fi
