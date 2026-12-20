#!/usr/bin/env bash
# Builds the CastMyMovie Mac app: dist/CastMyMovie.app, the .dmg and .zip, and dist/SHA256SUMS.
#
#   macos/build-app.sh [--version X.Y.Z] [--arch arm64|x86_64] [--sign "<identity>"] [--notarize]
#                      [--executable PATH]
#
# Works from any directory and can be re-run: it rebuilds dist/CastMyMovie.app from scratch each time.
# See docs/releasing.md.
set -euo pipefail

# ---- the one place that pins the bundled Python ---------------------------------------------------
# python-build-standalone release 20261215 (the latest at the time of writing), CPython 3.13.18,
# `install_only_stripped` flavour. To update: pick a release at
# https://github.com/astral-sh/python-build-standalone/releases, copy the two checksums from its SHA256SUMS.
PBS_TAG="20261215"
PBS_PYTHON="3.13.18"
PBS_SHA256_ARM64="d48c41b0e03bb060c3a87e18b00e4b1947671fb0286fa6c9066e1637f40c82c8"
PBS_SHA256_X86_64="f42a1c210e73a27dcbecb5bafc0ef6733b5d9f2606c73fc714ecef3e3428cfc0"
# ---------------------------------------------------------------------------------------------------

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MACOS="$ROOT/macos"
DIST="$ROOT/dist"
CACHE="$MACOS/.cache"
SCRATCH="$MACOS/.build-app" # Swift's build folder and our staging area (macos/.build is the dev one)
STAGE="$SCRATCH/stage"
APP="$DIST/CastMyMovie.app"

VERSION=""
ARCH="$(uname -m)"
SIGN_IDENTITY="${MACOS_SIGN_IDENTITY:--}"
NOTARIZE=0
EXECUTABLE=""

usage() {
  cat <<'EOF'
usage: macos/build-app.sh [options]

  --version X.Y.Z      version to stamp (default: __version__ in castmymovie/__init__.py)
  --arch ARCH          arm64 or x86_64 (default: this machine's)
  --sign IDENTITY      codesign identity, e.g. "Developer ID Application: Name (TEAMID)"
                       (default: $MACOS_SIGN_IDENTITY, else ad-hoc "-")
  --notarize           notarize and staple (needs a real --sign identity and the environment
                       variables APPLE_ID, APPLE_TEAM_ID and APPLE_APP_PASSWORD)
  --executable PATH    use this prebuilt CastMyMovie executable instead of running swift build
                       (for working on the packaging without the Swift sources)
  -h, --help           this text
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION="${2:?--version needs a value}"; shift 2 ;;
    --arch) ARCH="${2:?--arch needs a value}"; shift 2 ;;
    --sign) SIGN_IDENTITY="${2:?--sign needs a value}"; shift 2 ;;
    --notarize) NOTARIZE=1; shift ;;
    --executable) EXECUTABLE="${2:?--executable needs a path}"; shift 2 ;;
    -h | --help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

step() { printf '\n==> %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[[ "$(uname -s)" == "Darwin" ]] || die "this script only runs on macOS"

if [[ -z "$VERSION" ]]; then
  VERSION="$(sed -n 's/^__version__ *= *["'\'']\([^"'\'']*\)["'\''].*/\1/p' "$ROOT/castmymovie/__init__.py" | head -n 1)"
  [[ -n "$VERSION" ]] || die "cannot read __version__ from castmymovie/__init__.py"
fi
[[ "$VERSION" =~ ^[0-9]+(\.[0-9]+){0,2}([.+-][0-9A-Za-z.+-]+)?$ ]] || die "bad version '$VERSION' (want 1.2.3 or 1.2.3-rc1)"
BUILD_NUMBER="${VERSION%%[!0-9.]*}" # CFBundleVersion: digits and dots only

case "$ARCH" in
  arm64 | aarch64) ARCH="arm64"; PBS_TRIPLE="aarch64-apple-darwin"; PBS_SHA256="$PBS_SHA256_ARM64" ;;
  x86_64) PBS_TRIPLE="x86_64-apple-darwin"; PBS_SHA256="$PBS_SHA256_X86_64" ;;
  *) die "unsupported --arch '$ARCH' (use arm64 or x86_64)" ;;
esac
HOST_ARCH="$(uname -m)"

if [[ "$NOTARIZE" == 1 ]]; then
  [[ "$SIGN_IDENTITY" != "-" ]] || die "--notarize needs a Developer ID identity (--sign), not an ad-hoc signature"
  : "${APPLE_ID:?--notarize needs APPLE_ID}"
  : "${APPLE_TEAM_ID:?--notarize needs APPLE_TEAM_ID}"
  : "${APPLE_APP_PASSWORD:?--notarize needs APPLE_APP_PASSWORD}"
fi

# How to run the bundled interpreter: natively, or under Rosetta when building x86_64 on Apple silicon.
PYRUN=()
if [[ "$ARCH" != "$HOST_ARCH" ]]; then
  [[ "$ARCH" == "x86_64" && "$HOST_ARCH" == "arm64" ]] || die "cannot build $ARCH on a $HOST_ARCH Mac"
  arch -x86_64 /usr/bin/true 2>/dev/null || die "building x86_64 on Apple silicon needs Rosetta (softwareupdate --install-rosetta)"
  PYRUN=(arch -x86_64)
fi

if [[ "$SIGN_IDENTITY" == "-" ]]; then
  SIGN_ARGS=(--force --sign -)
  SIGN_APP_ARGS=("${SIGN_ARGS[@]}")
  SIGN_EXE_ARGS=("${SIGN_ARGS[@]}")
  SIGN_MODE="ad-hoc"
else
  SIGN_ARGS=(--force --sign "$SIGN_IDENTITY" --options runtime --timestamp)
  SIGN_EXE_ARGS=("${SIGN_ARGS[@]}" --entitlements "$MACOS/entitlements.plist")
  SIGN_APP_ARGS=("${SIGN_EXE_ARGS[@]}")
  SIGN_MODE="Developer ID ($SIGN_IDENTITY)"
fi

NAME="CastMyMovie-$VERSION-macos-$ARCH"
DMG="$DIST/$NAME.dmg"
ZIP="$DIST/$NAME.zip"

printf 'CastMyMovie %s for %s, signing: %s%s\n' "$VERSION" "$ARCH" "$SIGN_MODE" "$([[ $NOTARIZE == 1 ]] && echo ', notarized')"

# ---- 0. clean slate ----------------------------------------------------------------------------------
step "Cleaning previous output"
rm -rf "$STAGE" "$APP" "$DMG" "$ZIP"
mkdir -p "$STAGE" "$DIST" "$CACHE"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

# ---- 1. Swift executable -----------------------------------------------------------------------------
if [[ -n "$EXECUTABLE" ]]; then
  step "Using the prebuilt executable $EXECUTABLE (skipping swift build)"
  [[ -x "$EXECUTABLE" ]] || die "$EXECUTABLE is not an executable file"
  cp "$EXECUTABLE" "$APP/Contents/MacOS/CastMyMovie"
else
  step "Building the Swift app (release, $ARCH)"
  SWIFT_ARGS=(build -c release --package-path "$MACOS" --scratch-path "$SCRATCH/swift" --product CastMyMovie)
  [[ "$ARCH" != "$HOST_ARCH" ]] && SWIFT_ARGS+=(--arch "$ARCH")
  swift "${SWIFT_ARGS[@]}"
  BIN_DIR="$(swift "${SWIFT_ARGS[@]}" --show-bin-path)"
  [[ -x "$BIN_DIR/CastMyMovie" ]] || die "swift build did not produce $BIN_DIR/CastMyMovie"
  cp "$BIN_DIR/CastMyMovie" "$APP/Contents/MacOS/CastMyMovie"
fi
chmod 755 "$APP/Contents/MacOS/CastMyMovie"
note "$(file -b "$APP/Contents/MacOS/CastMyMovie")"

# ---- 2. Info.plist and icon --------------------------------------------------------------------------
step "Writing Info.plist and the icon"
sed -e "s/@VERSION@/$VERSION/g" -e "s/@BUILD@/$BUILD_NUMBER/g" "$MACOS/Info.plist" >"$APP/Contents/Info.plist"
plutil -lint "$APP/Contents/Info.plist" >/dev/null
cp "$MACOS/icon/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
printf 'APPL????' >"$APP/Contents/PkgInfo"

# ---- 3. bundled Python -------------------------------------------------------------------------------
step "Fetching Python $PBS_PYTHON (python-build-standalone $PBS_TAG, $PBS_TRIPLE)"
PBS_FILE="cpython-$PBS_PYTHON+$PBS_TAG-$PBS_TRIPLE-install_only_stripped.tar.gz"
PBS_URL="https://github.com/astral-sh/python-build-standalone/releases/download/$PBS_TAG/${PBS_FILE//+/%2B}"
sha256_of() { shasum -a 256 "$1" | awk '{print $1}'; }
if [[ -f "$CACHE/$PBS_FILE" && "$(sha256_of "$CACHE/$PBS_FILE")" != "$PBS_SHA256" ]]; then
  note "cached download does not match the pinned checksum, fetching it again"
  rm -f "$CACHE/$PBS_FILE"
fi
if [[ ! -f "$CACHE/$PBS_FILE" ]]; then
  curl -fL --retry 3 --retry-delay 2 -o "$CACHE/$PBS_FILE.part" "$PBS_URL"
  mv "$CACHE/$PBS_FILE.part" "$CACHE/$PBS_FILE"
else
  note "using the cached download"
fi
GOT="$(sha256_of "$CACHE/$PBS_FILE")"
if [[ "$GOT" != "$PBS_SHA256" ]]; then
  rm -f "$CACHE/$PBS_FILE"
  die "SHA-256 of $PBS_FILE is $GOT, expected $PBS_SHA256"
fi
note "SHA-256 verified: $PBS_SHA256"

step "Extracting Python into the app"
mkdir "$STAGE/pbs"
tar -xzf "$CACHE/$PBS_FILE" -C "$STAGE/pbs"
[[ -x "$STAGE/pbs/python/bin/python3" ]] || die "unexpected archive layout: no python/bin/python3"
mv "$STAGE/pbs/python" "$APP/Contents/Resources/python"
PY_HOME="$APP/Contents/Resources/python"
PY="$PY_HOME/bin/python3"
# Run from the staging folder: from the checkout's root (as in CI), `import castmymovie` would find the source folder
# instead of the bundled copy. Every path passed to it is absolute.
py() { (cd "$STAGE" && PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 "${PYRUN[@]+"${PYRUN[@]}"}" "$PY" "$@"); }

step "Installing castmymovie and its dependencies (from the current source)"
# Build a wheel from a clean copy of the source, so a stale build/ folder in the checkout cannot leak in.
mkdir -p "$STAGE/src" "$STAGE/wheel"
cp "$ROOT/pyproject.toml" "$STAGE/src/"
[[ -f "$ROOT/README.md" ]] && cp "$ROOT/README.md" "$STAGE/src/"
[[ -f "$ROOT/LICENSE" ]] && cp "$ROOT/LICENSE" "$STAGE/src/"
rsync -a --exclude '__pycache__' --exclude '*.pyc' "$ROOT/castmymovie" "$STAGE/src/"
if ! py -m pip wheel --no-cache-dir --no-deps --wheel-dir "$STAGE/wheel" "$STAGE/src" >"$STAGE/wheel.log" 2>&1; then
  cat "$STAGE/wheel.log" >&2
  die "building the castmymovie wheel failed"
fi
WHEELS=("$STAGE"/wheel/castmymovie-*.whl)
[[ ${#WHEELS[@]} -eq 1 && -f "${WHEELS[0]}" ]] || die "expected exactly one castmymovie wheel in $STAGE/wheel"
py -m pip install --no-cache-dir --only-binary=:all: --quiet "${WHEELS[0]}"
INSTALLED_VERSION="$(py -c 'import castmymovie; print(castmymovie.__version__)')"
note "installed castmymovie $INSTALLED_VERSION"
[[ "$INSTALLED_VERSION" == "$VERSION" ]] || note "warning: the app is stamped $VERSION but the Python package says $INSTALLED_VERSION"

step "Pruning what the app never uses"
SIZE_BEFORE="$(du -sk "$PY_HOME" | awk '{print $1}')"
LIB="$PY_HOME/lib/python3.13"
# pip, setuptools and friends only built the install
rm -rf "$LIB"/site-packages/pip "$LIB"/site-packages/pip-*.dist-info \
  "$LIB"/site-packages/setuptools "$LIB"/site-packages/setuptools-*.dist-info \
  "$LIB"/site-packages/pkg_resources "$LIB"/site-packages/_distutils_hack \
  "$LIB"/site-packages/distutils-precedence.pth "$LIB"/site-packages/wheel "$LIB"/site-packages/wheel-*.dist-info \
  "$LIB"/site-packages/README.txt
# stdlib parts a movie casting app has no use for
rm -rf "$LIB"/test "$LIB"/idlelib "$LIB"/tkinter "$LIB"/turtledemo "$LIB"/turtle.py "$LIB"/ensurepip \
  "$LIB"/pydoc_data "$LIB"/config-3.13-darwin "$LIB"/__phello__ "$LIB"/antigravity.py "$LIB"/this.py \
  "$LIB"/venv "$LIB"/lib2to3 "$LIB"/unittest/test
rm -f "$LIB"/lib-dynload/_tkinter*.so "$LIB"/lib-dynload/_xxtestfuzz*.so "$LIB"/lib-dynload/xxsubtype*.so \
  "$LIB"/lib-dynload/_test*.so
# Tcl/Tk, headers, docs, pkg-config, the embedding library (the interpreter links its own copy of Python)
rm -rf "$PY_HOME"/lib/tcl* "$PY_HOME"/lib/tk* "$PY_HOME"/lib/itcl* "$PY_HOME"/lib/thread* "$PY_HOME"/lib/Tix* \
  "$PY_HOME"/lib/libtcl* "$PY_HOME"/lib/libtk* "$PY_HOME"/lib/pkgconfig "$PY_HOME"/lib/libpython*.dylib \
  "$PY_HOME"/lib/libpython*.tbd.in "$PY_HOME"/lib/libpython*.a "$PY_HOME"/include "$PY_HOME"/share
# bin/: keep python3 and the interpreter it points at. The other scripts have shebangs that name the build path.
find "$PY_HOME/bin" -mindepth 1 -maxdepth 1 ! -name python3 ! -name python3.13 -exec rm -rf {} +
# the packages' own test suites and caches
find "$LIB/site-packages" -type d \( -name tests -o -name test \) -prune -exec rm -rf {} + 2>/dev/null || true
find "$PY_HOME" -name '__pycache__' -type d -prune -exec rm -rf {} +
find "$PY_HOME" \( -name '*.pyc' -o -name '.DS_Store' \) -type f -delete

step "Checking the pruned Python still imports everything"
py -c "
import ssl, sqlite3, json, asyncio, ctypes, zlib, bz2, lzma, hashlib, socket, uuid, curses, readline
import zeroconf, rich, questionary, castmymovie
from castmymovie import engine, cast, nativecast, mediaserver, finder
print('imports ok, castmymovie', castmymovie.__version__, 'from', castmymovie.__file__)
"
PKG_FILE="$(py -c 'import castmymovie; print(castmymovie.__file__)')"
[[ "$PKG_FILE" == "$PY_HOME/lib/python3.13/site-packages/castmymovie/__init__.py" ]] || die "castmymovie is loaded from $PKG_FILE, not from the bundle"
if ! diff -rq -x __pycache__ -x '*.pyc' "$ROOT/castmymovie" "$LIB/site-packages/castmymovie"; then
  die "the bundled castmymovie differs from the source in $ROOT/castmymovie"
fi

step "Precompiling (the app never writes into the signed bundle)"
# unchecked-hash: the .pyc files are trusted as they are, whatever the mtime of the .py after a zip or dmg round trip.
py -m compileall -q -j 0 --invalidation-mode unchecked-hash "$PY_HOME/lib"
SIZE_AFTER="$(du -sk "$PY_HOME" | awk '{print $1}')"
note "Python: $((SIZE_BEFORE / 1024)) MB before pruning, $((SIZE_AFTER / 1024)) MB after"

# ---- 4. signing --------------------------------------------------------------------------------------
step "Signing ($SIGN_MODE)"
# Every Mach-O in the bundled Python first (libraries, extension modules, then the interpreter), then the app.
MACHO_LIST="$STAGE/macho.txt"
find "$PY_HOME" -type f \( -name '*.so' -o -name '*.dylib' -o -perm -u+x \) -print0 |
  xargs -0 file -- |
  sed -n 's/: *Mach-O .*//p' >"$MACHO_LIST"
[[ -s "$MACHO_LIST" ]] || die "found no Mach-O files in the bundled Python"
note "$(wc -l <"$MACHO_LIST" | tr -d ' ') Mach-O files in the bundled Python"
LIBS_LIST="$STAGE/macho-libs.txt"
EXES_LIST="$STAGE/macho-exes.txt"
grep -v "^$PY_HOME/bin/" "$MACHO_LIST" >"$LIBS_LIST" || true
grep "^$PY_HOME/bin/" "$MACHO_LIST" >"$EXES_LIST" || true
cs() { # codesign without its "replacing existing signature" chatter; real errors still show
  local out
  if ! out="$(codesign "$@" 2>&1)"; then
    printf '%s\n' "$out" >&2
    die "codesign failed: ${*: -1}"
  fi
}
while IFS= read -r f; do cs "${SIGN_ARGS[@]}" "$f"; done <"$LIBS_LIST"
while IFS= read -r f; do cs "${SIGN_EXE_ARGS[@]}" "$f"; done <"$EXES_LIST"
cs "${SIGN_APP_ARGS[@]}" "$APP"
while IFS= read -r f; do codesign --verify --strict "$f" 2>&1 || die "unsigned or broken signature: $f"; done <"$MACHO_LIST"
codesign --verify --deep --strict --verbose=2 "$APP"
note "app and all bundled Mach-O signatures verified"

# ---- 5. notarization (app) ---------------------------------------------------------------------------
notarize() { # notarize <file>: submit, wait, fail unless Accepted
  local out
  out="$(xcrun notarytool submit "$1" --apple-id "$APPLE_ID" --team-id "$APPLE_TEAM_ID" \
    --password "$APPLE_APP_PASSWORD" --wait 2>&1)" || true
  printf '%s\n' "$out" | sed 's/^/    /'
  if ! grep -Eq '^ *status: Accepted' <<<"$out"; then
    local id
    id="$(printf '%s\n' "$out" | awk '/^ *id:/ {print $2; exit}')"
    [[ -n "$id" ]] && xcrun notarytool log "$id" --apple-id "$APPLE_ID" --team-id "$APPLE_TEAM_ID" \
      --password "$APPLE_APP_PASSWORD" 2>&1 | sed 's/^/    /' || true
    die "notarization of $(basename "$1") was not accepted"
  fi
}
if [[ "$NOTARIZE" == 1 ]]; then
  step "Notarizing the app"
  ditto -c -k --keepParent "$APP" "$STAGE/notarize-app.zip"
  notarize "$STAGE/notarize-app.zip"
  xcrun stapler staple "$APP"
  xcrun stapler validate "$APP"
  spctl --assess --type execute --verbose=2 "$APP" 2>&1 | sed 's/^/    /' || true
fi

# ---- 6. DMG and ZIP ----------------------------------------------------------------------------------
step "Creating $NAME.dmg"
mkdir -p "$STAGE/dmg"
ditto "$APP" "$STAGE/dmg/CastMyMovie.app"
ln -s /Applications "$STAGE/dmg/Applications"
for attempt in 1 2 3; do
  if hdiutil create -volname CastMyMovie -srcfolder "$STAGE/dmg" -ov -format UDZO -fs HFS+ "$DMG" >/dev/null; then break; fi
  [[ "$attempt" == 3 ]] && die "hdiutil create failed three times"
  note "hdiutil create failed, retrying"
  sleep 3
done
if [[ "$SIGN_IDENTITY" != "-" ]]; then
  codesign --force --sign "$SIGN_IDENTITY" --timestamp "$DMG"
fi
if [[ "$NOTARIZE" == 1 ]]; then
  step "Notarizing the dmg"
  notarize "$DMG"
  xcrun stapler staple "$DMG"
fi

step "Creating $NAME.zip"
ditto -c -k --keepParent "$APP" "$ZIP"

step "Checksums"
(cd "$DIST" && shasum -a 256 CastMyMovie-"$VERSION"-macos-*.dmg CastMyMovie-"$VERSION"-macos-*.zip >SHA256SUMS)
sed 's/^/    /' "$DIST/SHA256SUMS"

rm -rf "$STAGE"
step "Done"
note "app: $APP ($(du -sh "$APP" | awk '{print $1}'))"
note "dmg: $DMG ($(du -h "$DMG" | awk '{print $1}'))"
note "zip: $ZIP ($(du -h "$ZIP" | awk '{print $1}'))"
