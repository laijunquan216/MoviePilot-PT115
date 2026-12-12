source "$(dirname "$0")/env.sh"
out=${1:-$L/screens}
mkdir -p "$out"
[[ $(docker inspect -f '{{.HostConfig.NetworkMode}}' pt115-mp) == none ]]
[[ -f "$L/public/index.html" ]] || docker cp pt115-mp:/public "$L/public"
docker run --rm --network container:pt115-mp --shm-size=512m  -v "$L/wheels:/deps:ro" -e PYTHONPATH=/deps -v "$L/public:/public:ro"  -v "$L/state/.lab-password:/password:ro" -v "$out:/out" -i  mcr.microsoft.com/playwright/python@sha256:640d578aae63cfb632461d1b0aecb01414e4e020864ac3dd45a868dc0eff3078 python -B - <tools/lab/live.py
