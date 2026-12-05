#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
target="$root/build/src/chrome/GIDORA_VERSION"

IFS=. read -r major minor patch < "$root/gidora_version.txt"
content="GIDORA_MAJOR=$major
GIDORA_MINOR=$minor
GIDORA_PATCH=$patch"

# An unchanged file keeps its mtime, so the build does not regenerate the header.
if [ "$(cat "$target" 2>/dev/null)" != "$content" ]; then
  printf '%s\n' "$content" > "$target"
fi
