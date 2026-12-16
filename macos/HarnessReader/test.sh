#!/bin/sh
set -eu
cd "$(dirname "$0")"
build="../../build/HarnessReader"
mkdir -p "$build/modules"
xcrun swiftc -swift-version 6 -parse-as-library -target "$(uname -m)-apple-macosx14.0" \
    -module-cache-path "$build/modules" CLI.swift ReadProcesses.swift Reports.swift Tests/ReaderChecks.swift \
    -o "$build/ReaderChecks"
"$PWD/$build/ReaderChecks" check "$@"
xcrun swiftc -swift-version 6 -parse-as-library -target "$(uname -m)-apple-macosx14.0" \
    -module-cache-path "$build/modules" Reports.swift Tests/AccessibilityChecks.swift \
    -o "$build/AccessibilityChecks"
"$build/AccessibilityChecks" --self-test
xcrun swiftc -swift-version 6 -parse-as-library -target "$(uname -m)-apple-macosx14.0" \
    -module-cache-path "$build/modules" CLI.swift ReadProcesses.swift Reports.swift TerminalControl.swift Workspace.swift \
    Tests/ControlChecks.swift -o "$build/ControlChecks"
"$PWD/$build/ControlChecks"
