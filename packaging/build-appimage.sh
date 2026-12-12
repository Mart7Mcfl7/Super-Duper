#!/usr/bin/env bash
# Build the portable Super Duper app: one AppImage file with everything inside
# (Python, Qt + the audio/video player, numpy, PyAV, mutagen, blake3). No test files.
#
#   packaging/build-appimage.sh          ->  dist/Super_Duper-<version>-x86_64.AppImage
#
# Work files go to packaging/build/ (its own venv; your .venv is not touched).
# After building, the AppImage is checked with --selftest and --selftest-workers.
# Note: the AppImage runs on Linux systems with the same or a NEWER glibc than the
# build machine. Build on an older distro (or in CI) for wider compatibility.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PKG="$ROOT/packaging"
BUILD="$PKG/build"
VENV="$BUILD/venv"
APPDIR="$BUILD/AppDir"
PYTHON="${PYTHON:-python3}"

PYINSTALLER_VERSION="6.22.3"
APPIMAGETOOL_URL="https://github.com/AppImage/appimagetool/releases/download/1.9.0/appimagetool-x86_64.AppImage"
APPIMAGETOOL_SHA256="46fdd785094c7f6e545b61afcfb0f3d98d8eab243f644b4b17698c01d06083d1"

VERSION="$(git -C "$ROOT" describe --tags --always --dirty 2>/dev/null || echo dev)"
OUT="$ROOT/dist/Super_Duper-$VERSION-x86_64.AppImage"

say() { printf '\n== %s\n' "$*"; }

say "Build environment ($BUILD/venv)"
mkdir -p "$BUILD"
[[ -x "$VENV/bin/python" ]] || "$PYTHON" -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q \
    -r "$ROOT/requirements.txt" \
    -r "$ROOT/requirements-audio.txt" \
    -r "$ROOT/requirements-images.txt" \
    -r "$ROOT/requirements-video.txt" \
    "pyinstaller==$PYINSTALLER_VERSION"

say "Bundle the app with PyInstaller"
rm -rf "$BUILD/pyinstaller" "$BUILD/dist"
# The test helpers (make_test_data, selftest_workers) are small code modules that are
# imported only for --selftest / --selftest-workers; the testdata/ folder is never added.
"$VENV/bin/pyinstaller" --noconfirm --clean --log-level WARN \
    --onedir --name super-duper \
    --workpath "$BUILD/pyinstaller" --specpath "$BUILD/pyinstaller" --distpath "$BUILD/dist" \
    --paths "$ROOT" \
    --exclude-module tkinter \
    "$ROOT/gui.py"

say "Assemble the AppDir"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/lib"
cp -a "$BUILD/dist/super-duper" "$APPDIR/usr/lib/super-duper"
install -m 755 "$PKG/AppRun" "$APPDIR/AppRun"
install -m 644 "$ROOT/LICENSE" "$APPDIR/LICENSE"
install -m 644 "$PKG/super-duper.desktop" "$APPDIR/super-duper.desktop"
install -m 644 "$PKG/super-duper.svg" "$APPDIR/super-duper.svg"
ln -s super-duper.svg "$APPDIR/.DirIcon"
if find "$APPDIR" -name testdata -print -quit | grep -q .; then
    echo "A testdata folder ended up in the bundle - refusing to build." >&2; exit 1
fi

say "Get appimagetool (checksum-verified)"
TOOL="$BUILD/appimagetool-1.9.0"
if [[ ! -x "$TOOL" ]]; then
    curl -fsSL -o "$TOOL.part" "$APPIMAGETOOL_URL"
    echo "$APPIMAGETOOL_SHA256  $TOOL.part" | sha256sum -c --quiet -
    chmod +x "$TOOL.part" && mv "$TOOL.part" "$TOOL"
fi
echo "$APPIMAGETOOL_SHA256  $TOOL" | sha256sum -c --quiet -

say "Pack the AppImage"
mkdir -p "$ROOT/dist"
rm -f "$OUT"
# Extract-and-run: building does not need FUSE on this machine.
APPIMAGE_EXTRACT_AND_RUN=1 ARCH=x86_64 "$TOOL" --no-appstream "$APPDIR" "$OUT" >"$BUILD/appimagetool.log" 2>&1 \
    || { cat "$BUILD/appimagetool.log" >&2; exit 1; }
chmod +x "$OUT"

say "Check the AppImage (temporary home folder, so your real settings are not touched)"
CHECK_HOME="$(mktemp -d)"
trap 'rm -rf "$CHECK_HOME"' EXIT
run_check() {
    env HOME="$CHECK_HOME" XDG_CONFIG_HOME="$CHECK_HOME/.config" XDG_DATA_HOME="$CHECK_HOME/.local/share" \
        XDG_CACHE_HOME="$CHECK_HOME/.cache" QT_QPA_PLATFORM=offscreen APPIMAGE_EXTRACT_AND_RUN=1 \
        timeout 300 "$OUT" "$@"
}
run_check --selftest | tail -1
run_check --selftest-workers | tail -6

say "Done"
ls -lh "$OUT"
sha256sum "$OUT"
