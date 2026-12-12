source "$(dirname "$0")/env.sh"
mkdir -p "$L"/{ui,wheels}
cp plugins.v3/pt*/package*.json "$L/ui/"
docker run --rm --network host -v "$L/wheels:/out" mcr.microsoft.com/playwright/python@sha256:640d578aae63cfb632461d1b0aecb01414e4e020864ac3dd45a868dc0eff3078 pip install --target=/out playwright==1.55.0 >"$L/pip.log" 2>&1 &
pid=$!
docker run --rm --network host -v "$L/ui:/ui" -w /ui node@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 bash -ec 'npm ci --ignore-scripts --no-audit; npm install --ignore-scripts --no-audit --legacy-peer-deps vue@3.5.44 vuetify@3.7.3 @module-federation/enhanced@2.9.3 @iconify/vue@4 @iconify-json/mdi@1 copy-to-clipboard@3 @fontsource/noto-sans-sc' >"$L/npm.log" 2>&1
wait "$pid"
