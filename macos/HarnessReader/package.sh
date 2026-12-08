#!/bin/sh
# Package a separately built local-development app for this Mac.
set -eu
cd "$(dirname "$0")"
build="$PWD/../../build/HarnessReader"
xcodebuild -project HarnessTeams.xcodeproj -scheme "Harness Teams" \
    -configuration Release -destination "platform=macOS,arch=$(uname -m)" \
    -derivedDataPath "$build/xcode" ARCHS="$(uname -m)" ONLY_ACTIVE_ARCH=YES build
app="$build/xcode/Build/Products/Release/Harness Teams.app"
codesign --verify --deep --strict "$app"
plutil -lint "$app/Contents/Info.plist"
version=$(plutil -extract CFBundleShortVersionString raw "$app/Contents/Info.plist")
revision=$(plutil -extract CFBundleVersion raw "$app/Contents/Info.plist")
archive="$build/Harness-Teams-$version-$revision-$(uname -m).zip"
ditto -ck --sequesterRsrc --keepParent "$app" "$archive"
shasum -a 256 "$archive"
