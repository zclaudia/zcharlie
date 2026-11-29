#!/usr/bin/env bash
# Generate platform resources from the launcher artwork.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_DIR"

# Keep generation separate from gen/android so a fresh checkout gives the same assets.
ICON_TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$ICON_TMP_DIR"' EXIT
pnpm exec tauri icon src-tauri/icons/sources/manifest.json --output "$ICON_TMP_DIR/icons"
mkdir -p src-tauri/icons/android
cp -R "$ICON_TMP_DIR/icons/android/." src-tauri/icons/android/
cp "$ICON_TMP_DIR/icons/icon.png" src-tauri/icons/icon.png
# Pairing, login, and browser entry points share the launcher artwork.
WEB_BRAND_DIR="../src/investment_agent/web/static/brand"
pnpm exec tauri icon src-tauri/icons/sources/app-icon.svg \
  -p 64 -p 180 -p 512 --output "$ICON_TMP_DIR/web"
for size in 64 180 512; do
  cp "$ICON_TMP_DIR/web/${size}x${size}.png" "$WEB_BRAND_DIR/icon-$size.png"
done
# Browser tabs display the raw artwork without a platform corner mask.
sed 's/id="tile-background"/id="tile-background" rx="8"/' \
  src-tauri/icons/sources/app-icon.svg > "$WEB_BRAND_DIR/favicon.svg"
pnpm exec tauri icon "$WEB_BRAND_DIR/favicon.svg" -p 16 -p 32 --output "$ICON_TMP_DIR/tab"
for size in 16 32; do
  cp "$ICON_TMP_DIR/tab/${size}x${size}.png" "$WEB_BRAND_DIR/icon-$size.png"
done
# The standalone web logo has a transparent canvas and keeps the dark wallet face.
sed '/id="tile-background"/d' src-tauri/icons/sources/app-icon.svg > "$ICON_TMP_DIR/logo.svg"
pnpm exec tauri icon "$ICON_TMP_DIR/logo.svg" -p 512 --output "$ICON_TMP_DIR/logo"
cp "$ICON_TMP_DIR/logo/512x512.png" "$WEB_BRAND_DIR/logo.png"

# Round launchers must use the same adaptive layers on Android 8+.
cp src-tauri/icons/android/mipmap-anydpi-v26/ic_launcher.xml \
  src-tauri/icons/android/mipmap-anydpi-v26/ic_launcher_round.xml

if [[ -d src-tauri/gen/android/app/src/main/res ]]; then
  cp -R src-tauri/icons/android/. src-tauri/gen/android/app/src/main/res/
fi
