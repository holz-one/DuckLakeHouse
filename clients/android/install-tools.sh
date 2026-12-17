#!/usr/bin/env bash
# Installs everything needed to build the Android app into one folder: Java, Gradle and the Android SDK.
#
#   ./install-tools.sh                    asks you to accept Google's Android SDK licence
#   ./install-tools.sh --accept-license   you have read it (https://developer.android.com/studio/terms) and accept it
#   ./install-tools.sh --no-emulator      without the emulator, a virtual phone for testing (saves about 1.2 GB of downloads)
#
# The folder is android-tools, next to this repository; set ANDROID_TOOLS for another one. Nothing else on the
# system is changed, and root is not needed. To uninstall, delete the folder. Running this again only adds what
# is missing.
set -euo pipefail

JDK_URL="https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.13.1%2B2/OpenJDK21U-jdk_x64_linux_hotspot_21.0.13.1_2.tar.gz"
JDK_SHA256=bb8a93f9ae6e7a693b2b721e85dbeff26ae1a77447985a8d7afcdd9c7cf6222e
GRADLE_URL="https://services.gradle.org/distributions/gradle-9.9.4-bin.zip"
GRADLE_SHA256=b2e9488498a2495d12f499d55c9a16fc48b1961ef051d384e13276e333de9f9b
SDK_REPO="https://dl.google.com/android/repository"
SDKTOOLS_URL="$SDK_REPO/commandlinetools-linux-17093898_latest.zip"
SDKTOOLS_SHA1=004febf4fc1c08a429c3a8bb9811ce5b48c69652  # Google publishes only SHA-1
PACKAGES=("platform-tools" "platforms;android-36" "build-tools;36.0.0")
IMAGE="system-images;android-36;default;x86_64"
AVD=warehouse-test

accepted=no emulator=yes
for arg in "$@"; do
    case "$arg" in
        --accept-license) accepted=yes ;;
        --no-emulator) emulator=no ;;
        -h|--help) sed -n '2,/^set /{/^#/s/^# \{0,1\}//p}' "$0"; exit 0 ;;
        *) echo "Unknown option: $arg (see --help)" >&2; exit 2 ;;
    esac
done

fail() { echo "ERROR: $*" >&2; exit 1; }

[ "$(uname -sm)" = "Linux x86_64" ] || fail "This works only on a 64-bit Intel or AMD Linux PC: Google has no Android build tools for others."
[ "$(id -u)" != 0 ] || fail "Run this as your own user, not as root."
for cmd in curl unzip tar sha256sum sha1sum python3; do
    command -v "$cmd" >/dev/null || fail "$cmd is missing. On Debian and Ubuntu: sudo apt install curl unzip python3"
done

TOOLS="${ANDROID_TOOLS:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/android-tools}"
case "$TOOLS" in /*) ;; *) fail "ANDROID_TOOLS must be a full path" ;; esac
mkdir -p "$TOOLS"
free_gb=$(( $(df -Pk "$TOOLS" | awk 'NR==2 {print $4}') / 1024 / 1024 ))
[ "$free_gb" -ge 15 ] || fail "Only $free_gb GB are free for $TOOLS; 15 GB are needed."
echo "Installing into $TOOLS"

tmp=$(mktemp -d "$TOOLS/.download.XXXXXX")
trap 'rm -rf "$tmp"' EXIT

download() {  # address, file, sha program, checksum
    curl -fL --retry 5 --progress-bar -o "$2" "$1" || fail "Could not download $1"
    echo "$4  $2" | "$3" -c --quiet - || fail "The checksum of $1 is wrong, so it was not used."
}

# ---- The licence covers all of Google's packages below
licence="$TOOLS/.android-sdk-license-accepted"
if [ ! -e "$licence" ]; then
    if [ "$accepted" = no ]; then
        [ -t 0 ] || fail "Run this in a terminal to read and accept the Android SDK licence, or add --accept-license."
        curl -fsSL "$SDK_REPO/repository2-3.xml" -o "$tmp/packages.xml" || fail "Google's package list can't be reached."
        python3 -I - "$tmp/packages.xml" > "$tmp/licence.txt" <<'P'
import sys, xml.etree.ElementTree as tree
print(next(l.text for l in tree.parse(sys.argv[1]).getroot().iter("license") if l.get("id") == "android-sdk-license"))
P
        if command -v less >/dev/null; then less "$tmp/licence.txt"; else cat "$tmp/licence.txt"; fi
        read -rp "Do you accept the Android SDK licence? Type yes: " answer
        [ "$answer" = yes ] || fail "The licence was not accepted, so nothing was installed."
    fi
    date -Is > "$licence"
fi

# ---- Java and Gradle
if [ ! -x "$TOOLS/jdk/bin/javac" ]; then
    echo "Java 21"
    download "$JDK_URL" "$tmp/jdk.tar.gz" sha256sum "$JDK_SHA256"
    mkdir "$tmp/jdk" && tar -xzf "$tmp/jdk.tar.gz" -C "$tmp/jdk" --strip-components=1
    rm -rf "$TOOLS/jdk" && mv "$tmp/jdk" "$TOOLS/jdk"
fi
if [ ! -x "$TOOLS/gradle/bin/gradle" ]; then
    echo "Gradle"
    download "$GRADLE_URL" "$tmp/gradle.zip" sha256sum "$GRADLE_SHA256"
    unzip -q "$tmp/gradle.zip" -d "$tmp/g"
    rm -rf "$TOOLS/gradle" && mv "$tmp"/g/gradle-* "$TOOLS/gradle"
fi

# ---- Settings, for the terminals in which the app is built
{
    printf 'ANDROID_TOOLS=%q\n' "$TOOLS"
    cat <<'S'
export ANDROID_TOOLS
export JAVA_HOME="$ANDROID_TOOLS/jdk"
export ANDROID_HOME="$ANDROID_TOOLS/sdk"
export ANDROID_USER_HOME="$ANDROID_TOOLS/user"
export ANDROID_AVD_HOME="$ANDROID_TOOLS/user/avd"
export GRADLE_USER_HOME="$ANDROID_TOOLS/gradle-cache"
export PATH="$JAVA_HOME/bin:$ANDROID_TOOLS/gradle/bin:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:$PATH"
S
} > "$TOOLS/env.sh"
# shellcheck disable=SC1091
. "$TOOLS/env.sh"
mkdir -p "$ANDROID_AVD_HOME" "$ANDROID_HOME"
chmod 700 "$ANDROID_USER_HOME"  # keys for signing and for connected phones

# ---- Android SDK
if [ ! -x "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" ]; then
    echo "Android command-line tools"
    download "$SDKTOOLS_URL" "$tmp/sdktools.zip" sha1sum "$SDKTOOLS_SHA1"
    unzip -q "$tmp/sdktools.zip" -d "$tmp/s"
    mkdir -p "$ANDROID_HOME/cmdline-tools"
    rm -rf "$ANDROID_HOME/cmdline-tools/latest" && mv "$tmp/s/cmdline-tools" "$ANDROID_HOME/cmdline-tools/latest"
fi
[ "$emulator" = no ] || PACKAGES+=("emulator" "$IMAGE")
echo "Android packages: ${PACKAGES[*]}"
# It asks for the licence that was accepted above. The answers come from a file: 'yes |' would end with an error.
for _ in $(seq 50); do echo y; done > "$tmp/answers"
sdkmanager --sdk_root="$ANDROID_HOME" "${PACKAGES[@]}" < "$tmp/answers" || fail "The Android packages could not be installed. Run this again to go on."

if [ "$emulator" = yes ] && [ ! -e "$ANDROID_AVD_HOME/$AVD.ini" ]; then
    echo "Virtual phone '$AVD'"
    echo no | avdmanager create avd --name "$AVD" --package "$IMAGE" --device pixel_7
fi
if [ "$emulator" = yes ] && [ ! -w /dev/kvm ]; then
    echo "NOTE: The virtual phone needs access to /dev/kvm. If it doesn't start: sudo usermod -aG kvm $USER, then log in again."
fi

echo
java -version 2>&1 | head -1
gradle --version --no-daemon | grep '^Gradle'
adb --version | head -1
echo "Done: $(du -sh "$TOOLS" | cut -f1) in $TOOLS"
echo "To use the tools in a terminal: source $(printf %q "$TOOLS/env.sh")"
