#!/usr/bin/env bash
# Build the Waveshelf Android app on your own computer (Linux or macOS), signed with your release key.
#
#   ./android/build-local.sh                 # builds the version at the top of android/CHANGELOG.md
#   ./android/build-local.sh 1.0.1           # builds a specific version number
#   ./android/build-local.sh --install       # also installs it on a phone connected by USB (USB debugging on)
#
# First run downloads Java 17 and the Android SDK (~1 GB) into ~/.cache/waveshelf-android; nothing needs sudo.
# Signing key: set WAVESHELF_KEYSTORE_FILE, or put waveshelf-release.jks next to this script, in the repo root,
# in your home folder or in ~/Downloads. The password is asked for (or set WAVESHELF_KEYSTORE_PASSWORD).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CACHE="${WAVESHELF_BUILD_CACHE:-$HOME/.cache/waveshelf-android}"
INSTALL=0
VERSION=""
for arg in "$@"; do
  case "$arg" in
    --install) INSTALL=1 ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) VERSION="$arg" ;;
  esac
done
[ -n "$VERSION" ] || VERSION="$(grep -m1 -oE '^## [0-9]+\.[0-9]+\.[0-9]+' "$HERE/CHANGELOG.md" | cut -c4-)"
[ -n "$VERSION" ] || VERSION="0.0.0-dev"

say() { printf '\n\033[1;33m==>\033[0m %s\n' "$*"; }
die() { printf '\n\033[1;31mError:\033[0m %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "'$1' is required. Install it (e.g. sudo apt install $1) and run again."; }
need curl; need unzip; need tar

OS="$(uname -s)"; ARCH="$(uname -m)"
case "$OS" in
  Linux) JOS=linux; SDKOS=linux ;;
  Darwin) JOS=mac; SDKOS=mac ;;
  *) die "This script supports Linux and macOS. On Windows, open the android folder in Android Studio, or use WSL." ;;
esac
case "$ARCH" in
  x86_64|amd64) JARCH=x64 ;;
  aarch64|arm64) JARCH=aarch64 ;;
  *) die "Unsupported CPU: $ARCH" ;;
esac
mkdir -p "$CACHE"

# ---------------------------------------------------------------- Java 17
java_major() { "$1" -version 2>&1 | head -1 | sed -E 's/.*version "([0-9]+).*/\1/'; }
if [ -n "${JAVA_HOME:-}" ] && [ -x "$JAVA_HOME/bin/java" ] && [ "$(java_major "$JAVA_HOME/bin/java")" -ge 17 ] 2>/dev/null; then
  :
elif [ -x "$CACHE/jdk/bin/java" ]; then
  export JAVA_HOME="$CACHE/jdk"
else
  say "Downloading Java 17 (one time)…"
  rm -rf "$CACHE/jdk" "$CACHE/jdk.tar.gz"
  curl -fL --progress-bar -o "$CACHE/jdk.tar.gz" \
    "https://api.adoptium.net/v3/binary/latest/17/ga/$JOS/$JARCH/jdk/hotspot/normal/eclipse"
  mkdir -p "$CACHE/jdk-unpack" && tar -xzf "$CACHE/jdk.tar.gz" -C "$CACHE/jdk-unpack"
  top="$(find "$CACHE/jdk-unpack" -mindepth 1 -maxdepth 1 -type d | head -1)"
  if [ -d "$top/Contents/Home" ]; then mv "$top/Contents/Home" "$CACHE/jdk"; else mv "$top" "$CACHE/jdk"; fi
  rm -rf "$CACHE/jdk-unpack" "$CACHE/jdk.tar.gz"
  export JAVA_HOME="$CACHE/jdk"
fi
export PATH="$JAVA_HOME/bin:$PATH"
echo "Java: $(java -version 2>&1 | head -1)"

# ---------------------------------------------------------------- Android SDK
export ANDROID_HOME="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-$CACHE/sdk}}"
SDKMANAGER="$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager"
if [ ! -x "$SDKMANAGER" ]; then
  say "Downloading the Android command-line tools (one time)…"
  mkdir -p "$ANDROID_HOME/cmdline-tools"
  curl -fL --progress-bar -o "$CACHE/cmdline-tools.zip" \
    "https://dl.google.com/android/repository/commandlinetools-$SDKOS-11076708_latest.zip"
  rm -rf "$ANDROID_HOME/cmdline-tools/latest" "$CACHE/cmdline-unpack"
  unzip -q "$CACHE/cmdline-tools.zip" -d "$CACHE/cmdline-unpack"
  mv "$CACHE/cmdline-unpack/cmdline-tools" "$ANDROID_HOME/cmdline-tools/latest"
  rm -rf "$CACHE/cmdline-unpack" "$CACHE/cmdline-tools.zip"
fi
if [ ! -d "$ANDROID_HOME/platforms/android-35" ] || [ ! -d "$ANDROID_HOME/build-tools/35.0.0" ]; then
  say "Installing Android 15 SDK and build tools (one time)…"
  yes | "$SDKMANAGER" --sdk_root="$ANDROID_HOME" --licenses >/dev/null || true
  "$SDKMANAGER" --sdk_root="$ANDROID_HOME" "platforms;android-35" "build-tools;35.0.0" "platform-tools" >/dev/null
fi
echo "sdk.dir=$ANDROID_HOME" > "$HERE/local.properties"

# ---------------------------------------------------------------- signing key
KEYSTORE="${WAVESHELF_KEYSTORE_FILE:-}"
if [ -z "$KEYSTORE" ]; then
  for f in "$HERE/waveshelf-release.jks" "$HERE/../waveshelf-release.jks" "$HOME/waveshelf-release.jks" \
           "$HOME/Downloads/waveshelf-release.jks" "$HOME/Documents/waveshelf-release.jks"; do
    [ -f "$f" ] && KEYSTORE="$(cd "$(dirname "$f")" && pwd)/$(basename "$f")" && break
  done
fi
if [ -n "$KEYSTORE" ]; then
  [ -f "$KEYSTORE" ] || die "Signing key not found at $KEYSTORE"
  if [ -z "${WAVESHELF_KEYSTORE_PASSWORD:-}" ]; then
    printf 'Password for %s: ' "$KEYSTORE"; read -rs WAVESHELF_KEYSTORE_PASSWORD; echo
  fi
  keytool -list -keystore "$KEYSTORE" -storepass "$WAVESHELF_KEYSTORE_PASSWORD" -alias waveshelf >/dev/null 2>&1 \
    || die "That password doesn't open $KEYSTORE (or the key isn't named 'waveshelf')."
  export WAVESHELF_KEYSTORE_FILE="$KEYSTORE" WAVESHELF_KEYSTORE_PASSWORD
  echo "Signing with: $KEYSTORE"
else
  printf '\n\033[1;31mNo waveshelf-release.jks found.\033[0m Building with a test key: this copy can NOT be updated later.\n'
fi

# ---------------------------------------------------------------- build
say "Building Waveshelf $VERSION…"
export WAVESHELF_VERSION="$VERSION"
cd "$HERE"
chmod +x gradlew
./gradlew --no-daemon -q assembleRelease

mkdir -p "$HERE/dist"
OUT="$HERE/dist/Waveshelf-$VERSION.apk"
cp app/build/outputs/apk/release/app-release.apk "$OUT"
(cd "$HERE/dist" && { command -v sha256sum >/dev/null && sha256sum "Waveshelf-$VERSION.apk" || shasum -a 256 "Waveshelf-$VERSION.apk"; } > "Waveshelf-$VERSION.apk.sha256")

say "Done: $OUT"
"$ANDROID_HOME/build-tools/35.0.0/apksigner" verify --print-certs "$OUT" 2>/dev/null | grep -m1 "SHA-256 digest" || true

if [ "$INSTALL" = 1 ]; then
  ADB="$ANDROID_HOME/platform-tools/adb"
  say "Installing on the connected phone…"
  "$ADB" install -r "$OUT" || die "Install failed. Is the phone plugged in with USB debugging on? If it has a test build of Waveshelf, uninstall that first."
fi
echo
echo "Copy the APK to your phone and open it to install (allow installs from your file manager or browser when asked)."
