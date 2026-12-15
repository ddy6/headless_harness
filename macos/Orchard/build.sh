#!/bin/bash
# Usage: bash macos/Orchard/build.sh NEW_DIRECTORY [TEST_FIXTURE_DIRECTORY]
set -eu
if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
    echo "Pass a new output directory and optionally a test fixture directory." >&2
    exit 2
fi
root="$(cd "$(dirname "$0")" && pwd)"
mkdir "$1"
out="$(cd "$1" && pwd)"
compile() {
    xcrun swiftc -swift-version 6 -O -whole-module-optimization -parse-as-library \
        -module-cache-path "$out/modules" -target "$(uname -m)-apple-macosx14.0" "$@"
}

compile "$root/Rehearsal.swift" "$root/../HarnessReader/Reports.swift" \
    "$root/Tests/Checks.swift" -o "$out/Checks"
if [ "$#" -eq 2 ]; then
    "$out/Checks" "$2"
else
    "$out/Checks"
fi
compile "$root/Rehearsal.swift" "$root/Navigation.swift" "$root/Branches.swift" \
    "$root/Prototype.swift" -o "$out/Rehearsal"
for mode in Outline Wheel; do
    app="$out/$mode.app"
    mkdir -p "$app/Contents/MacOS"
    cp "$out/Rehearsal" "$app/Contents/MacOS/Rehearsal"
    cat > "$app/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
    <key>CFBundleIdentifier</key><string>local.harness.prototype.$mode</string>
    <key>CFBundleName</key><string>$mode</string>
    <key>CFBundleExecutable</key><string>Rehearsal</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>0.1</string>
    <key>CFBundleVersion</key><string>1</string>
    <key>LSMinimumSystemVersion</key><string>14.0</string>
    <key>NSHighResolutionCapable</key><true/>
    <key>NSPrincipalClass</key><string>NSApplication</string>
    <key>Arrangement</key><string>$mode</string>
</dict>
</plist>
EOF
    plutil -lint "$app/Contents/Info.plist"
    codesign --sign - --timestamp=none "$app"
    codesign --verify --deep --strict "$app"
    echo "$app"
done
