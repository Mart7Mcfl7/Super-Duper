# Super Duper - a safety-first duplicate file finder

> **Beta (v0.1.0-beta).** It is built to be cautious, but it moves files. **Back up anything you care about first.** Files only ever go to your system Trash (never permanently deleted), and **Undo last Trash** restores the most recent run, but Undo cannot restore files you have already emptied from the Trash. Developed and tested on Linux with Python 3.14; other platforms are untested.

Finds duplicate files and moves the extra copies to the system Trash. It also finds the *same music*, the *same picture* and the *same video* saved more than once, even when the tags, size, encoding or quality differ, and lets you preview, play and compare the copies side by side before you decide. It also shows thumbnails and previews of 3D print models (STL) and finds the same model saved more than once.

## Highlights
- **Verified by content**: Trash is only offered after a full-file BLAKE3 check.
- **Cautious by design**: nothing is pre-selected, one copy of every group always stays, and files are re-checked right before each move.
- **Evidence-based protection**: it traces what uses a file (open programs, symlinks, packages, git, mentions in text files) instead of relying on blocklists.
- **Music duplicates**: finds retagged copies exactly, and the same tune in another format or bitrate by its sound.
- **Similar pictures**: finds resized, re-saved or recompressed copies of the same picture.
- **Similar videos**: finds re-encoded, resized, recompressed or watermarked copies of the same video by comparing a few sampled frames (whole-file copies, not clips cut from a longer video).
- **Similar 3D models**: finds the same STL saved more than once - re-exported, repaired, moved, rotated or lightly edited - and tells mirror images (left/right parts) apart from copies. The review window re-groups live as you move its "alike" slider.
- **3D print model previews**: thumbnails in the list and a large render in the preview panel for `.stl` files (binary and ASCII), with triangle count and size, drawn by the app itself, so there is no 3D viewer to install.
- **Preview, play and compare**: a built-in preview panel and audio/video player, and a side-by-side compare view that highlights what differs between copies, so you judge by eye and ear. Nothing is chosen for you.
- **Damaged-copy review**: finds images that will not open but have a readable twin.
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

The AppImage is built on Ubuntu 26.04 and needs a Linux system at least that new (glibc 2.43). On an older system, run from source instead. If it does not start, your system may be missing FUSE (`libfuse2` / `fuse3`); `./Super_Duper-*-x86_64.AppImage --appimage-extract-and-run` works without it.

### From source
Requires Python 3 and a desktop session (the GUI uses PySide6).

    git clone https://github.com/Mart7Mcfl7/Super-Duper.git
    cd Super-Duper
    ./run.sh

On the first run `run.sh` offers to create its own `.venv` and install the required packages (`PySide6-Essentials`, `PySide6-Addons` for the player, and `blake3`; pip only, no `sudo`), then starts the app. Answer `n` and it prints the manual commands instead:

    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt

Optional extras, installed the same way (the app tells you if a button needs one):

    .venv/bin/pip install -r requirements-audio.txt     # music duplicates (av, numpy, mutagen)
    .venv/bin/pip install -r requirements-images.txt    # similar pictures (numpy)
    .venv/bin/pip install -r requirements-video.txt     # similar videos (av + numpy)

On Debian/Ubuntu the venv module can be a separate package (`sudo apt install python3-venv`).

## Quick start
1. **Add Folder...** (try a small one first), then **Scan**. For a folder on a NAS or other network share, mount it in your file manager first, then use the shortcuts in the folder picker's sidebar, or **Add network folder...** and paste its address (for example `smb://nas.local/share/Folder`).
2. **Verify by content**. Trash is unavailable until this finishes.
3. Mark the copies to remove with **Select...** (nothing is pre-selected; **Add Keep Folder...** protects the copies you want to keep). Double-click a file to open it and compare.
4. **Move selected to Trash...**, read the confirmation, and use **Undo last Trash** if you change your mind.

For music, pictures and videos, use **Find music duplicates...**, **Find similar pictures...** or **Find similar videos...** and start with one folder rather than your whole library. Select a file to see it (play it, or view a 3D model) in the preview panel on the right; right-click a group and choose **Compare this group side by side...** to look at the copies together.

## Safety rules
- Trash is only available after **Verify by content** (BLAKE3 full-file hash).
- Nothing is pre-selected; at least one copy per group always stays.
- Files are re-checked (size, mtime, not a symlink) right before each move.
- **Keep folders**: files there are never trashed, and "Select..." keeps them.
- **Project folders and unpacked apps** (containing `.git`, `.hg`, `.svn`, `package.json`, `pyproject.toml`, `Cargo.toml`, `CMakeLists.txt`, or a Firefox profile's `prefs.js`/`compatibility.ini`) are skipped and protected.
- **Database files** (`.sqlite`, `.db`, `-wal`, `-shm`, `-journal`) are always protected.
- Groups whose files have **different names** are labelled, and the Trash confirmation warns about them (programs often load identical files by name).
- System folders (`/usr`, `/etc`, `/opt`, `/var`, ...) are always protected. Network shares and removable drives (mounted under `/run`) are your files, not system files, so they are not treated as system folders. Moving a file to the Trash on a share that has no Trash fails safely: the file stays where it is.
- Empty files are never auto-selected, "Include empty files" always starts unticked, and the confirmation warns if any are included.
- **Undo last Trash** restores the most recent run. It never overwrites, and it can't restore files you already emptied from the Trash. Each move is logged with its Trash location (`trash-log.txt` in the app data folder, `~/.local/share/super-duper/` on Linux).
- **Trace usage** looks for evidence that something depends on a file: open in a running program, symlinks, system packages, git, and text files that mention its name. **Safe delete** traces the selection, adds everything with evidence to the **Safe list** (kept, never trashable), then offers to trash only the rest. The Safe list is editable, and **Add to safe list** (button or right-click) protects any highlighted files or groups directly, with no ticking or tracing needed. In the trace results you can also highlight rows (even ones with no evidence) and add just those. No evidence does not prove a file is unused.
- **Thumbnails** (checkbox, on by default) show a small preview next to image files and **3D print models (`.stl`, binary or ASCII)**, loaded in the background for the visible rows only. Models are drawn by the app itself (needs `numpy`, see `requirements-images.txt`; no 3D viewer to install) and the preview panel also shows the triangle count and size of the model. Double-click (or right-click, Open file) opens the file in your default app to compare copies.
- **Find damaged copies** lists images that cannot be opened but have a readable file of the same name and a similar size (default within 5%, adjustable), with the twin's thumbnail. Nothing is pre-selected; chosen files go to the Trash (Undo works). Unreadable images also show a `?` marker in the main tree. A same-named twin is a strong hint, not proof that it is the same picture.
- **Find music duplicates** (optional, see below) finds the same music in different files: identical audio with different tags or names, and the same tune in a different encoding (a 128 kbps MP3 and a FLAC of one track). Matches are shown as groups with format, bitrate, length, tags and album, with a suggested copy to keep (lossless first, then higher bitrate, then tagged). Nothing is pre-selected, at least one copy of every track always stays, and removed files go to the Trash (Undo works).
- **Find similar pictures** (optional, see below) finds the same picture saved more than once: resized, re-saved or recompressed copies that a byte-for-byte check cannot see. Shown with thumbnails, the suggested copy to keep marked (most pixels, then lossless, then the bigger file). Nothing is pre-selected, at least one copy of every picture stays, and removed files go to the Trash (Undo works).
- **Find similar videos** (optional, see below) finds the same video saved more than once: re-encoded, resized, recompressed or watermarked copies. Groups show length, resolution and size with the suggested copy to keep (most pixels, then the bigger file); nothing is pre-selected and removed files go to the Trash (Undo works). Whole-file copies only: a clip cut out of a longer video is not found.
- **Find similar 3D models** (optional, needs `numpy`) compares STL files by shape: it groups identical geometry, the same shape and size (moved, rotated, re-exported or lightly edited), optionally the same shape at a different size, and lists mirror images (left/right pairs) separately without tick boxes, since they are different parts. The review window has an "alike" slider and checkboxes that re-group instantly (no rescan), shows triangle count, size and volume for each copy, and never selects anything for you.
- **Preview panel** (checkbox, on by default) on the right of the list: a large picture or type icon plus type, extension, exact size, dimensions, dates and folder of the selected file, and a built-in **audio/video player** (Qt Multimedia, nothing extra to install) with play/pause, seek and volume. **Autoplay** (checkbox, on by default) starts music and video as soon as you select the file. Playback stops when the selection moves and before any Trash, so a playing file is never held open.
- **Compare side by side** (right-click rows or a group in the list, or the button in the music, picture and video review windows): up to four copies next to each other, each with its own preview/player; facts that differ between the copies (size, resolution, bitrate, ...) are highlighted in orange. By default starting one copy pauses the others; "Play all" starts them together. Read-only: it never changes a file.
- Scanning your whole home folder or `/` asks for confirmation first.

## Tests
Each module has a self-test: `python cleanup.py`, `export.py`, `hashing.py`,
`worker.py`, `tracing.py`, `damaged.py`, `audio.py`, `images.py`, `meshpreview.py`, `models.py`, `netfolders.py`, `renderer.py`, `previewcache.py`, `timing.py`, `migrate.py`, `music.py` and `videos.py` (these last need the optional packages), `matching.py <folder>`, and `QT_QPA_PLATFORM=offscreen python gui.py --selftest`.
`python gui.py --selftest-workers` checks that the music, picture, video and 3D jobs run in separate worker processes (needs the optional packages). Both GUI checks also work on the AppImage, which makes its test files in a temporary folder.

## Building the AppImage
    packaging/build-appimage.sh

Builds `dist/Super_Duper-<version>-x86_64.AppImage` in its own environment (`packaging/build/`, your `.venv` is not touched) with PyInstaller and a checksum-verified `appimagetool`, then runs both GUI checks on the result. The AppImage runs on systems with the same or a newer glibc than the build machine.

## Speed on big models and network shares
Model previews are drawn in a separate process, so drawing never holds up the window, and every finished picture is cached on disk next to the Undo log (`previews-cache.sqlite`, at most 300 MB, redrawn if the file changes), so clicking a file you have seen before, or restarting the app, shows it at once. Thumbnails of 3D models on a network share are drawn in the background, one at a time and only while the app is idle (they pause for two seconds after each click, and during scans and other work), so browsing a NAS is never held up by them; until a big model's thumbnail is ready its row shows a "3D" tile, and selecting the file draws it at once (the preview caches its thumbnail too). Thumbnails for rows you have scrolled past are skipped.

If something feels slow, run `SUPERDUPER_TIMING=1 ./run.sh`: the app then writes `timing.log` (in the same folder as the Undo log) with the time each preview and thumbnail took to read, draw and appear, whether the cache answered, and every moment the window froze for more than a tenth of a second. It records file names only, never contents.

## 3D model previews
`meshpreview.py` draws STL models itself (numpy to read the triangles, Qt to draw them), so it works wherever the app does with no extra install beyond `numpy`. Very large meshes are thinned first, so a model of a million triangles still draws in well under a second. The picture is for recognising a model, not measuring it.

It is built so another renderer can be added later without touching the rest of the app, for example the optional [F3D](https://f3d.app/) viewer (BSD licence), which looks nicer and reads more formats: write one small function `backend(path, size, budget) -> (QImage, info) | None` and call `meshpreview.register_backend(backend, first=True)`. Backends are tried in order and the built-in renderer is always the fallback. New file formats are one entry in `meshpreview.LOADERS`.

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

## Similar videos (optional)
Needs `av` (PyAV, which bundles FFmpeg) and `numpy`: `.venv/bin/pip install -r requirements-video.txt`. Without them the app runs normally and the button explains what to install.

How it works: 8 frames are sampled at fixed fractions of each video's length (only those frames are decoded, never the whole file), turned upright, and each reduced to a 64-bit "look" hash. Two videos match when their lengths and shapes agree, enough sampled frames have detail, and the frames differ by few bits on average. Strict / Normal / Loose allow a mean of 6 / 10 / 14 differing bits of 64; in tests resized, recompressed and watermarked copies score about 3-8 and unrelated videos 28 or more. Every video in a group is close to every other. Fingerprints are cached next to the Undo log (`videos-cache.sqlite`), so repeat searches only look at new or changed files.

Limits, on purpose:
- Whole-file copies only. Copies are compared position by position, so a copy with a different start (trimmed, extra intro) or a very different length is not matched, and neither is a mirrored or heavily cropped one.
- Near-black or featureless videos are skipped (their frames carry no information).
- Matches are by look, not by bytes: compare them first (select a group and press "Compare side by side...", or double-click).

## Music duplicates (optional)
The base app needs only `requirements.txt`. Music matching needs three more packages, all plain `pip` wheels (no system packages, no `sudo`, no separate FFmpeg install - PyAV bundles it):

    .venv/bin/pip install -r requirements-audio.txt     # av, numpy, mutagen

Without them the app runs normally and the music button explains what to install.

How it works: first it compares the audio data of files with the tags stripped (MP3, FLAC, M4A, WAV), which catches retagged or renamed copies exactly. Then it fingerprints the *sound*: the first 60 seconds of each track are decoded and the energy in each of the 12 musical notes is measured about four times a second. Two tracks are the same tune when those note sequences line up (small time shifts are tolerated) and their lengths agree. That survives re-encoding, bitrate, volume changes and a different codec. Tested on re-encodes of real tracks (128/64 kbps MP3, FLAC, AAC, trimmed start): they score 0.93+, while unrelated tracks stayed below 0.25. The Strict / Normal / Loose menu sets how alike tracks must sound.

Limits to know about:
- It identifies the same *recording*. Covers, live versions and different mixes sound different and are not matched (Loose may show close edits).
- A long DJ mix will not match its first track: lengths must agree.
- Sound matches are by ear, not by bytes: listen (double-click plays a file) before removing.
- The first search fingerprints every track: about 50-100 ms per track per core, spread over several processes (roughly 10 minutes for 19,000 tracks on a typical desktop, longer on a slow disk). Results are cached in an SQLite file next to the undo log, keyed by path, size and modified time, so later searches only process new or changed files. The cache can be deleted at any time.

## Feedback
This is a beta. Bug reports and ideas are welcome as GitHub issues. If you report a wrong match, say which Strict / Normal / Loose setting you used and what the two files are.

## License
MIT, see [LICENSE](LICENSE).

## Similar pictures (optional)
Needs only `numpy` (`.venv/bin/pip install -r requirements-images.txt`); decoding and thumbnails use Qt, so there is no Pillow or system package. Without numpy the app runs normally and the button explains what to install.

How it works: each picture is reduced to a 128-bit "look" hash (brightness changes across a tiny 9x8 greyscale copy, horizontally and vertically) plus its average colour. Two pictures match when few hash bits differ, their shape and average colour agree, and *every* picture in a group is close to every other (no chains of look-alikes). Strict / Normal / Loose allow up to 6 / 12 / 20 differing bits of 128. Hashes are cached next to the Undo log (`images-cache.sqlite`), so repeat searches only hash new or changed files. On a real library of 8,281 photos on a spinning disk the first search took about 2.5 minutes and later ones seconds.

Limits to know about:
- It matches the same *picture*, not similar subjects. Burst shots and exposure brackets of one scene can match, so look before removing.
- Rotated or heavily cropped copies are not matched, and near-blank pictures are skipped (their hash carries no information).
- Matches are by look, not by bytes: compare them first (double-click opens a picture).

## Upgrading from "Duplicate File Finder"
Early builds were called Duplicate File Finder and kept their data in `~/.local/share/gui.py/` and `~/.config/DupeFinder/`. On first start Super Duper **copies** your Undo history, music cache and settings to `~/.local/share/super-duper/` and `~/.config/SuperDuper/` (never overwriting anything already there). The old files are left in place as a backup and can be deleted once you are happy.
