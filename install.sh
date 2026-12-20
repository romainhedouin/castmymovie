#!/usr/bin/env bash
# Installs castmymovie into its own virtualenv and puts the command on your PATH.
# A Mac without ffmpeg gets one: Homebrew's on Apple silicon, otherwise a static build (Homebrew has no Intel bottles).
# Re-run it any time to update after pulling changes.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
home="${CASTMYMOVIE_HOME:-$HOME/.local/share/castmymovie}"
venv="$home/venv"
bin="$home/bin"  # the static ffmpeg and ffprobe, when they are needed

# Static builds from https://ffmpeg.martin-riedl.de (Developer ID signed and notarized). To update, take the new
# release folders and the SHA-256 of each zip from that page.
FFMPEG_URL="https://ffmpeg.martin-riedl.de/download/macos"
case "$(uname -m)" in
  arm64)
    FFMPEG_BUILD="arm64/1795207104_9.1"
    FFMPEG_SHA256="1f66e9a690a7f1c9e60b012379f8869c11818d1797f45b21dbb2f2564ba61ae1"
    FFPROBE_SHA256="6ef2df5f575042923a28537ab37adf936f28bf3e7b85de23a1447ed447ec1dbd" ;;
  *)
    FFMPEG_BUILD="amd64/1795212433_9.1"
    FFMPEG_SHA256="35b3d82cccc2c1d644d49d15f5e57eb913a08ef68f798042c90eecec62c51f1e"
    FFPROBE_SHA256="41ca7b7cba7992e33f1da3f1bf54db8ec103a4d387b1bfac3162062e8b1074ad" ;;
esac

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

fetch() {  # fetch <tool> <sha256>: download one static binary, check it, and put it in $bin
  curl -fsSL --retry 3 -o "$tmp/$1.zip" "$FFMPEG_URL/$FFMPEG_BUILD/$1.zip"
  echo "$2  $tmp/$1.zip" | shasum -a 256 -c --status - || { echo "$1.zip does not match its checksum; not installing it."; exit 1; }
  unzip -q -o "$tmp/$1.zip" -d "$tmp/$1"
  mv -f "$tmp/$1/$1" "$bin/$1"
}

on_path() { case ":$PATH:" in *":$1:"*) return 0 ;; *) return 1 ;; esac; }

command -v python3 >/dev/null || { echo "python3 is required (https://www.python.org)"; exit 1; }

echo "Installing castmymovie into $venv ..."
python3 -m venv "$venv"
"$venv/bin/pip" install --quiet --upgrade pip
"$venv/bin/pip" install --quiet --upgrade "$here"
mkdir -p "$bin"

if command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null; then
  :
elif [ "$(uname -s)" != Darwin ]; then
  echo "Missing ffmpeg: install it with your package manager."
elif [ "$(uname -m)" = arm64 ] && command -v brew >/dev/null; then
  echo "Installing ffmpeg with Homebrew ..."
  brew install ffmpeg
elif [ "$(cat "$bin/build" 2>/dev/null)" != "$FFMPEG_BUILD" ]; then
  echo "Downloading ffmpeg ${FFMPEG_BUILD##*_} from ffmpeg.martin-riedl.de ..."
  fetch ffmpeg "$FFMPEG_SHA256"
  fetch ffprobe "$FFPROBE_SHA256"
  echo "$FFMPEG_BUILD" > "$bin/build"
fi

# The command adds $bin at the end of PATH, so an ffmpeg the Mac already has comes first.
cmd="$home/castmymovie"
# shellcheck disable=SC2016  # $PATH and "$@" are for the command to expand, not this script
printf '#!/bin/bash\nexport PATH="$PATH":%q\nexec %q "$@"\n' "$bin" "$venv/bin/castmymovie" > "$cmd"
chmod +x "$cmd"

linked=""
for dir in /opt/homebrew/bin /usr/local/bin "$HOME/.local/bin"; do
  if [ -d "$dir" ] && [ -w "$dir" ] && on_path "$dir"; then
    ln -sf "$cmd" "$dir/castmymovie"
    linked="$dir/castmymovie"
    break
  fi
done
if [ -z "$linked" ] && [ "$(uname -s)" = Darwin ]; then
  echo "Putting castmymovie in /usr/local/bin needs your Mac password:"
  if sudo mkdir -p /usr/local/bin && sudo ln -sf "$cmd" /usr/local/bin/castmymovie; then
    linked="/usr/local/bin/castmymovie"
  fi
fi

if [ -n "$linked" ]; then
  echo "Installed: $linked"
else
  echo "Installed at $cmd (no writable PATH folder found; add a symlink or PATH entry yourself)."
fi
echo "Run:  castmymovie"
