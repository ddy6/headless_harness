#!/bin/sh
# Build a local-development bundle with the selected Xcode toolchain.
set -eu
cd "$(dirname "$0")"
build="../../build/HarnessReader"
app="$build/Harness Teams.app"
mkdir -p "$app/Contents/MacOS" "$build/modules"
xcrun swiftc -swift-version 6 -parse-as-library \
    -target "$(uname -m)-apple-macosx14.0" -module-cache-path "$build/modules" \
    CLI.swift ReadProcesses.swift Reports.swift ReportField.swift ReaderApp.swift Workspace.swift TeamWorkspace.swift UsagePanel.swift TerminalControl.swift TerminalReview.swift -o "$app/Contents/MacOS/HarnessReader"
cp Info.plist "$app/Contents/Info.plist"
codesign --force --sign - "$app"
printf '%s\n' "$PWD/$app"
