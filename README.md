# Super Duper - a safety-first duplicate file finder

> **Beta.** It is built to be cautious, but it moves files. **Back up anything you care about first.** Files only ever go to your system Trash (never permanently deleted), and **Undo last Trash** restores the most recent run, but Undo cannot restore files you have already emptied from the Trash. Developed and tested on Linux with Python 3.14; the test suite also runs on Python 3.12 in CI. Other platforms are untested.

Finds duplicate files and moves the extra copies to the system Trash. It also finds the *same music*, the *same picture*, the *same video* and the *same 3D print model* saved more than once — even when tags, size, encoding or quality differ — and lets you preview, play and compare the copies side by side before you decide.

## Highlights
- **Verified by content**: Trash is only offered after a full-file BLAKE3 check.
- **Cautious by design**: nothing is pre-selected, one copy of every group always stays, and files are re-checked right before each move.
- **Evidence-based protection**: it traces what uses a file (open programs, symlinks, packages, git, mentions in text files) instead of relying on blocklists.
- **Beyond byte-for-byte**: finds retagged or re-encoded music, resized pictures, re-encoded videos and re-exported 3D models, and tells mirror images (left/right parts) apart from copies.
- **Preview, play and compare**: a built-in preview panel and audio/video player, and a side-by-side compare view that highlights what differs between copies, so you judge by eye and ear. Nothing is chosen for you.
- **Needs only `pip`**: no `sudo`, no system packages, no separate FFmpeg.

## Screenshots
![Duplicate pictures with thumbnails](Screenshots/Duplicate%20picture%20finder.png)
![Duplicate music review](Screenshots/Duplicate%20music.jpg)
![Preview panel with the built-in video player](Screenshots/Preview%20panel%20and%20player.png)

## Install

### Portable app (easiest)
Download `Super_Duper-<version>-x86_64.AppImage` from the [latest release](https://github.com/Mart7Mcfl7/Super-Duper/releases/latest), then make it executable and run it:

    chmod +x Super_Duper-*-x86_64.AppImage
    ./Super_Duper-*-x86_64.AppImage

(or in your file manager: Properties, Permissions, "Allow executing file as program", then double-click). It is one file with everything inside: Python, Qt with the audio/video player, and all the optional extras (music, pictures, videos, 3D models), so there is nothing to install. It keeps its settings, Undo log and caches in the same places as the source version, so you can switch between them.

**To add it to your app menu:** move the file to `~/Applications/`, then use a tool such as [Gear Lever](https://github.com/mijorus/gearlever) or your desktop's menu editor. **To update:** download the new version and replace the old file; your settings and Undo history are kept.

The AppImage is built on Ubuntu 24.04 and needs a Linux system with glibc 2.39 or newer: Ubuntu 24.04, Linux Mint 22, Debian 13, or a current Fedora or Arch. On an older system, run from source instead. If it does not start, your system may be missing FUSE (`libfuse2` / `fuse3`); `./Super_Duper-*-x86_64.AppImage --appimage-extract-and-run` works without it.

### From source
Requires Python 3 and a desktop session (the GUI uses PySide6).

    git clone https://github.com/Mart7Mcfl7/Super-Duper.git
    cd Super-Duper
    ./run.sh

On the first run `run.sh` offers to create its own `.venv` and install the required packages (`PySide6-Essentials`, `PySide6-Addons` for the player, and `blake3`; pip only, no `sudo`), then starts the app. Answer `n` and it prints the manual commands instead:

    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt

In scripts or CI, `SUPERDUPER_YES=1 ./run.sh` answers yes to both questions without a terminal.

On Debian/Ubuntu the venv module can be a separate package (`sudo apt install python3-venv`).

Optional extras, installed the same way (the app tells you if a button needs one):

    .venv/bin/pip install -r requirements-audio.txt     # music duplicates (av, numpy, mutagen)
    .venv/bin/pip install -r requirements-images.txt    # similar pictures (numpy)
    .venv/bin/pip install -r requirements-video.txt     # similar videos (av + numpy)
    .venv/bin/pip install -r requirements-3d.txt        # turn 3D models with the mouse (f3d, ~80 MB)

### Upgrading from "Duplicate File Finder"
Early builds were called Duplicate File Finder and kept their data in `~/.local/share/gui.py/` and `~/.config/DupeFinder/`. On first start Super Duper **copies** your Undo history, music cache and settings to `~/.local/share/super-duper/` and `~/.config/SuperDuper/` (never overwriting anything already there). The old files are left in place as a backup and can be deleted once you are happy.

## Quick start
1. **Add Folder...** (try a small one first), then **Scan**. For a folder on a NAS or other network share, mount it in your file manager first, then use the shortcuts in the folder picker's sidebar, or **Add network folder...** and paste its address (for example `smb://nas.local/share/Folder`).
2. **Verify by content**. Trash is unavailable until this finishes.
3. Mark the copies to remove with **Select...** (nothing is pre-selected; **Add Keep Folder...** protects the copies you want to keep). Double-click a file to open it in your default app, or select it to see it — a picture, a playable file or a rendered 3D model — in the preview panel on the right.
4. **Move selected to Trash...**, read the confirmation, and use **Undo last Trash** if you change your mind.

**Export CSV...** saves the results; **Import CSV...** opens such a list again later without a new scan. Every listed file is looked up on disk again (missing or changed files are left out and listed), and the groups come back **not verified**: run **Verify by content** before anything can be trashed.

For music, pictures, videos and 3D models, use **Find music duplicates...**, **Find similar pictures...**, **Find similar videos...** or **Find similar 3D models...** and start with one folder rather than your whole library. Right-click a group and choose **Compare this group side by side...** to look at up to four copies together; facts that differ between them (size, resolution, bitrate, ...) are highlighted.

## What it finds

| Feature | What it matches |
|---|---|
| **Duplicate files** | byte-for-byte identical files (verified with a full-file BLAKE3 hash) |
| **Damaged copies** | images that will not open but have a readable twin of the same name and a similar size (default within 5%, adjustable); unreadable images also show a `?` marker in the main tree |
| **Music duplicates** | identical audio with different tags or names, and the same tune in a different encoding (a 128 kbps MP3 and a FLAC of one track) |
| **Similar pictures** | resized, re-saved or recompressed copies of the same picture |
| **Similar videos** | re-encoded, resized, recompressed or watermarked copies of the same video (whole-file copies, not clips cut from a longer video) |
| **Similar 3D models** | the same STL saved more than once — re-exported, repaired, moved, rotated or lightly edited — with mirror images (left/right parts) listed apart |
| **Inside archives** | `.zip`, `.rar` and `.7z` files that are already unpacked somewhere, that hold the same files as another archive, or whose files are all inside a bigger archive (every match checked byte for byte) |
| **Duplicate folders** | whole folders whose every file also exists somewhere else (the same pack downloaded twice, a pack inside a bigger one), moved to the Trash in one go |

Each review window suggests a copy to keep and marks it, but selects nothing for you: one copy of every group always stays, and everything removed goes to the Trash with Undo available. Details for each feature are in the sections below.

## Safety rules
- Trash is only available after **Verify by content** (BLAKE3 full-file hash).
- Nothing is pre-selected; at least one copy per group always stays.
- Files are re-checked (size, mtime, not a symlink) right before each move.
- **Keep folders**: files there are never trashed, and "Select..." keeps them.
- **Folder rules**: type a folder name (e.g. `_to sort`) to cover every folder of that name in the scan. **Keep** protects them like keep folders; **Prefer to remove** makes "Select..." keep a copy from outside such folders (it never trashes anything itself, and does nothing when every copy is inside). Case, spaces, `_` and `-` are ignored, the whole folder name must match, and `*` means "anything".
- **Project folders and unpacked apps** (containing `.git`, `.hg`, `.svn`, `package.json`, `pyproject.toml`, `Cargo.toml`, `CMakeLists.txt`, or a Firefox profile's `prefs.js`/`compatibility.ini`) are skipped and protected.
- **Database files** (`.sqlite`, `.db`, `-wal`, `-shm`, `-journal`) are always protected.
- Groups whose files have **different names** are labelled, and the Trash confirmation warns about them (programs often load identical files by name).
- System folders (`/usr`, `/etc`, `/opt`, `/var`, ...) are always protected. Network shares and removable drives (mounted under `/run`) are your files, not system files. Moving a file to the Trash on a share that has no Trash fails safely: the file stays where it is.
- Empty files are never auto-selected, "Include empty files" always starts unticked, and the confirmation warns if any are included.
- **Undo last Trash** restores the most recent run. It never overwrites, and it can't restore files you already emptied from the Trash. Each move is logged with its Trash location (`trash-log.txt` in the app data folder, `~/.local/share/super-duper/` on Linux).
- **Thumbnails** (checkbox, on by default) load in the background for the visible rows only; **playback stops when the selection moves and before any Trash**, so a playing file is never held open.
- **Trace usage** looks for evidence that something depends on a file: open in a running program, symlinks, system packages, git, and text files that mention its name. **Safe delete** traces the selection, adds everything with evidence to the **Safe list** (kept, never trashable), then offers to trash only the rest. The Safe list is editable, and **Add to safe list** (button or right-click) protects any highlighted files or groups directly, with no ticking or tracing needed — in the trace results you can also highlight rows (even ones with no evidence) and add just those. No evidence does not prove a file is unused.
- Scanning your whole home folder or `/` asks for confirmation first.
- When a background job fails, the full traceback is written to `errors.log` in the same folder — please include it in bug reports.

## Tests
Every module has a self-test, and the GUI has two integration tests:

    export QT_QPA_PLATFORM=offscreen     # headless-safe for the Qt modules
    for m in util grouping matching scanner folder_rules cleanup hashing archives tracing damaged \
             timing export netfolders migrate make_test_data audio audiocache cache \
             poolrun fingerprint images videos models meshpreview renderer \
             previewcache music worker thumbs compare_dialog review_base preview_panel archives_dialog; do
        .venv/bin/python "$m.py" || exit 1
    done
    .venv/bin/python selftest_workers.py   # worker-process model (needs the extras)
    .venv/bin/python gui.py --selftest
    .venv/bin/python gui.py --selftest-workers

The review dialogs (music, pictures, videos, 3D models) are covered by the GUI
self-test plus the `review_base` and `compare_dialog` self-tests. Both GUI
checks also work on the AppImage, which makes its test files in a temporary
folder.

## Building the AppImage
    packaging/build-appimage.sh

Builds `dist/Super_Duper-<version>-x86_64.AppImage` in its own environment (`packaging/build/`, your `.venv` is not touched) with PyInstaller and a checksum-verified `appimagetool`, then runs both GUI checks on the result. The AppImage runs on systems with the same or a newer glibc than the build machine.

Releases are built with `packaging/build-release.sh <version>` (needs Docker): it builds the last commit in an Ubuntu 24.04 container, with the exact library versions in `packaging/constraints.txt`.

## Speed on big models and network shares
Model previews are drawn in a separate process, so drawing never holds up the window, and every finished picture is cached on disk next to the Undo log (`previews-cache.sqlite`, at most 300 MB, redrawn if the file changes), so clicking a file you have seen before, or restarting the app, shows it at once. Thumbnails of 3D models on a network share are drawn in the background, one at a time and only while the app is idle (they pause for two seconds after each click, and during scans and other work), so browsing a NAS is never held up by them; until a big model's thumbnail is ready its row shows a "3D" tile, and selecting the file draws it at once (the preview caches its thumbnail too). Thumbnails for rows you have scrolled past are skipped.

**Verify** reads every candidate file in full to prove it is an exact copy (a quick check of the head, middle and tail rules out most non-copies first), so on a network share its speed is the speed of the link: a router's USB disk over SMB manages about 35 MB/s, which makes multi-GB archives slow. Scan a local copy, or narrow the folders, when that matters.

If something feels slow, run `SUPERDUPER_TIMING=1 ./run.sh`: the app then writes `timing.log` (in the same folder as the Undo log) with the time each preview and thumbnail took to read, draw and appear, whether the cache answered, and every moment the window froze for more than 120 ms. It records file names only, never contents.

## 3D model previews
`meshpreview.py` draws STL models itself (numpy to read the triangles, Qt to draw them), so it works wherever the app does with no extra install beyond `numpy`. Very large meshes are thinned first, so a model of a million triangles still draws in well under a second. The picture is for recognising a model, not measuring it.

**Turning a model with the mouse (optional).** With the f3d library installed (`.venv/bin/pip install -r requirements-3d.txt`; the portable app includes it), the preview panel shows the selected model in a live 3D view: hold the left mouse button and drag to turn it, use the wheel to zoom, drag with the middle button (or Shift + left) to move it, and double-click to go back to the first view. It also shows OBJ, PLY, 3MF, AMF, OFF, glTF/GLB, FBX, COLLADA, 3DS, VRML, VTK, Alembic and Draco files, and STEP, IGES, BREP, FreeCAD and IFC files up to 30 MB (these are turned into triangles while loading, which takes a while for big ones). Finding similar models and the list thumbnails still use the built-in renderer (STL only). Without f3d, or on a display without OpenGL 3.2 (some remote desktops and virtual machines), the still picture is shown as before; `SUPER_DUPER_NO_F3D=1` turns the live view off.

The still-picture renderer is built so another renderer can be added later without touching the rest of the app: write one small function `backend(path, size, budget) -> (QImage, info) | None` and call `meshpreview.register_backend(backend, first=True)`. Backends are tried in order and the built-in renderer is always the fallback. New file formats are one entry in `meshpreview.LOADERS`.

## Music duplicates (optional)
The base app needs only `requirements.txt`. Music matching needs three more packages, all plain `pip` wheels (no system packages, no `sudo`, no separate FFmpeg install - PyAV bundles it):

    .venv/bin/pip install -r requirements-audio.txt     # av, numpy, mutagen

Without them the app runs normally and the music button explains what to install.

How it works: first it compares the audio data of files with the tags stripped (MP3, FLAC, M4A, WAV), which catches retagged or renamed copies exactly. Then it fingerprints the *sound*: the first 60 seconds of each track are decoded and the energy in each of the 12 musical notes is measured about four times a second. Two tracks are the same tune when those note sequences line up (small time shifts are tolerated) and their lengths agree. That survives re-encoding, bitrate, volume changes and a different codec. Tested on re-encodes of real tracks (128/64 kbps MP3, FLAC, AAC, trimmed start): they score 0.93+, while unrelated tracks stayed below 0.25. The Strict / Normal / Loose menu sets how alike tracks must sound. Tracks under 20 seconds are matched by audio data only — fingerprints need a minimum length.

Matches are shown as groups with format, bitrate, length, tags and album, with a suggested copy to keep (lossless first, then higher bitrate, then tagged).

Limits to know about:
- It identifies the same *recording*. Covers, live versions and different mixes sound different and are not matched (Loose may show close edits).
- A long DJ mix will not match its first track: lengths must agree.
- Sound matches are by ear, not by bytes: listen (double-click plays a file) before removing.
- The first search fingerprints every track: about 50-100 ms per track per core, spread over several processes (roughly 10 minutes for 19,000 tracks on a typical desktop, longer on a slow disk). Results are cached in an SQLite file next to the undo log, keyed by path, size and modified time, so later searches only process new or changed files. The cache can be deleted at any time.

## Similar pictures (optional)
Needs only `numpy` (`.venv/bin/pip install -r requirements-images.txt`); decoding and thumbnails use Qt, so there is no Pillow or system package. Without numpy the app runs normally and the button explains what to install.

How it works: each picture is reduced to a 128-bit "look" hash (brightness changes across a tiny 9x8 greyscale copy, horizontally and vertically) plus its average colour. Two pictures match when few hash bits differ, their shape and average colour agree, and *every* picture in a group is close to every other (no chains of look-alikes). Strict / Normal / Loose allow up to 6 / 12 / 20 differing bits of 128. Hashes are cached next to the Undo log (`images-cache.sqlite`), so repeat searches only hash new or changed files. On a real library of 8,281 photos on a spinning disk the first search took about 2.5 minutes and later ones seconds.

Groups show thumbnails with the suggested copy to keep marked (most pixels, then lossless, then the bigger file).

Limits to know about:
- It matches the same *picture*, not similar subjects. Burst shots and exposure brackets of one scene can match, so look before removing.
- Rotated or heavily cropped copies are not matched, and near-blank pictures are skipped (their hash carries no information).
- Matches are by look, not by bytes: compare them first (double-click opens a picture).

## Similar videos (optional)
Needs `av` (PyAV, which bundles FFmpeg) and `numpy`: `.venv/bin/pip install -r requirements-video.txt`. Without them the app runs normally and the button explains what to install.

How it works: 8 frames are sampled at fixed fractions of each video's length (only those frames are decoded, never the whole file), turned upright, and each reduced to a 64-bit "look" hash. Two videos match when their lengths and shapes agree, enough sampled frames have detail, and the frames differ by few bits on average. Strict / Normal / Loose allow a mean of 6 / 10 / 14 differing bits of 64; in tests resized, recompressed and watermarked copies score about 3-8 and unrelated videos 28 or more. Every video in a group is close to every other. Groups show length, resolution and size with the suggested copy to keep (most pixels, then the bigger file). Fingerprints are cached next to the Undo log (`videos-cache.sqlite`), so repeat searches only look at new or changed files.

Limits, on purpose:
- Whole-file copies only. Copies are compared position by position, so a copy with a different start (trimmed, extra intro) or a very different length is not matched, and neither is a mirrored or heavily cropped one.
- Near-black or featureless videos are skipped (their frames carry no information).
- Matches are by look, not by bytes: compare them first (select a group and press "Compare side by side...", or double-click).

## Similar 3D models (optional)
Needs only `numpy` (`requirements-images.txt`). STL files only (binary and ASCII); 3MF and other formats are not compared yet.

How it works: each model is turned to a standard orientation along its principal axes, so moving or rotating it changes nothing, and drawn as a 96 x 96 x 96 "shell" of occupied cells (cells are about 1 % of the model's longest side). Two models are *alike* when almost all of one's shell lies within a cell of the other's, tried in every way the standard orientation can be turned. The best *mirrored* fit is tracked separately, so a left part and its right-hand twin are recognised as mirror images instead of copies. Surface area and volume are kept as evidence. The search stores every pair that is at least 70 % alike; the review window groups them for any setting instantly:
- **Alike at least** (slider; Strict 99 %, Normal 97 %, Loose 92 %): lower finds looser matches.
- **Identical geometry**: the same triangles in the same place (a re-save). **Same shape and size**: moved, rotated, re-exported, repaired or lightly edited copies. **Allow different sizes** adds the same shape at another scale (50 % and 100 % copies, mm vs inches).
- **Show mirror images** lists left/right pairs for information; they cannot be ticked.

Tested on a real folder of 165 STLs (2.2 GB, 43 million triangles): the known repaired and edited copies ("Fixed", "Magnet", re-oriented, re-saved) scored 99 to 100 %, different parts scored well below 90 %, and left/right pairs were found as mirrors. Limits, on purpose:
- A small edit (a hole, a magnet pocket) still scores very high: check the triangle count, size and volume columns and use **Compare side by side...**. Parts that differ only in small details look alike by shape.
- Very symmetric parts are their own mirror image, so they are treated as the same shape.
- The first scan reads every file in full, so a big library on a network share is slow (the cache makes repeat scans fast); copying the folder locally first helps.
- Files over 200 MB are skipped.

## Inside archives
**Look inside archives...** compares what is inside `.zip`, `.rar` and `.7z` files with your loose files and with each other:
- **Already unpacked**: every file in the archive is also on disk (names may differ).
- **Same files**: archives holding exactly the same files, even when the archive files differ (another compression level, file order or names inside). The suggested keeper is starred; a **Prefer to remove** folder rule decides it too.
- **Inside a bigger archive**: all of its files are also in one bigger archive.
- **Partly the same**: pairs sharing many files. For information only, nothing can be ticked.

How it works: the table of contents of each archive (names, sizes and the CRC32 checksum stored for every file) picks the candidates without unpacking anything, so it is quick even on a network share. Every candidate is then checked **byte for byte**: each file inside is unpacked in memory (never to disk) and compared by BLAKE3 hash with its copy. Only whole archives can be moved to the Trash, and just before that the app checks that every file proving their contents exist elsewhere is still there, unchanged. Password-protected archives and archives split into parts are listed under **Could not check**.

`.zip` needs nothing extra. `.rar` and `.7z` need the [7-Zip](https://www.7-zip.org/) program: the portable app includes the official build; from source, install 7-Zip (`7zz`, `7z` or `7za` on your PATH). Some Linux distributions remove RAR support from their 7-Zip package; the window then says so and skips `.rar` files. Results are cached, so a second search only reads what changed.

## Duplicate folders
After **Verify**, **Find duplicate folders...** looks for whole folders whose every file has a byte-for-byte copy outside them: the same pack downloaded twice, a small pack that is wholly inside a bigger one, or a folder of merged files next to the per-model folders. It uses the verified results and lists those folders again on disk, so a file that is in no duplicate group (a file of its own, an empty file, a link) counts too:
- **Complete copies**: every file in the folder, subfolders included, is also somewhere else. The rows under each folder say where the copies are. These can be ticked.
- **Partly shared - keep both**: the folder shares files with another folder but also holds files of its own, listed under it. For information only, nothing can be ticked.

Two folders holding the same files can never both be ticked: the window refuses any selection that would take the last copy of a file with it. **Select suggested** ticks the biggest folders first; of two folders with the same files, the one in a **Prefer to remove** folder rule goes, else the one with the longer path. The files go to the Trash (the usual checks run: nothing changed since Verify, one copy of every group stays), the folders left empty are then removed, and **Undo** brings the files back with their folders. A file added to a folder after the search is never moved, so that folder simply stays.

## Feedback
This is a beta. Bug reports and ideas are welcome as GitHub issues. If you report a wrong match, say which Strict / Normal / Loose setting you used and what the two files are. If something failed unexpectedly, attach `errors.log` from the app data folder.

## License
Copyright (C) 2026 Mart7Mcfl7

Super Duper is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. It is distributed WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See [LICENSE](LICENSE) for the full text.

Versions up to and including v0.1.9-beta were released under the MIT License.

The AppImage also contains third-party software under its own licenses (GPL, LGPL and others). Each release with an AppImage includes a `-sources.tar` file with the matching source code.

The AppImage includes parts of the 7-Zip program (the `7zz` command-line tool, run as a separate program), Copyright (C) Igor Pavlov. 7-Zip is licensed under the GNU LGPL, with some parts under the BSD 3-clause and 2-clause licenses and the RAR decompression code under the GNU LGPL with the unRAR license restriction: the unRAR code may not be used to develop a RAR (WinRAR) compatible archiver. The full 7-Zip license is included in the AppImage (`usr/share/doc/7-Zip/License.txt`), and the 7-Zip source code is available at [www.7-zip.org](https://www.7-zip.org/) and in the release's `-sources.tar`.

The AppImage includes the f3d library (the live 3D view), Copyright 2019-2021 Kitware SAS, 2021-2025 Michael Migliore and Mathieu Westphal, 2025 F3D-APP Foundation, under the BSD 3-Clause License. f3d's license texts are included in the AppImage (`usr/share/doc/f3d/`). The f3d library contains third-party libraries under their own licenses, among them VTK (BSD), Open CASCADE Technology (GNU LGPL 2.1 with the OCCT exception), FFmpeg (GNU LGPL 2.1 or later), web-ifc (MPL 2.0), Assimp, Draco, OpenEXR, PDAL, GDAL, PROJ, HDF5, NetCDF, OpenSSL and libcurl. Their license and copyright notices are included in the AppImage (`usr/share/doc/f3d/LICENSES/`, listed in `usr/share/doc/f3d/README.txt`), and the notices and the source code are in the `f3d/` folder of the release's `-sources.tar`. Super Duper is not affiliated with or endorsed by the f3d project.