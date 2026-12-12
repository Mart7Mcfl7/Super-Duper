"""Disk scanning module for the duplicate file finder.

Walks a set of root directories with os.scandir (explicit stack, no
recursion, no os.walk) and collects FileEntry records for regular files.
Symlinks and Windows junctions are never followed.

A root the caller chose on purpose is ALWAYS scanned: skip_hidden,
skip_projects and exclude_dirs only apply to directories found BELOW the
roots, so scan([".../node_modules"], {"node_modules"}) scans the folder.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

# Interval between progress callback invocations (seconds).
PROGRESS_INTERVAL = 0.2

# Directories never descended into on Linux.
LINUX_EXCLUDED_DIRS = {"/proc", "/sys", "/dev", "/run"}

# Folders that hold application / package / system data rather than a user's
# own files. Removing "duplicates" from them can break installed programs, so
# the GUI skips them by default (together with every hidden folder).
APP_DATA_DIRS = {
    "node_modules",
    "__pycache__",
    "site-packages",
    "snap",
    "AppData",
    "$RECYCLE.BIN",
    "System Volume Information",
}

# A folder containing one of these is a project, working copy or unpacked
# application. With skip_projects the scanner does not look inside it (a root
# you chose is still scanned), because identical files inside different
# projects, and inside an app, are usually needed by each of them.
PROJECT_MARKERS = (
    ".git", ".hg", ".svn",
    "package.json", "pyproject.toml", "Cargo.toml", "CMakeLists.txt",
    # Firefox / Gecko browser profile
    "prefs.js", "compatibility.ini",
)

# Windows file attribute bit for hidden files and folders.
_FILE_ATTRIBUTE_HIDDEN = 0x2


def _is_hidden_dir(entry: "os.DirEntry") -> bool:
    """True for a hidden directory: a leading dot, or the Windows hidden flag."""
    if entry.name.startswith("."):
        return True
    if sys.platform == "win32":
        try:
            attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
        except OSError:
            return False
        return bool(attrs & _FILE_ATTRIBUTE_HIDDEN)
    return False


@dataclass(frozen=True, slots=True)
class FileEntry:
    path: str      # absolute path
    name: str      # filename with extension
    size: int      # bytes
    mtime: float   # modified time


def scan(
    roots: list[str],
    exclude_dirs: set[str],
    progress_cb: Optional[Callable[[int, str], None]] = None,
    cancel_flag: Optional[threading.Event] = None,
    skip_hidden: bool = False,
    skip_projects: bool = False,
) -> tuple[list[FileEntry], int]:
    """Scan the given root directories for regular files.

    Args:
        roots: Absolute (or relative) paths to start scanning from. A root
            is ALWAYS scanned, even when its basename is in exclude_dirs
            (the exclusion only applies to directories found below it).
        exclude_dirs: Directory names to skip (matched against the
            directory's basename at any depth).
        progress_cb: Optional callback invoked as
            progress_cb(files_found, current_dir), at most every 0.2 s.
        cancel_flag: Optional threading.Event. If set, scanning stops
            cleanly and partial results are returned.
        skip_hidden: If True, hidden sub-directories (leading "." or the
            Windows hidden attribute) are not entered. The roots themselves
            are always scanned, so a hidden folder can be scanned on purpose.
        skip_projects: If True, sub-directories that contain a PROJECT_MARKERS
            entry (.git, .hg, .svn) are not entered. Roots are always scanned.

    Returns:
        A tuple of (list of FileEntry, skipped_count). Each entry that
        raises OSError is skipped and counted (PermissionError and
        FileNotFoundError are OSErrors).
    """
    entries: list[FileEntry] = []
    skipped = 0
    visited_dirs: set[str] = set()   # overlapping roots must not scan a folder twice
    root_files: set[str] = set()
    last_progress = time.monotonic()

    is_linux = sys.platform.startswith("linux")

    # Normalize roots to absolute paths.
    stack: list[str] = []
    root_set: set[str] = set()
    for root in roots:
        try:
            abs_root = os.path.abspath(root)
        except OSError:
            skipped += 1
            continue
        if is_linux and abs_root in LINUX_EXCLUDED_DIRS:
            skipped += 1
            continue
        try:
            is_link_or_junction = os.path.islink(abs_root)
            is_junction = getattr(os.path, "isjunction", None)
            if is_junction is not None:
                try:
                    is_link_or_junction = is_link_or_junction or is_junction(abs_root)
                except OSError:
                    is_link_or_junction = True
            if os.path.isfile(abs_root) and not is_link_or_junction:
                if abs_root in root_files:
                    continue
                root_files.add(abs_root)
                # A root pointing directly at a file: record it.
                try:
                    st = os.stat(abs_root)
                    entries.append(
                        FileEntry(
                            path=abs_root,
                            name=os.path.basename(abs_root),
                            size=st.st_size,
                            mtime=st.st_mtime,
                        )
                    )
                except OSError:
                    skipped += 1
                continue
            if os.path.isdir(abs_root) and not is_link_or_junction:
                # A root the caller chose on purpose is ALWAYS scanned, even
                # when its basename is in exclude_dirs: scan([".../node_modules"],
                # {"node_modules"}) must not silently return nothing. The
                # exclusion only applies to directories found below the roots.
                stack.append(abs_root)
                root_set.add(abs_root)
                continue
            # Root does not exist or is a symlink/junction -> skip.
            skipped += 1
        except OSError:
            skipped += 1

    while stack:
        if cancel_flag is not None and cancel_flag.is_set():
            break

        current_dir = stack.pop()
        if current_dir in visited_dirs:
            continue  # same folder reached twice (a root listed twice, or a root inside another root)
        visited_dirs.add(current_dir)

        if (
            skip_projects
            and current_dir not in root_set
            and any(
                os.path.lexists(os.path.join(current_dir, m))
                for m in PROJECT_MARKERS
            )
        ):
            continue

        try:
            it = os.scandir(current_dir)
        except OSError:
            skipped += 1
            continue

        try:
            for entry in it:
                # Check cancellation between entries.
                if cancel_flag is not None and cancel_flag.is_set():
                    break

                try:
                    # Never follow symlinks or junctions.
                    if entry.is_symlink():
                        continue
                    is_junction = getattr(entry, "is_junction", None)
                    if is_junction is not None and is_junction():
                        continue

                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        skipped += 1
                        continue

                    if is_dir:
                        # Skip excluded directories by basename.
                        if entry.name in exclude_dirs:
                            continue
                        if skip_hidden and _is_hidden_dir(entry):
                            continue
                        # Linux: skip virtual filesystems.
                        if is_linux and os.path.normpath(entry.path) in LINUX_EXCLUDED_DIRS:
                            continue
                        stack.append(entry.path)
                        continue

                    try:
                        is_file = entry.is_file(follow_symlinks=False)
                    except OSError:
                        skipped += 1
                        continue

                    if not is_file:
                        # Not a directory or regular file (socket, pipe, etc.)
                        continue

                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        skipped += 1
                        continue

                    entries.append(
                        FileEntry(
                            path=entry.path,
                            name=entry.name,
                            size=st.st_size,
                            mtime=st.st_mtime,
                        )
                    )

                    # Throttled progress callback.
                    if progress_cb is not None:
                        now = time.monotonic()
                        if now - last_progress >= PROGRESS_INTERVAL:
                            last_progress = now
                            try:
                                progress_cb(len(entries), current_dir)
                            except Exception:
                                # Progress callbacks must never crash the scan.
                                pass

                except OSError:
                    skipped += 1
                    continue
        finally:
            try:
                it.close()
            except Exception:
                pass

    unique: dict[str, FileEntry] = {}
    for entry in entries:       # last guard: a path is never listed twice
        unique.setdefault(entry.path, entry)
    return list(unique.values()), skipped


def _selftest() -> None:
    """Real asserts on tempfile data; runs with `python scanner.py` and no arguments.

    Covers: plain scanning, hidden / project skipping, the root exemption
    (a hidden, project or exclude-named ROOT is always scanned), overlapping
    roots deduplication, file roots, cancellation, a raising progress
    callback, symlink handling and the skipped counter. Windows junctions
    take the same code path as symlinks (os.path.isjunction is Windows-only,
    so they are exercised "as feasible" by the same asserts).
    """
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        td = os.path.realpath(td)

        def touch(rel: str, data: bytes = b"x") -> str:
            full = os.path.join(td, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(data)
            return full

        vis = touch("vis/b.txt")
        touch("top_level.txt")
        touch(".hidden/secret.txt")
        touch("proj/src/x.txt")
        os.makedirs(os.path.join(td, "proj", ".git"))
        touch("node_modules/lib/y.js")
        touch("excl/z.txt")
        os.symlink(vis, os.path.join(td, "link.txt"))
        os.symlink(os.path.join(td, "vis"), os.path.join(td, "dirlink"))

        expected = {
            vis,
            os.path.join(td, "top_level.txt"),
            os.path.join(td, ".hidden", "secret.txt"),
            os.path.join(td, "proj", "src", "x.txt"),
            os.path.join(td, "node_modules", "lib", "y.js"),
            os.path.join(td, "excl", "z.txt"),
        }

        # --- plain scan: every regular file, nothing skipped ---
        entries, skipped = scan([td], set())
        got = {e.path for e in entries}
        assert got == expected, f"missing {got ^ expected}"
        assert skipped == 0, skipped
        by_path = {e.path: e for e in entries}
        assert by_path[vis].name == "b.txt"
        assert by_path[vis].size == 1
        assert by_path[vis].mtime > 0

        # --- skip_hidden: hidden subfolders skipped; a hidden ROOT is still scanned ---
        entries, _ = scan([td], set(), skip_hidden=True)
        got = {e.path for e in entries}
        assert os.path.join(td, ".hidden", "secret.txt") not in got
        assert vis in got
        entries, _ = scan([os.path.join(td, ".hidden")], set(), skip_hidden=True)
        assert {e.path for e in entries} == {os.path.join(td, ".hidden", "secret.txt")}

        # --- skip_projects: a project subfolder skipped; a project ROOT still scanned ---
        entries, _ = scan([td], set(), skip_projects=True)
        got = {e.path for e in entries}
        assert os.path.join(td, "proj", "src", "x.txt") not in got
        assert vis in got
        entries, _ = scan([os.path.join(td, "proj")], set(), skip_projects=True)
        assert {e.path for e in entries} == {os.path.join(td, "proj", "src", "x.txt")}

        # --- exclude_dirs: subfolders skipped; the root exemption (audit fix) ---
        entries, _ = scan([td], {"excl"})
        got = {e.path for e in entries}
        assert os.path.join(td, "excl", "z.txt") not in got and vis in got
        # A root whose basename is excluded is still scanned (scan([".../node_modules"],
        # {"node_modules"}) used to return 0 files, skipped=1).
        entries, skipped = scan(
            [os.path.join(td, "node_modules")], {"node_modules", "excl", "vis"}
        )
        assert {e.path for e in entries} == {os.path.join(td, "node_modules", "lib", "y.js")}
        assert skipped == 0, skipped

        # --- overlapping roots: every file exactly once ---
        for roots in ([td, td], [td, os.path.join(td, "vis")], [os.path.join(td, "vis"), td]):
            entries, _ = scan(roots, set())
            paths = [e.path for e in entries]
            assert len(paths) == len(set(paths)) == len(expected), paths

        # --- a root that is a file: recorded once, no matter how often listed ---
        entries, _ = scan([vis, vis], set())
        assert {e.path for e in entries} == {vis} and len(entries) == 1

        # --- missing root: counted as skipped ---
        entries, skipped = scan([os.path.join(td, "nope")], set())
        assert entries == [] and skipped == 1

        # --- cancellation: a pre-set flag stops before any directory is scanned ---
        cancel = threading.Event()
        cancel.set()
        entries, _ = scan([td], set(), cancel_flag=cancel)
        assert entries == [], entries

        # --- a raising progress callback must never crash the scan ---
        def bad_cb(files_found: int, current_dir: str) -> None:
            raise RuntimeError("boom")

        entries, _ = scan([td], set(), progress_cb=bad_cb)
        assert {e.path for e in entries} == expected

        # --- symlinks: never followed; a symlink root is skipped ---
        entries, skipped = scan([os.path.join(td, "dirlink")], set())
        assert entries == [] and skipped == 1, (entries, skipped)

        # --- Linux virtual filesystems are never scanned ---
        if sys.platform.startswith("linux"):
            entries, skipped = scan(["/proc"], set())
            assert entries == [] and skipped == 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scan a folder for files.")
    parser.add_argument(
        "folder", nargs="?", help="Folder to scan (omit it to run the self-test)"
    )
    parser.add_argument(
        "--exclude",
        nargs="*",
        default=[],
        help="Directory names to exclude (basename match)",
    )
    args = parser.parse_args()

    if args.folder is None:
        _selftest()
        print("SCANNER SELFTEST OK")
        sys.exit(0)

    start = time.monotonic()

    def on_progress(files_found: int, current_dir: str) -> None:
        print(f"  ... {files_found} files found ({current_dir})", file=sys.stderr)

    results, skipped = scan([args.folder], set(args.exclude), progress_cb=on_progress)
    elapsed = time.monotonic() - start

    total_size = sum(e.size for e in results)
    print(f"Files found: {len(results)}")
    print(f"Total size:  {total_size / (1024 * 1024):.2f} MB")
    print(f"Skipped:     {skipped}")
    print(f"Elapsed:     {elapsed:.2f} s")
