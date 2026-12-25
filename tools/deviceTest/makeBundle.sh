#!/usr/bin/env bash
# Builds the bundle for the release check on a real phone (deviceTest.py): the previous release's
# debug APK, the new debug APK and the test APK, all signed with this machine's debug key, plus the
# script, its test data, the app's texts and the database schemas.
# All APKs are built as <applicationId>.devicetest (testPackage.gradle): on the phone they are a
# separate app next to the real WorkTime, whose data the release check never touches.
#
#   tools/deviceTest/makeBundle.sh [previous-tag]     (default: the newest v* tag)
#
# Result: build/deviceTest/bundle/ and build/deviceTest/worktime-device-test.tar.gz.
# The workflow .github/workflows/device-test-bundle.yml runs this too and attaches the bundle.
set -euo pipefail
cd "$(dirname "$0")/../.."
prev="${1:-$(git tag --list 'v*' --sort=-v:refname | head -n 1)}"
[ -n "$prev" ] || { echo "no previous release tag (v*) found; give one" >&2; exit 1; }
out=build/deviceTest
b="$out/bundle"
echo "previous: $prev, new: $(git rev-parse --short HEAD)"

init="$PWD/tools/deviceTest/testPackage.gradle"
./gradlew --no-daemon -q --init-script "$init" :app:assembleDebug :app:assembleDebugAndroidTest

# The previous version in its own worktree, built the same way (same debug key: run-as and updates work).
git worktree remove --force "$out/previous" 2>/dev/null || true
git worktree prune
mkdir -p "$out"
git worktree add --detach -q "$out/previous" "$prev"
[ -f local.properties ] && cp local.properties "$out/previous/"
(cd "$out/previous" && ./gradlew --no-daemon -q --init-script "$init" :app:assembleDebug)

rm -rf "$b"
mkdir -p "$b/apks" "$b/strings" "$b/schemas"
apk() { find "$1" -name '*.apk' | head -n 1; }
cp "$(apk app/build/outputs/apk/debug)" "$b/apks/new.apk"
cp "$(apk app/build/outputs/apk/androidTest/debug)" "$b/apks/tests.apk"
cp "$(apk "$out/previous/app/build/outputs/apk/debug")" "$b/apks/previous.apk"
cp tools/deviceTest/deviceTest.py tools/deviceTest/testData.json tools/deviceTest/README.md "$b/"
cp app/src/main/res/values/strings.xml "$b/strings/en.xml"
cp app/src/main/res/values-de/strings.xml "$b/strings/de.xml"
cp app/schemas/com.kevinrempel.worktime.data.AppDatabase/*.json "$b/schemas/"
printf '{"previous": "%s", "new": "%s", "built": "%s"}\n' "$prev" "$(git describe --always --dirty)" "$(date -u +%Y-%m-%dT%H:%MZ)" > "$b/bundle.json"
git worktree remove --force "$out/previous"
tar -czf "$out/worktime-device-test.tar.gz" -C "$b" .
echo "bundle: $b"
echo "archive: $out/worktime-device-test.tar.gz"
