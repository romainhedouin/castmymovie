# Releasing the Mac app

A release is a tag. Pushing `vX.Y.Z` builds the app for Apple silicon and Intel on GitHub's runners and publishes
one GitHub Release with the `.dmg` and `.zip` of each, and a `SHA256SUMS` file.

## Cut a release

1. Pick the version, say `0.4.0`, and set it in both places (the release workflow refuses a mismatch):
   - `__version__` in `castmymovie/__init__.py`
   - `version` in `pyproject.toml`
2. Commit, and wait for CI on `main` to pass (tests, then a build of the app with a smoke test).
3. Tag and push:

   ```
   git tag v0.4.0
   git push origin v0.4.0
   ```

4. Watch the **Release** workflow in the Actions tab. When it ends, the release is at
   `https://github.com/romainhedouin/castmymovie/releases/tag/v0.4.0`, with generated notes under an install
   section. A version with a dash (`0.4.0-rc1`) is marked as a pre-release.

To try the whole thing without publishing, run the Release workflow by hand (Actions > Release > Run workflow) on
any branch and leave *publish* off. It builds both architectures, smoke-tests them, and keeps the files as
workflow artifacts for 7 days. To publish by hand instead of from the tag push, run it from the tag
(*Use workflow from > Tags > v0.4.0*) with *publish* on. If the release already exists, its files are replaced.

If the workflow fails the version check, delete the tag (`git push origin :refs/tags/v0.4.0`, `git tag -d v0.4.0`),
fix the versions, and tag again.

## What the workflow does

`.github/workflows/release.yml`:

1. **check**: the tag must be `v` + `__version__`, and `__version__` must equal the `pyproject.toml` version.
2. **build**, once per architecture: `macos/build-app.sh`, then `--smoke-test` of the packaged app and a direct
   `hello` to the bundled Python (`.github/actions/smoke-test`). Runners: `macos-26` (Apple silicon) and
   `macos-26-intel` (Intel). If GitHub retires the Intel runner image, delete the `x86_64` matrix entry and ship
   Apple silicon only; check the labels in
   [GitHub's runner list](https://docs.github.com/en/actions/using-github-hosted-runners/about-github-hosted-runners).
3. **release**: gathers the files, writes one `SHA256SUMS`, and runs `gh release create`.

`.github/workflows/ci.yml` runs on every push to `main` and on pull requests: the unit tests (Python 3.12, ffmpeg
from Homebrew), and a build plus smoke test of the app, with the `.dmg` kept for 3 days.

## Signing and notarization

Without secrets the app is signed ad-hoc: it runs, but macOS blocks the first launch (the release notes then tell
people to use *Open Anyway* or `xattr -dr com.apple.quarantine`). With an Apple Developer ID the app is signed with
the hardened runtime, notarized and stapled, and opens normally. Add these repository secrets (Settings > Secrets
and variables > Actions); the workflow notices them by itself:

| Secret | What |
|---|---|
| `MACOS_CERT_P12` | the *Developer ID Application* certificate and its private key, exported from Keychain Access as `.p12`, base64: `base64 -i cert.p12 \| pbcopy` |
| `MACOS_CERT_PASSWORD` | the password you set when exporting the `.p12` |
| `MACOS_SIGN_IDENTITY` | the certificate's name, e.g. `Developer ID Application: Your Name (TEAMID)` (`security find-identity -v -p codesigning`) |
| `APPLE_ID` | your Apple ID email |
| `APPLE_TEAM_ID` | the 10 character team ID |
| `APPLE_APP_PASSWORD` | an app-specific password from appleid.apple.com (not your Apple ID password) |

The certificate is imported into a temporary keychain that is deleted at the end of the job. With the first three
only, the app is signed but not notarized, and the workflow warns about it. Notarization needs all six, and the
build fails if Apple rejects the app (the log is printed).

Signing happens in `macos/build-app.sh`: every Mach-O file in the bundled Python first, then the app, with
`macos/entitlements.plist` (hardened runtime; the only entitlement is `disable-library-validation`, so the bundled
interpreter may load its extension modules whatever signed them).

## Build locally

```
macos/build-app.sh                       # ad-hoc signed, for this Mac's architecture
macos/build-app.sh --version 0.4.0-dev   # stamp another version
macos/build-app.sh --sign "Developer ID Application: Your Name (TEAMID)" --notarize   # with APPLE_ID, APPLE_TEAM_ID, APPLE_APP_PASSWORD set
```

It needs a Swift toolchain (Xcode, or the Command Line Tools if they build the app) and a network connection. It writes
`dist/CastMyMovie.app`, `dist/CastMyMovie-<version>-macos-<arch>.dmg`, the `.zip`, and `dist/SHA256SUMS`, and can be
re-run: it rebuilds the app from scratch each time. Swift builds in `macos/.build-app/` (so it does not disturb
`swift build` in `macos/.build/`); the Python download is cached in `macos/.cache/`.
`--arch x86_64` on an Apple silicon Mac needs Rosetta to run the Intel Python while installing packages. Releases
build each architecture on its own runner instead.

What it does:

1. `swift build -c release` and copy the `CastMyMovie` executable into the bundle.
2. `Info.plist` from `macos/Info.plist` (version filled in) and `macos/icon/AppIcon.icns`.
3. Downloads [python-build-standalone](https://github.com/astral-sh/python-build-standalone) CPython 3.13
   (`install_only_stripped`), checks its SHA-256 against the value pinned at the top of the script, and unpacks it
   to `Contents/Resources/python`.
4. Builds a wheel of this checkout (from a clean copy, so a stale `build/` folder cannot leak in) and installs it
   with its dependencies into that Python, wheels only.
5. Removes what the app never uses (pip, tests, IDLE, Tk, headers, scripts whose shebangs name the build path), checks
   everything still imports, and precompiles, because the signed bundle must never be written to.
6. Signs, builds the `.dmg` (with an `Applications` shortcut) and `.zip`, and writes the checksums.

The app is about 70 MB (about 28 MB as a `.dmg`).

### Updating the bundled Python

The release and its two checksums are pinned at the top of `macos/build-app.sh`. To move to a newer release:

```
gh api repos/astral-sh/python-build-standalone/releases/latest --jq .tag_name
gh release download <tag> -R astral-sh/python-build-standalone -p SHA256SUMS
grep -E 'cpython-3\.13\.[0-9]+\+<tag>-(aarch64|x86_64)-apple-darwin-install_only_stripped' SHA256SUMS
```

Set `PBS_TAG`, `PBS_PYTHON` and the two `PBS_SHA256_*` values, then build. The lib folder name `python3.13` is also in
the script: change it if you move to another minor version.

### The icon

`macos/icon/AppIcon.icns` is committed. `macos/icon/make-icon.sh` redraws it from `macos/icon/make-icon.swift`
(CoreGraphics, no assets) and refreshes `AppIcon-1024.png`.

## Develop the app against a checkout

You do not need to build the bundle to work on the app. Without a bundled Python the app looks for
`$CASTMYMOVIE_PYTHON`, then the terminal install's `~/.local/share/castmymovie/venv/bin/python3`, and puts
`$CASTMYMOVIE_SRC` on `PYTHONPATH`, so it runs the code in your checkout:

```
python3 -m venv .venv && .venv/bin/pip install -e .
export CASTMYMOVIE_PYTHON="$PWD/.venv/bin/python3"
export CASTMYMOVIE_SRC="$PWD"
swift run --package-path macos CastMyMovie
```

Check the backend alone, the way the app starts it:

```
printf '{"id":1,"cmd":"hello"}\n' | "$CASTMYMOVIE_PYTHON" -m castmymovie.service
```

See [the protocol notes](gui-protocol.md) for the messages and for the environment the app gives the backend.
