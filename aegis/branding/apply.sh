#!/usr/bin/env bash
# Aegis Browser - branding hook (runs in CI before gn gen).
# Usage: apply.sh <path-to-chromium-src>
#
# v1.1: replaces <string name="app_name"> in EVERY resource file under
# chrome/android/java that defines it. (The resource file layout has moved
# between Chromium releases - res_chromium/, res_default/, generated
# manifests - so searching is robust to that; the old single-path sed
# silently did nothing when the path changed.)
#
# This gets your first builds displaying "Aegis" in the launcher.
# For a deeper rebrand (package id, icons, about pages) prefer real .patch
# files in aegis/patches/ so changes stay reviewable and revertible.
#
# Keep this script idempotent: CI may re-run it.
set -euo pipefail
SRC="${1:?usage: apply.sh <chromium-src>}"
# v1.3: launcher label is "Aegis" (user request 2026-11-06: "Aegis Browser" is
# too long under the icon on the home screen).
LABEL="Aegis"

count=0
while IFS= read -r -d '' f; do
  if grep -q '<string name="app_name">' "$f"; then
    sed -i 's|<string name="app_name">[^<]*</string>|<string name="app_name">'"$LABEL"'</string>|' "$f"
    count=$((count + 1))
    echo "Branding: app_name -> '$LABEL' in ${f#"$SRC"/}"
  fi
done < <(find "$SRC/chrome/android/java" -type f -name '*.xml' -path '*res*' -print0 2>/dev/null)

if [ "$count" -eq 0 ]; then
  echo "Branding: no app_name string found under chrome/android/java - check the Chromium layout for this version"
fi

# --- v1.5 (wave 196): sweep lingering brand strings ----------------------
# The install sheet's "Shortcuts open in Chrome"/"...Chromium" subtitle
# lives in a desktop-guarded grd the patch set never touches, so sweep it
# here where every variant is caught regardless of which file holds it.
swept=0
while IFS= read -r -d '' f; do
  if grep -q 'Shortcuts open in Chromium\|Shortcuts open in Chrome' "$f"; then
    sed -i 's|Shortcuts open in Chromium|Shortcuts open in Aegis|g; s|Shortcuts open in Chrome|Shortcuts open in Aegis|g' "$f"
    swept=$((swept + 1))
    echo "Branding: 'Shortcuts open in Aegis' in ${f#"$SRC"/}"
  fi
done < <(find "$SRC" \( -name '*.grd' -o -name '*.grdp' \) -print0 2>/dev/null)
echo "Branding: shortcut-string sweep touched $swept files"

# --- Launcher icons (Aegis mark over Chromium's) -------------------------
# Overwrites Chromium's launcher assets with same-name files generated from
# aegis/branding/logo/aegis-logo.png by scripts/branding/make_icons.py.
# Layout verified @ chromium 156.0.8078.79 (chrome/android/java/res_chromium_base):
#   mipmap-*/app_icon.png                     legacy launcher
#   mipmap-*/layered_app_icon.png             composed adaptive foreground (used by ic_launcher)
#   mipmap-*/layered_app_icon_background.png  adaptive background layer
#   mipmap-nodpi/layered_app_icon_foreground.xml  adaptive foreground vector (ic_launcher_round)
#   drawable/themed_app_icon.xml              Android 13 monochrome layer
ICONS="$(cd "$(dirname "$0")" && pwd)/icons/res_chromium_base"
DEST="$SRC/chrome/android/java/res_chromium_base"
if [ -d "$ICONS" ] && [ -d "$DEST" ]; then
  (cd "$ICONS" && tar -cf - --exclude=preview.png .) | (cd "$DEST" && tar -xf -)
  echo "Branding: launcher icons replaced with the Aegis mark ($ICONS -> $DEST)"
else
  echo "Branding: icon override skipped (missing $ICONS or $DEST - layout changed upstream?)"
fi

# --- Default search engine: DuckDuckGo first, Google demoted -------------
# regional_settings.json lives in the DEPS checkout (external/search_engines_data),
# so it cannot carry a git patch - transformed here, before json_to_struct regen.
# Applies to Android too: fresh profiles search with DuckDuckGo, not Google.
python3 "$(cd "$(dirname "$0")" && pwd)/set_default_search.py" "$SRC" || echo "Aegis DSE: transform failed (non-fatal)"
