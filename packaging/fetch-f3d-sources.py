#!/usr/bin/env python3
"""Put the source code and licence notices of the f3d library (the live 3D view) into a
release's -sources folder, next to the other third-party sources.

    python3 packaging/fetch-f3d-sources.py  <Super_Duper-<version>-sources folder>

Writes <folder>/f3d/:
    README.txt         what each archive is, its version and licence
    LICENSES/<name>/   the licence and copyright files taken from each source archive,
                       plus f3d's own LICENSE.md / THIRD_PARTY_LICENSES.md from the wheel
    sources/           the source archives, as downloaded from upstream
and refreshes the f3d/ lines of <folder>/SHA256SUMS (and adds an f3d/ line to README.txt).

It also copies README.txt and LICENSES/ to packaging/f3d-licenses/ in the repository
(with a VERSION file): the AppImage build installs that copy as usr/share/doc/f3d/, so
the notices travel with the app without downloading the sources on every build. Commit
the copy after running this script.

What is in the pip wheel, and how it was built (checked for f3d 4.0.1):
the wheel is made by f3d-superbuild's release workflow (cibuildwheel) at tag v4.0.1,
with common-superbuild as a submodule and VTK at the commit named in f3d's own
.github/workflows/versions.json. libf3d.so links most libraries statically; FFmpeg
(LGPL), openh264, HDF5, NetCDF and libtiff are separate shared libraries in the wheel.
The versions below are the superbuild's pins, and match the version strings found in
the wheel's binaries. Projects the superbuild built but the wheel does not ship (mesa,
OSMesa, build tools) are left out; zstd and c-blosc are included because the
binaries refer to them.

When f3d is upgraded, the pins below must be checked again: the script refuses to run
when the f3d in the AppImage build environment is a different version.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor

F3D_VERSION = "4.0.1"
SUPERBUILD_COMMIT = "27fa920e675349a8c70a88d82793ea6606611b2e"   # common-superbuild, submodule of f3d-superbuild v4.0.1
VTK_COMMIT = "dbb73e9cc80d20821ae63949c5f80e72fa5ea240"          # f3d v4.0.1 versions.json
PV = "https://www.paraview.org/files/dependencies/"
GH = "https://github.com/"

# name, version, licence (SPDX), what it is, url, md5 from the recipe (None = not pinned by hash), file name
PROJECTS = [
    ("f3d", F3D_VERSION, "BSD-3-Clause", "the f3d library and its Python bindings",
     GH + f"f3d-app/f3d/archive/refs/tags/v{F3D_VERSION}.tar.gz", "4e7e3b385af31c9421dcc7e1ee1c0ad5", f"f3d-v{F3D_VERSION}.tar.gz"),
    ("f3d-superbuild", "v4.0.1", "BSD-3-Clause", "build recipe of the wheel, with its patches",
     GH + "f3d-app/f3d-superbuild/archive/refs/tags/v4.0.1.tar.gz", None, "f3d-superbuild-v4.0.1.tar.gz"),
    ("common-superbuild", SUPERBUILD_COMMIT[:7], "BSD-3-Clause", "build recipe used by f3d-superbuild, with its patches",
     # gitlab.kitware.com refuses scripted archive downloads, so this one is packed with git
     f"git+https://gitlab.kitware.com/paraview/common-superbuild.git@{SUPERBUILD_COMMIT}",
     None, f"common-superbuild-{SUPERBUILD_COMMIT[:7]}.tar.gz"),
    ("vtk", VTK_COMMIT[:10], "BSD-3-Clause (bundled third-party code: see LICENSES/vtk)", "VTK, the visualisation toolkit f3d is built on",
     GH + f"Kitware/VTK/archive/{VTK_COMMIT}.tar.gz", None, f"vtk-{VTK_COMMIT[:10]}.tar.gz"),
    ("occt", "7.9.3", "LGPL-2.1-only WITH OCCT-exception-1.0", "Open CASCADE Technology (STEP, IGES, BREP)",
     GH + "Open-Cascade-SAS/OCCT/archive/refs/tags/V7_9_3.tar.gz", "724d6ad98f138b9cda7576679b8bff94", "occt-V7_9_3.tar.gz"),
    ("ffmpeg", "9.0.1", "LGPL-2.1-or-later", "FFmpeg libavcodec and libavutil (built without GPL parts)",
     GH + "FFmpeg/FFmpeg/archive/refs/tags/n9.0.1.tar.gz", "7484fac66b42c149a6cd87744efae4d0", "ffmpeg-n9.0.1.tar.gz"),
    ("webifc", "0.77", "MPL-2.0", "web-ifc (IFC files)",
     GH + "ThatOpen/engine_web-ifc/archive/refs/tags/0.77.tar.gz", "b9fc504150899f3894741759f9bb8f41", "webifc-0.77.tar.gz"),
    ("assimp", "6.0.5", "BSD-3-Clause (bundled code: see LICENSES/assimp)", "Open Asset Import Library (3MF, FBX, DAE, ...)",
     GH + "assimp/assimp/archive/refs/tags/v6.0.5.tar.gz", "b15787a3bc2f022d01cda9aa712a6681", "assimp-v6.0.5.tar.gz"),
    ("draco", "1.5.7", "Apache-2.0", "Draco mesh compression",
     GH + "google/draco/archive/refs/tags/1.5.7.tar.gz", "b91def257264152be35c62f82f805d25", "draco-1.5.7.tar.gz"),
    ("alembic", "1.8.10", "BSD-3-Clause", "Alembic",
     PV + "alembic-1.8.10.tar.gz", "73d2ea132e334781978d1aeb2961be05", "alembic-1.8.10.tar.gz"),
    ("imath", "3.2.2", "BSD-3-Clause", "Imath",
     PV + "Imath-3.2.2.tar.gz", "e29f25ce926ac53d8e0a52197299f61b", "Imath-3.2.2.tar.gz"),
    ("openexr", "3.4.11", "BSD-3-Clause (includes libdeflate, MIT)", "OpenEXR",
     GH + "AcademySoftwareFoundation/openexr/archive/refs/tags/v3.4.11.tar.gz", "e0c1a315ccffa6f0ae94aa75602d58a7", "openexr-v3.4.11.tar.gz"),
    ("openjph", "0.27.3", "BSD-2-Clause", "OpenJPH (HTJ2K, used by OpenEXR)",
     GH + "aous72/OpenJPH/archive/refs/tags/0.27.3.tar.gz", "49f930145e000e85f14fbe5ac2ae4367", "openjph-0.27.3.tar.gz"),
    ("webp", "1.6.0", "BSD-3-Clause", "libwebp",
     GH + "webmproject/libwebp/archive/refs/tags/v1.6.0.tar.gz", "d498caf9323a24ce3ed40b84c22a32cd", "webp-v1.6.0.tar.gz"),
    ("imgui", "1.92.5", "MIT", "Dear ImGui (on-screen UI)",
     GH + "ocornut/imgui/archive/refs/tags/v1.92.5.tar.gz", "49b9bc2a3afe18bccb790d1c7427dc29", "imgui-v1.92.5.tar.gz"),
    ("openh264", "2.6.0", "BSD-2-Clause", "OpenH264 (video encoder used by FFmpeg)",
     GH + "cisco/openh264/archive/refs/tags/v2.6.0.tar.gz", "0b01f0279eca1c7bb65395ea350fa85c", "openh264-v2.6.0.tar.gz"),
    ("pybind11", "3.0.4", "BSD-3-Clause", "pybind11 (Python bindings)",
     GH + "pybind/pybind11/archive/refs/tags/v3.0.4.tar.gz", "933fa1b6b1fe34c9945ecb3fe67f5c4b", "pybind11-3.0.4.tar.gz"),
    ("pdal", "2.10.1", "BSD-3-Clause (bundled code: see LICENSES/pdal)", "PDAL (point clouds)",
     PV + "PDAL-2.10.1-src.tar.gz", "4e583cfc1ceadec42dff58ff4c8d671f", "PDAL-2.10.1-src.tar.gz"),
    ("gdal", "3.13.0", "MIT (bundled code: see LICENSES/gdal)", "GDAL (used by PDAL)",
     PV + "gdal-3.13.0.tar.gz", "3952db099b506d42039a57fd5fb9e371", "gdal-3.13.0.tar.gz"),
    ("proj", "9.8.1", "MIT", "PROJ (used by GDAL and PDAL)",
     PV + "proj-9.8.1.tar.gz", "337d10673c73377fb83d7c7ddbe8a5c4", "proj-9.8.1.tar.gz"),
    ("geotiff", "1.7.4", "MIT (with public-domain parts)", "libgeotiff",
     PV + "libgeotiff-1.7.4.tar.gz", "7806cc2c153b88eef63698d5edaa5913", "libgeotiff-1.7.4.tar.gz"),
    ("curl", "8.20.0", "curl", "libcurl (used by PROJ, GDAL)",
     PV + "curl-8.20.0.tar.xz", "b91d9edf299e693ced85db203206e1d4", "curl-8.20.0.tar.xz"),
    ("openssl", "3.6.1", "Apache-2.0", "OpenSSL",
     PV + "openssl-3.6.1.zip", "9a4af24952e00330799b51a1df7ef8f1", "openssl-3.6.1.zip"),
    ("hdf5", "1.14.2", "BSD-3-Clause (HDF5 licence)", "HDF5",
     PV + "hdf5-1_14_2.tar.gz", "dc95b307eb8a46335ec59e7ffa1948a4", "hdf5-1_14_2.tar.gz"),
    ("netcdf", "4.10.0", "BSD-3-Clause", "NetCDF-C",
     PV + "netcdf-c-4.10.0.tar.gz", "97e6f4aebff28b51fd9beee5cd272271", "netcdf-c-4.10.0.tar.gz"),
    ("szip", "2.1.1", "BSD-style (szip licence)", "szip (HDF5 compression)",
     PV + "szip-2.1.1.tar.gz", "dd579cf0f26d44afd10a0ad7291fc282", "szip-2.1.1.tar.gz"),
    ("tiff", "4.7.1", "libtiff", "libtiff",
     PV + "libtiff-v4.7.1.tar.gz", "ec48ea6266661f4dceb8b1e923c7b838", "libtiff-v4.7.1.tar.gz"),
    ("png", "1.6.58", "libpng-2.0", "libpng",
     PV + "libpng-1.6.58.tar.xz", "c6c372a9d7754c66e0b77a8d34987a3b", "libpng-1.6.58.tar.xz"),
    ("sqlite", "3.53.4", "blessing (public domain)", "SQLite",
     PV + "sqlite-autoconf-3530400.tar.gz", "ee54db5a5b04e77d4883ce0c051a1eba", "sqlite-autoconf-3530400.tar.gz"),
    ("zlib", "1.3.1", "Zlib", "zlib",
     PV + "zlib-1.3.1.tar.xz", "5e6af153311327e516690d300527ec9e", "zlib-1.3.1.tar.xz"),
    ("lz4", "1.9.4", "BSD-2-Clause (lib/, the part linked)", "LZ4",
     PV + "lz4-1.9.4.tar.gz", "e9286adb64040071c5e23498bf753261", "lz4-1.9.4.tar.gz"),
    ("xz", "5.8.4", "0BSD", "XZ Utils (liblzma)",
     PV + "xz-5.8.4.tar.xz", "8b2f092ad33e560bc04ffdbe3101daa7", "xz-5.8.4.tar.xz"),
    ("zstd", "1.5.7", "BSD-3-Clause OR GPL-2.0-only", "Zstandard",
     PV + "zstd-1.5.7.tar.gz", "780fc1896922b1bc52a4e90980cdda48", "zstd-1.5.7.tar.gz"),
    ("blosc", "1.21.6", "BSD-3-Clause", "c-blosc",
     PV + "c-blosc-1.21.6.tar.gz", "414d8317c2dd7f3629aad34b6962b6d1", "c-blosc-1.21.6.tar.gz"),
    ("jsonc", "0.18", "MIT", "json-c (used by PDAL/GDAL)",
     PV + "json-c-json-c-0.18-20240915.tar.gz", "97f1a79151cae859983afbc46b40b92c", "json-c-0.18-20240915.tar.gz"),
    ("nlohmannjson", "3.12.0", "MIT", "JSON for Modern C++",
     PV + "json-3.12.0.tar.gz", "c2528c3e04faccaaee44f1f8f3d30d99", "json-3.12.0.tar.gz"),
]

LICENCE_NAME = re.compile(r"licen[cs]|copying|copyright|notice|exception|patents|legal", re.I)
NOT_LICENCE = re.compile(r"\.(c|h|cc|cpp|cxx|hpp|hxx|py|cmake|in|sh|js|ts|java|html?|xml|json|ya?ml|png|svg|log)$", re.I)
LICENCE_DIR = re.compile(r"(^|/)licen[cs]es?/", re.I)
# Licences that are not in a file of their own: (project, file in the archive, lines kept from its top)
HEADER_NOTICES = [("sqlite", "sqlite3.c", 45)]
# Bundled third-party code lives in folders like these; their licence files are kept at any depth.
VENDOR_DIR = re.compile(r"(^|/)(thirdparty|third_party|third-party|contrib|vendor|external|extern|deps)(/|$)", re.I)
UA = {"User-Agent": "source-fetch/1.0"}


def fetch(job, dest: str) -> tuple[str, str | None]:
    name, _ver, _lic, _what, url, md5, filename = job
    path = os.path.join(dest, filename)
    if os.path.isfile(path) and (md5 is None or _digest(path, "md5") == md5):
        return path, None                                     # already here (rerun)
    if url.startswith("git+"):
        return path, _git_archive(name, url[4:], path)
    for _attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=600) as r, open(path + ".part", "wb") as fh:
                while chunk := r.read(1 << 20):
                    fh.write(chunk)
            if md5 and _digest(path + ".part", "md5") != md5:
                raise ValueError(f"MD5 mismatch (recipe says {md5})")
            os.replace(path + ".part", path)
            return path, None
        except Exception as exc:
            err = f"{name}: {exc}"
    return path, err


def _git_archive(name: str, spec: str, path: str) -> str | None:
    """Pack one exact commit of a git repository as a .tar.gz (None = done, else the error)."""
    import tempfile
    repo_url, commit = spec.rsplit("@", 1)
    prefix = os.path.basename(path)[: -len(".tar.gz")] + "/"
    with tempfile.TemporaryDirectory() as tmp:
        try:
            for cmd in (["git", "init", "-q", tmp],
                        ["git", "-C", tmp, "fetch", "-q", "--depth", "1", repo_url, commit],
                        ["git", "-C", tmp, "archive", "--format=tar.gz", f"--prefix={prefix}",
                         "-o", path + ".part", commit]):
                subprocess.run(cmd, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as exc:
            return f"{name}: {' '.join(exc.cmd[:4])}: {exc.stderr.strip()}"
    os.replace(path + ".part", path)
    return None


def _digest(path: str, algo: str) -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _members(path: str):
    """(relative path without the top folder, read-function) for every file in the archive."""
    if path.endswith(".zip"):
        zf = zipfile.ZipFile(path)
        for info in zf.infolist():
            if not info.is_dir():
                yield info.filename, (lambda i=info: zf.read(i))
    else:
        tf = tarfile.open(path)
        for m in tf:
            if m.isfile():
                yield m.name, (lambda m=m: tf.extractfile(m).read())


def licence_files(path: str):
    """Licence/copyright files of one source archive: (relative path, bytes)."""
    for name, read in _members(path):
        parts = name.split("/")
        rel = "/".join(parts[1:]) if len(parts) > 1 else name   # drop the archive's top folder
        if not rel or ".." in rel.split("/") or rel.startswith("/"):
            continue
        base = rel.rsplit("/", 1)[-1]
        if NOT_LICENCE.search(base) or not (LICENCE_NAME.search(base) or LICENCE_DIR.search(rel)):
            continue
        depth = rel.count("/")
        if depth <= 2 or VENDOR_DIR.search(rel):
            yield rel, read()


def header_notice(path: str, filename: str, lines: int) -> bytes | None:
    """The top of one source file, for a licence that lives only in the code (SQLite)."""
    for name, read in _members(path):
        if name.split("/")[-1] == filename and name.count("/") == 1:
            return b"\n".join(read().split(b"\n")[:lines]) + b"\n"
    return None


def wheel_licences(repo: str) -> str:
    """The licences folder of the f3d wheel in the AppImage build environment."""
    py = os.path.join(repo, "packaging", "build", "venv", "bin", "python")
    if not os.path.exists(py):
        sys.exit(f"{py} not found: run packaging/build-appimage.sh first")
    code = ("import importlib.metadata as m; d = m.distribution('f3d'); print(d.version); "
            "print(next(f.locate().parent for f in d.files if str(f).endswith('licenses/LICENSE.md')))")
    out = subprocess.run([py, "-I", "-c", code], capture_output=True, text=True, check=True).stdout.split("\n")
    if out[0].strip() != F3D_VERSION:
        sys.exit(f"the AppImage build has f3d {out[0].strip()}, these pins are for {F3D_VERSION}: "
                 "check the f3d-superbuild release of that version and update PROJECTS")
    return out[1].strip()


def main() -> int:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    out = os.path.abspath(sys.argv[1])
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    wheel_lic = wheel_licences(repo)
    root = os.path.join(out, "f3d")
    src_dir, lic_dir = os.path.join(root, "sources"), os.path.join(root, "LICENSES")
    os.makedirs(src_dir, exist_ok=True)

    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(lambda j: fetch(j, src_dir), PROJECTS))
    errors = [e for _p, e in results if e]
    if errors:
        print("download errors:\n  " + "\n  ".join(errors), file=sys.stderr)
        return 1

    # licence notices, taken from the archives themselves
    import shutil
    shutil.rmtree(lic_dir, ignore_errors=True)
    counts = {}
    for job, (path, _e) in zip(PROJECTS, results):
        n = 0
        for rel, data in licence_files(path):
            target = os.path.join(lic_dir, job[0], rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(data)
            n += 1
        for project, filename, keep in HEADER_NOTICES:
            if project == job[0] and (data := header_notice(path, filename, keep)):
                with open(os.path.join(lic_dir, project, f"{filename}.notice.txt"), "wb") as fh:
                    fh.write(data)
                n += 1
        counts[job[0]] = n
    os.makedirs(os.path.join(lic_dir, "f3d-wheel"), exist_ok=True)
    for f in ("LICENSE.md", "THIRD_PARTY_LICENSES.md"):
        shutil.copy(os.path.join(wheel_lic, f), os.path.join(lic_dir, "f3d-wheel", f))
    missing = [name for name, n in counts.items() if n == 0]
    if missing:
        print(f"no licence file found in: {missing}", file=sys.stderr)
        return 1

    width = max(len(p[0]) for p in PROJECTS)
    lines = [
        f"f3d {F3D_VERSION} (the live 3D model view) and the libraries inside its pip wheel.",
        "",
        "The wheel was built by f3d-superbuild v4.0.1 (release workflow, cibuildwheel) with",
        f"common-superbuild {SUPERBUILD_COMMIT[:7]} and VTK commit {VTK_COMMIT[:10]}; both recipes are in",
        "sources/, with the patches they apply. (In the AppImage, sources/ means the f3d/ folder",
        "of the release's -sources.tar.) Versions match the version strings in the",
        "wheel's binaries. FFmpeg (LGPL), OpenH264, HDF5, NetCDF and libtiff are separate",
        "shared libraries in the app; the others are linked into libf3d.so.",
        "",
        "LICENSES/<name>/ holds the licence and copyright files of each source archive",
        "(including the bundled third-party code inside VTK, Assimp, GDAL, PDAL, ...).",
        "LICENSES/f3d-wheel/ holds the licence files shipped in the f3d wheel itself.",
        "SQLite has no licence file: it is public domain, see LICENSES/sqlite/sqlite3.c.notice.txt",
        "(the other files there belong to its build tools).",
        "",
        f"{'name':<{width}}  {'version':<11} licence",
    ]
    for name, ver, lic, what, _url, _md5, filename in PROJECTS:
        lines.append(f"{name:<{width}}  {ver:<11} {lic}")
        lines.append(f"{'':<{width}}  {'':<11} {what}; sources/{filename}")
    with open(os.path.join(root, "README.txt"), "w") as fh:
        fh.write("\n".join(lines) + "\n")

    # the copy in the repository, installed into the AppImage by build-appimage.sh
    repo_copy = os.path.join(repo, "packaging", "f3d-licenses")
    shutil.rmtree(repo_copy, ignore_errors=True)
    shutil.copytree(lic_dir, os.path.join(repo_copy, "LICENSES"))
    shutil.copy(os.path.join(root, "README.txt"), os.path.join(repo_copy, "README.txt"))
    with open(os.path.join(repo_copy, "VERSION"), "w") as fh:
        fh.write(F3D_VERSION + "\n")

    # checksums: replace the f3d/ lines of SHA256SUMS
    sums_path = os.path.join(out, "SHA256SUMS")
    keep = []
    if os.path.exists(sums_path):
        keep = [l for l in open(sums_path).read().splitlines() if l and not l.split("  ", 1)[-1].startswith("f3d/")]
    new = []
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            p = os.path.join(dirpath, f)
            new.append(f"{_digest(p, 'sha256')}  {os.path.relpath(p, out)}")
    with open(sums_path, "w") as fh:
        fh.write("\n".join(keep + sorted(new, key=lambda l: l.split('  ', 1)[1])) + "\n")

    readme = os.path.join(out, "README.txt")
    entry = "f3d/          f3d and the libraries in its wheel (VTK, OCCT, FFmpeg, ...), their licences and build recipe"
    if os.path.exists(readme):
        text = open(readme).read()
        if "\nf3d/" not in text:
            text = re.sub(r"(\nlauncher/[^\n]*\n)", r"\1" + entry + "\n", text, count=1) \
                if "\nlauncher/" in text else text + entry + "\n"
            with open(readme, "w") as fh:
                fh.write(text)

    size = sum(os.path.getsize(os.path.join(d, f)) for d, _s, fs in os.walk(root) for f in fs)
    print(f"{len(PROJECTS)} source archives, {sum(counts.values())} licence files, {size / 1e6:.0f} MB in {root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
