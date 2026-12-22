#!/usr/bin/env bash
# Build the RELEASE AppImage inside an Ubuntu 24.04 container (needs Docker), so it runs
# on Ubuntu 24.04 and every system with the same or a newer glibc (2.39).
#
#   packaging/build-release.sh v0.3.0-beta   ->  dist/Super_Duper-v0.3.0-beta-x86_64.AppImage
#
# Builds the last COMMIT (git archive HEAD), never uncommitted changes. Work files stay in
# packaging/build/release/, including the build environment, which the sources archive needs.
set -euo pipefail
VERSION="${1:?usage: packaging/build-release.sh <version, e.g. v0.3.0-beta>}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$ROOT/packaging/build/release"
IMAGE="super-duper-build:ubuntu24.04"

docker build -t "$IMAGE" "$ROOT/packaging/ubuntu24.04"
rm -rf "$WORK"
CACHE="$ROOT/packaging/build/release-home"   # downloads, kept between builds
mkdir -p "$WORK" "$CACHE" "$ROOT/dist"
git -C "$ROOT" archive HEAD | tar -x -C "$WORK"
# As your own user, so nothing root-owned is left behind.
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/cache -e VERSION="$VERSION" \
    -e PIP_CONSTRAINT=/work/packaging/constraints.txt \
    -v "$WORK:/work" -v "$CACHE:/cache" -w /work "$IMAGE" bash packaging/build-appimage.sh
OUT="Super_Duper-$VERSION-x86_64.AppImage"
cp "$WORK/dist/$OUT" "$ROOT/dist/$OUT"
(cd "$ROOT/dist" && sha256sum "$OUT" > "$OUT.sha256")
ls -lh "$ROOT/dist/$OUT"
