#!/usr/bin/env bash
# Build and run the panel leak test: the real App views (minus the @main
# entry point) hosted in a window, with live Charts objects counted by heap.
set -euo pipefail
cd "$(dirname "$0")"

SDK=/Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk
FLAGS=(-sdk "$SDK" -target arm64-apple-macos14.0 -swift-version 6)

APP_SRC=()
for f in Sources/App/*.swift; do
    [ "$(basename "$f")" = ProxyRatesApp.swift ] || APP_SRC+=("$f")
done

mkdir -p build
swiftc "${FLAGS[@]}" -O -module-name ProxyRatesLeak -o build/leak-tests \
    Sources/Core/*.swift "${APP_SRC[@]}" LeakTests/main.swift

build/leak-tests
