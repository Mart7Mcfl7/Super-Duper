f3d 4.0.1 (the live 3D model view) and the libraries inside its pip wheel.

The wheel was built by f3d-superbuild v4.0.1 (release workflow, cibuildwheel) with
common-superbuild 27fa920 and VTK commit dbb73e9cc8; both recipes are in
sources/, with the patches they apply. (In the AppImage, sources/ means the f3d/ folder
of the release's -sources.tar.) Versions match the version strings in the
wheel's binaries. FFmpeg (LGPL), OpenH264, HDF5, NetCDF and libtiff are separate
shared libraries in the app; the others are linked into libf3d.so.

LICENSES/<name>/ holds the licence and copyright files of each source archive
(including the bundled third-party code inside VTK, Assimp, GDAL, PDAL, ...).
LICENSES/f3d-wheel/ holds the licence files shipped in the f3d wheel itself.
SQLite has no licence file: it is public domain, see LICENSES/sqlite/sqlite3.c.notice.txt
(the other files there belong to its build tools).

name               version     licence
f3d                4.0.1       BSD-3-Clause
                               the f3d library and its Python bindings; sources/f3d-v4.0.1.tar.gz
f3d-superbuild     v4.0.1      BSD-3-Clause
                               build recipe of the wheel, with its patches; sources/f3d-superbuild-v4.0.1.tar.gz
common-superbuild  27fa920     BSD-3-Clause
                               build recipe used by f3d-superbuild, with its patches; sources/common-superbuild-27fa920.tar.gz
vtk                dbb73e9cc8  BSD-3-Clause (bundled third-party code: see LICENSES/vtk)
                               VTK, the visualisation toolkit f3d is built on; sources/vtk-dbb73e9cc8.tar.gz
occt               7.9.3       LGPL-2.1-only WITH OCCT-exception-1.0
                               Open CASCADE Technology (STEP, IGES, BREP); sources/occt-V7_9_3.tar.gz
ffmpeg             9.0.1       LGPL-2.1-or-later
                               FFmpeg libavcodec and libavutil (built without GPL parts); sources/ffmpeg-n9.0.1.tar.gz
webifc             0.77        MPL-2.0
                               web-ifc (IFC files); sources/webifc-0.77.tar.gz
assimp             6.0.5       BSD-3-Clause (bundled code: see LICENSES/assimp)
                               Open Asset Import Library (3MF, FBX, DAE, ...); sources/assimp-v6.0.5.tar.gz
draco              1.5.7       Apache-2.0
                               Draco mesh compression; sources/draco-1.5.7.tar.gz
alembic            1.8.10      BSD-3-Clause
                               Alembic; sources/alembic-1.8.10.tar.gz
imath              3.2.2       BSD-3-Clause
                               Imath; sources/Imath-3.2.2.tar.gz
openexr            3.4.11      BSD-3-Clause (includes libdeflate, MIT)
                               OpenEXR; sources/openexr-v3.4.11.tar.gz
openjph            0.27.3      BSD-2-Clause
                               OpenJPH (HTJ2K, used by OpenEXR); sources/openjph-0.27.3.tar.gz
webp               1.6.0       BSD-3-Clause
                               libwebp; sources/webp-v1.6.0.tar.gz
imgui              1.92.5      MIT
                               Dear ImGui (on-screen UI); sources/imgui-v1.92.5.tar.gz
openh264           2.6.0       BSD-2-Clause
                               OpenH264 (video encoder used by FFmpeg); sources/openh264-v2.6.0.tar.gz
pybind11           3.0.4       BSD-3-Clause
                               pybind11 (Python bindings); sources/pybind11-3.0.4.tar.gz
pdal               2.10.1      BSD-3-Clause (bundled code: see LICENSES/pdal)
                               PDAL (point clouds); sources/PDAL-2.10.1-src.tar.gz
gdal               3.13.0      MIT (bundled code: see LICENSES/gdal)
                               GDAL (used by PDAL); sources/gdal-3.13.0.tar.gz
proj               9.8.1       MIT
                               PROJ (used by GDAL and PDAL); sources/proj-9.8.1.tar.gz
geotiff            1.7.4       MIT (with public-domain parts)
                               libgeotiff; sources/libgeotiff-1.7.4.tar.gz
curl               8.20.0      curl
                               libcurl (used by PROJ, GDAL); sources/curl-8.20.0.tar.xz
openssl            3.6.1       Apache-2.0
                               OpenSSL; sources/openssl-3.6.1.zip
hdf5               1.14.2      BSD-3-Clause (HDF5 licence)
                               HDF5; sources/hdf5-1_14_2.tar.gz
netcdf             4.10.0      BSD-3-Clause
                               NetCDF-C; sources/netcdf-c-4.10.0.tar.gz
szip               2.1.1       BSD-style (szip licence)
                               szip (HDF5 compression); sources/szip-2.1.1.tar.gz
tiff               4.7.1       libtiff
                               libtiff; sources/libtiff-v4.7.1.tar.gz
png                1.6.58      libpng-2.0
                               libpng; sources/libpng-1.6.58.tar.xz
sqlite             3.53.4      blessing (public domain)
                               SQLite; sources/sqlite-autoconf-3530400.tar.gz
zlib               1.3.1       Zlib
                               zlib; sources/zlib-1.3.1.tar.xz
lz4                1.9.4       BSD-2-Clause (lib/, the part linked)
                               LZ4; sources/lz4-1.9.4.tar.gz
xz                 5.8.4       0BSD
                               XZ Utils (liblzma); sources/xz-5.8.4.tar.xz
zstd               1.5.7       BSD-3-Clause OR GPL-2.0-only
                               Zstandard; sources/zstd-1.5.7.tar.gz
blosc              1.21.6      BSD-3-Clause
                               c-blosc; sources/c-blosc-1.21.6.tar.gz
jsonc              0.18        MIT
                               json-c (used by PDAL/GDAL); sources/json-c-0.18-20240915.tar.gz
nlohmannjson       3.12.0      MIT
                               JSON for Modern C++; sources/json-3.12.0.tar.gz
