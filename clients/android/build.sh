#!/usr/bin/env bash
# Builds the Android app and puts it where the server offers it: clients/android/warehouse-upload.apk.
#
#   ./build.sh              signed with your own key, made on first use in android-tools/keys
#   ./build.sh --test       also runs the tests
#
# Keep a copy of android-tools/keys: phones accept updates only when they are signed with the same key.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
TOOLS="${ANDROID_TOOLS:-$(cd ../../.. && pwd)/android-tools}"
[ -f "$TOOLS/env.sh" ] || { echo "Install the tools first: ./install-tools.sh" >&2; exit 1; }
# shellcheck disable=SC1091
. "$TOOLS/env.sh"

keys="$TOOLS/keys"
export WAREHOUSE_KEYSTORE="$keys/warehouse-upload.jks"
if [ ! -f "$WAREHOUSE_KEYSTORE" ]; then
    echo "Making the key that signs the app, in $keys"
    mkdir -p "$keys" && chmod 700 "$keys"
    (umask 077; head -c 24 /dev/urandom | base64 | tr -d '/+=' > "$keys/password")
    keytool -genkeypair -keystore "$WAREHOUSE_KEYSTORE" -storetype PKCS12 -alias warehouse-upload -keyalg RSA -keysize 4096 \
        -validity 36500 -dname "CN=Warehouse Upload" -storepass:file "$keys/password" -keypass:file "$keys/password" >/dev/null
    chmod 600 "$WAREHOUSE_KEYSTORE"
fi
WAREHOUSE_KEYSTORE_PASSWORD="$(cat "$keys/password")"
export WAREHOUSE_KEYSTORE_PASSWORD

tasks=(assembleRelease)
[ "${1:-}" = --test ] && tasks=(testDebugUnitTest lintRelease assembleRelease)
gradle --console=plain -q "${tasks[@]}"
cp build/outputs/apk/release/warehouse-upload-release.apk warehouse-upload.apk
echo "Built: $(pwd)/warehouse-upload.apk ($(du -h warehouse-upload.apk | cut -f1))"
"$ANDROID_HOME/build-tools/36.0.0/apksigner" verify --print-certs warehouse-upload.apk | grep -m1 SHA-256
