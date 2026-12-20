#!/usr/bin/env bash
# Build a signed release of the Android app and publish it on GitHub Releases, where the app's
# built-in updater finds it. Run on a computer that has the Waveshelf signing key.
#
#   WAVESHELF_KEYSTORE_FILE=~/waveshelf-release.jks WAVESHELF_KEYSTORE_PASSWORD=... ./android/publish-release.sh
#
# The version is the newest "## x.y.z" heading in android/CHANGELOG.md; its notes become the release notes.
# Needs the GitHub CLI (gh), signed in with access to the repository.
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="${WAVESHELF_REPO:-zacadieux/Waveshelf}"
VERSION="$(grep -m1 -oP '^## \K[0-9]+\.[0-9]+\.[0-9]+' android/CHANGELOG.md)"
TAG="android-v$VERSION"
: "${WAVESHELF_KEYSTORE_FILE:?Set WAVESHELF_KEYSTORE_FILE to the signing key (.jks)}"
: "${WAVESHELF_KEYSTORE_PASSWORD:?Set WAVESHELF_KEYSTORE_PASSWORD}"

if gh api "repos/$REPO/releases/tags/$TAG" >/dev/null 2>&1; then
  echo "$TAG is already published. Add a new version to android/CHANGELOG.md first." >&2
  exit 1
fi

bash android/build-local.sh
APK="android/dist/Waveshelf-$VERSION.apk"
[ -f "$APK" ] || { echo "Build didn't produce $APK" >&2; exit 1; }
(cd android/dist && sha256sum "Waveshelf-$VERSION.apk" > "Waveshelf-$VERSION.apk.sha256")

NOTES="$(awk -v v="## $VERSION" '$0==v{f=1;next} /^## /{f=0} f' android/CHANGELOG.md)"
COMMIT="$(git rev-parse HEAD)"
echo "Publishing $TAG ($COMMIT)…"
RID="$(gh api "repos/$REPO/releases" -f tag_name="$TAG" -f target_commitish="$COMMIT" \
  -f name="Waveshelf for Android $VERSION" -f body="$NOTES" --jq .id)"
for f in "$APK" "$APK.sha256"; do
  gh api -X POST "https://uploads.github.com/repos/$REPO/releases/$RID/assets?name=$(basename "$f")" \
    -H "Content-Type: application/octet-stream" --input "$f" --jq .browser_download_url
done
echo "Published: https://github.com/$REPO/releases/tag/$TAG"
