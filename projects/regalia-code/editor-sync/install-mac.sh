#!/usr/bin/env bash
# Install the Regalia Code extensions exported from Windows (extensions.txt)
# and, if the Mac has no user settings yet, copy the portable settings.json.
# Windows-only settings (terminal profiles, MinGW IntelliSense) were left out.
#
# Usage (on the Mac):  bash install-mac.sh
# Uses the first editor CLI found: regalia-code, then code, then cursor.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"

cli=""
for c in regalia-code code cursor; do
  if command -v "$c" >/dev/null 2>&1; then cli="$c"; break; fi
done
if [ -z "$cli" ]; then
  app="/Applications/Regalia Code.app/Contents/Resources/app/bin/regalia-code"
  [ -x "$app" ] && cli="$app"
fi
if [ -z "$cli" ]; then
  echo "No editor CLI found (regalia-code / code / cursor). Install the editor or add its CLI to PATH." >&2
  exit 1
fi
echo "Using: $cli"

installed="$("$cli" --list-extensions 2>/dev/null | tr 'A-Z' 'a-z' || true)"
failed=()
while IFS= read -r line; do
  line="${line%%#*}"; line="$(echo "$line" | tr -d '[:space:]')"
  [ -z "$line" ] && continue
  id="${line%@*}"
  if echo "$installed" | grep -qx "$(echo "$id" | tr 'A-Z' 'a-z')"; then
    echo "  already installed: $id"; continue
  fi
  echo "  installing: $id"
  "$cli" --install-extension "$id" --force >/dev/null || failed+=("$id")
done < "$here/extensions.txt"

case "$cli" in
  *regalia-code*) userdir="$HOME/Library/Application Support/Regalia Code/User" ;;
  code)           userdir="$HOME/Library/Application Support/Code/User" ;;
  cursor)         userdir="$HOME/Library/Application Support/Cursor/User" ;;
esac
if [ ! -f "$userdir/settings.json" ]; then
  mkdir -p "$userdir"; cp "$here/settings.json" "$userdir/settings.json"
  echo "Copied settings.json -> $userdir"
else
  echo "Left existing settings alone; merge from $here/settings.json if you want them."
fi

if [ ${#failed[@]} -gt 0 ]; then
  echo "Failed to install: ${failed[*]}" >&2; exit 1
fi
echo "Done."
