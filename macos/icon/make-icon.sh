#!/usr/bin/env bash
# Regenerates AppIcon.icns (committed, so builds do not need this) from make-icon.swift.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

swift "$here/make-icon.swift" "$work/master.png"
cp "$work/master.png" "$here/AppIcon-1024.png"

set_dir="$work/AppIcon.iconset"
mkdir "$set_dir"
for s in 16 32 128 256 512; do
  sips -z "$s" "$s" "$work/master.png" --out "$set_dir/icon_${s}x${s}.png" >/dev/null
  d=$((s * 2))
  sips -z "$d" "$d" "$work/master.png" --out "$set_dir/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$set_dir" -o "$here/AppIcon.icns"
echo "wrote $here/AppIcon.icns"
