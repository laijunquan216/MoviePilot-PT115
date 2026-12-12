source "$(dirname "$0")/env.sh"
if [[ ! -x $L/bin/docker ]]; then
    mkdir -p "$L/bin"
    (
        cd "$L"
        for f in docker-29.10.2.tgz docker-rootless-extras-29.10.2.tgz; do
            curl -fsSLO "https://download.docker.com/linux/static/stable/x86_64/$f"
        done
        sha256sum -c <<'HASH'
6813af07af22b513006ef8c5a06ce9de8e19342274fdd300999ebd11ef5501d9 *docker-29.10.2.tgz
6d5c1ca19b94d47a7fe07af0156fb1a228728880d2a45baaa013afa39bf2d200 *docker-rootless-extras-29.10.2.tgz
HASH
        for f in docker-29.10.2.tgz docker-rootless-extras-29.10.2.tgz; do
            tar xzf "$f" --strip-components=1 -C bin
        done
    )
fi
if ! docker info >/dev/null 2>&1; then
    nohup bash tools/lab/daemon.sh </dev/null >"$L/daemon.log" 2>&1 &
    for _ in {1..30}; do docker info >/dev/null 2>&1 && break; sleep 1; done
fi
docker info --format '{{.SecurityOptions}}' | grep -w rootless
if ! docker inspect pt115-mp >/dev/null 2>&1; then
    if [[ ! -d $L/repo ]]; then
        tmp=$(mktemp -d "$L/base.XXXXXXXX")
        python3 -B tools/build-v025-candidate.py "$tmp"
        (cd "$tmp"; echo 'e4012c9fc59c3657dd690932127c69134e2a70b82613c0f3aa5335203934c588  SHA256SUMS' | sha256sum -c -; sha256sum -c SHA256SUMS)
        python3 -m zipfile -e "$tmp"/*.zip "$tmp/repo"
        mv "$tmp/repo" "$L/repo"
    fi
    bash tools/lab/up.sh
elif [[ $(docker inspect -f '{{.State.Running}}' pt115-mp) != true ]]; then
    docker start pt115-mp
fi
[[ $(docker inspect -f '{{.HostConfig.NetworkMode}}' pt115-mp) == none ]]
mode=check
[[ -e $L/state/plugins/PT115Orchestrator/pt115.sqlite3 ]] || mode=install
docker exec -i pt115-mp python3 -B - "$mode" <tools/lab/api.py
python3 tools/lab/db.py "$L/state" 0.2.5.2
