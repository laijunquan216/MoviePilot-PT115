source "$(dirname "$0")/env.sh"
out=${1:-$L/screens}
mkdir -p "$out"
p=plugins.v3/pt115orchestrator
docker run --rm --network none -v "$L/ui:/ui" -v "$PWD/tests:/project/tests:ro"  -v "$PWD/$p:/source:ro"  -v "$(realpath ../references/pt115-compat):/references/pt115-compat:ro"  -w "/project/$p" node@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 bash -ec '
cp -r /source/. .; ln -s /ui/node_modules node_modules
npm run build; mv dist first; npm run build; diff -qr first dist; mkdir -p /ui/built; cp -r dist/. /ui/built/
node ../../tests/check_feedback.mjs
for v in 3.3.0 3.3.2; do bash ../../tests/build_frontend_host.sh "$v" /ui /ui/$v; done'
diff -qr --exclude=remoteEntry.js "$p/dist" "$L/ui/built"
bash tools/lab/entry.sh
for v in 3.3.0 3.3.2; do
docker run --rm --network none --shm-size=512m -v "$L/wheels:/deps:ro" -e PYTHONPATH=/deps  -v "$L/ui:/ui:ro" -v "$out:/screens" -v "$PWD/tests:/project/tests:ro"  -v "$L/ui/built:/project/$p/dist:ro" -e PT115_FRONTEND_HOST=/ui/$v  -e PT115_FRONTEND_FONT=/ui/node_modules/@fontsource/noto-sans-sc -e PT115_SCREENSHOTS=/screens  mcr.microsoft.com/playwright/python@sha256:640d578aae63cfb632461d1b0aecb01414e4e020864ac3dd45a868dc0eff3078 python -B /project/tests/check_browser.py
done
