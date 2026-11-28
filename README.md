# Duplicate File Finder

Finds duplicate files and moves the extra copies to the system Trash. Nothing is ever permanently deleted.

    python -m venv .venv && .venv/bin/pip install -r requirements.txt
    ./run.sh

## Safety rules
- Trash is only available after **Verify by content** (BLAKE3 full-file hash).
- Nothing is pre-selected; at least one copy per group always stays.
- Files are re-checked (size, mtime, not a symlink) right before each move.
- **Keep folders**: files there are never trashed, and "Select..." keeps them.
- **Project folders and unpacked apps** (containing `.git`, `.hg`, `.svn`, `package.json`, `pyproject.toml`, `Cargo.toml`, `CMakeLists.txt`, or a Firefox profile's `prefs.js`/`compatibility.ini`) are skipped and protected.
- **Database files** (`.sqlite`, `.db`, `-wal`, `-shm`, `-journal`) are always protected.
- Groups whose files have **different names** are labelled, and the Trash confirmation warns about them (programs often load identical files by name).
- System folders (`/usr`, `/etc`, `/opt`, `/var`, ...) are always protected.
- Empty files are never auto-selected, "Include empty files" always starts unticked, and the confirmation warns if any are included.
- **Undo last Trash** restores the most recent run. It never overwrites, and it can't restore files you already emptied from the Trash. Each move is logged with its Trash location (`trash-log.txt` in the app data folder).
- **Trace usage** looks for evidence that something depends on a file: open in a running program, symlinks, system packages, git, and text files that mention its name. **Safe delete** traces the selection, adds everything with evidence to the **Safe list** (kept, never trashable), then offers to trash only the rest. The Safe list is editable. No evidence does not prove a file is unused.
- **Thumbnails** (checkbox, on by default) show a small preview next to image files, loaded in the background for the visible rows only. Double-click (or right-click, Open file) opens the file in your default app to compare copies.
- **Find damaged copies** lists images that cannot be opened but have a readable file of the same name and a similar size (default within 5%, adjustable), with the twin's thumbnail. Nothing is pre-selected; chosen files go to the Trash (Undo works). Unreadable images also show a `?` marker in the main tree. A same-named twin is a strong hint, not proof that it is the same picture.
- **Find music duplicates** (optional, see below) finds the same music in different files: identical audio with different tags or names, and the same tune in a different encoding (a 128 kbps MP3 and a FLAC of one track). Matches are shown as groups with format, bitrate, length, tags and album, with a suggested copy to keep (lossless first, then higher bitrate, then tagged). Nothing is pre-selected, at least one copy of every track always stays, and removed files go to the Trash (Undo works).
- Scanning your whole home folder or `/` asks for confirmation first.

## Tests
Each module has a self-test: `python cleanup.py`, `export.py`, `hashing.py`,
`worker.py`, `tracing.py`, `damaged.py`, `audio.py`, `music.py` (the last two need the audio packages), `matching.py <folder>`, and `QT_QPA_PLATFORM=offscreen python gui.py --selftest`.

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
