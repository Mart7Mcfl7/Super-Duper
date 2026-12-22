#!/usr/bin/env bash
# Build the portable Super Duper app: one AppImage file with everything inside
# (Python, Qt + the audio/video player, numpy, PyAV, mutagen, blake3, the f3d library
# for the live 3D model view, and the official 7-Zip program for looking inside .rar/.7z
# archives). No test files.
#
#   packaging/build-appimage.sh          ->  dist/Super_Duper-<version>-x86_64.AppImage
#
# Work files go to packaging/build/ (its own venv; your .venv is not touched).
# After building, the AppImage is checked with --selftest and --selftest-workers.
# Note: the AppImage runs on Linux systems with the same or a NEWER glibc than the
# build machine. Releases are built with packaging/build-release.sh, which runs this script
# in an Ubuntu 24.04 container.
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

# 7-Zip, bundled as a SEPARATE program (run with subprocess, never linked into the
# app). The official build is used because distro builds often have RAR removed.
# Licence (LGPL-2.1+, BSD parts, unRAR restriction): its License.txt goes into the
# AppImage, and its source archive below must go into the release's -sources.tar.
SEVENZIP_VERSION="26.06"
SEVENZIP_BASE="https://github.com/ip7z/7zip/releases/download/$SEVENZIP_VERSION"
SEVENZIP_BIN="7z2606-linux-x64.tar.xz"
SEVENZIP_BIN_SHA256="2b539cf067b2ad48e1baa5093dbaa8818b73542d1222a0ffde9dc5f2922ea62e"
SEVENZIP_SRC="7z2606-src.tar.xz"
SEVENZIP_SRC_SHA256="a4e374c8f864f51df48c2cfd0e1413ec3b2ea030deae852d6a655402ebb61ac4"

# f3d (live 3D view) is pinned exactly: packaging/fetch-f3d-sources.py holds the sources
# and licences of this version's wheel, and must be updated together with it.
F3D_VERSION="$(sed -n 's/^F3D_VERSION = "\(.*\)"/\1/p' "$PKG/fetch-f3d-sources.py")"

VERSION="${VERSION:-$(git -C "$ROOT" describe --tags --always --dirty 2>/dev/null || echo dev)}"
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
    -r "$ROOT/requirements-3d.txt" \
    "f3d==$F3D_VERSION" \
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
    --collect-all f3d \
    "$ROOT/gui.py"

# f3d and Qt both bring a libavcodec.so (and libavutil.so) of the same name. PyInstaller
# links one of them into the top folder, which is searched first: it must be Qt's, or the
# player ends the app on the first video (f3d's copy has almost no codecs).
INTERNAL="$BUILD/dist/super-duper/_internal"
for lib in "$INTERNAL"/PySide6/Qt/lib/lib{av,sw}*.so.*; do
    ln -sfn "PySide6/Qt/lib/$(basename "$lib")" "$INTERNAL/$(basename "$lib")"
done

say "Assemble the AppDir"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/lib"
cp -a "$BUILD/dist/super-duper" "$APPDIR/usr/lib/super-duper"
install -m 755 "$PKG/AppRun" "$APPDIR/AppRun"
install -m 644 "$ROOT/LICENSE" "$APPDIR/LICENSE"
install -m 644 "$PKG/super-duper.desktop" "$APPDIR/super-duper.desktop"
install -m 644 "$PKG/super-duper.svg" "$APPDIR/super-duper.svg"
ln -s super-duper.svg "$APPDIR/.DirIcon"

say "Add 7-Zip $SEVENZIP_VERSION (official build, checksum-verified)"
SZ="$BUILD/7zip-$SEVENZIP_VERSION"
mkdir -p "$SZ"
for pair in "$SEVENZIP_BIN $SEVENZIP_BIN_SHA256" "$SEVENZIP_SRC $SEVENZIP_SRC_SHA256"; do
    set -- $pair
    if [[ ! -f "$SZ/$1" ]]; then
        curl -fsSL -o "$SZ/$1.part" "$SEVENZIP_BASE/$1"
        echo "$2  $SZ/$1.part" | sha256sum -c --quiet -
        mv "$SZ/$1.part" "$SZ/$1"
    fi
    echo "$2  $SZ/$1" | sha256sum -c --quiet -
done
tar -xJf "$SZ/$SEVENZIP_BIN" -C "$SZ" 7zzs License.txt readme.txt
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/doc/7-Zip"
install -m 755 "$SZ/7zzs" "$APPDIR/usr/bin/7zz"          # the static build: no glibc needs
install -m 644 "$SZ/License.txt" "$APPDIR/usr/share/doc/7-Zip/License.txt"
install -m 644 "$SZ/readme.txt" "$APPDIR/usr/share/doc/7-Zip/readme.txt"
"$APPDIR/usr/bin/7zz" i | grep -qE '^ .* Rar5? ' || { echo "the bundled 7-Zip cannot read RAR" >&2; exit 1; }

say "Add the f3d license notices"
# packaging/f3d-licenses/ is made by packaging/fetch-f3d-sources.py from the source
# archives of f3d and every library in its wheel; the wheel's own files are added on top.
F3D_DOCS="$PKG/f3d-licenses"
[[ "$(cat "$F3D_DOCS/VERSION" 2>/dev/null)" == "$F3D_VERSION" ]] \
    || { echo "packaging/f3d-licenses is not for f3d $F3D_VERSION: run packaging/fetch-f3d-sources.py" >&2; exit 1; }
F3D_LICENSES="$("$VENV/bin/python" -c '
import importlib.metadata as m
print(next(f.locate().parent for f in m.distribution("f3d").files if str(f).endswith("licenses/LICENSE.md")))')"
mkdir -p "$APPDIR/usr/share/doc/f3d"
cp -r "$F3D_DOCS/LICENSES" "$APPDIR/usr/share/doc/f3d/LICENSES"
install -m 644 "$F3D_DOCS/README.txt" "$F3D_DOCS/VERSION" "$APPDIR/usr/share/doc/f3d/"
install -m 644 "$F3D_LICENSES/LICENSE.md" "$F3D_LICENSES/THIRD_PARTY_LICENSES.md" "$APPDIR/usr/share/doc/f3d/"
find "$APPDIR/usr/share/doc/f3d" -type d -exec chmod 755 {} + && find "$APPDIR/usr/share/doc/f3d" -type f -exec chmod 644 {} +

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
echo
echo "Release reminder: the -sources.tar must include the 7-Zip source:"
echo "  $SZ/$SEVENZIP_SRC"
echo "and f3d's sources and licence notices (needs this build environment):"
echo "  python3 packaging/fetch-f3d-sources.py <the Super_Duper-<version>-sources folder>"
