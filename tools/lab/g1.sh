source "$(dirname "$0")/env.sh"
for version in 3.3.0 3.3.2; do
    case "$version" in
        3.3.0) sha=83cb247318e32a157c11682606095d90453bdfb6d87953e2a9db3d25ce5c8a2c ;;
        3.3.2) sha=62a519e804812af0d30f91d294fd28b13930b34aef0578620a8893f19a5d6831 ;;
    esac
    docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges         -v "$PWD/tests:/project/tests:ro" -v "$PWD/plugins.v3:/project/plugins.v3:ro"         -v "$PWD/package.v3.json:/project/package.v3.json:ro"         -e PT115_HOST_REFERENCE=/app -e PT115_EXPECT_VERSION=v$version         -w /app --entrypoint /bin/bash "ghcr.io/jxxghp/moviepilot@sha256:$sha"         -ec '
        /opt/venv/bin/python3 -B /project/tests/check_host_contract.py
        cd /project/tests
        /opt/venv/bin/python3 -B -m unittest -v test_g1_migration test_v025.EvidenceTests
        '
done
