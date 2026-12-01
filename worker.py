"""Background worker for the duplicate file finder.

Pure helpers (build_groups) plus a QObject that lives in a worker thread.
No GUI code beyond the QObject/Signal declarations.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from scanner import APP_DATA_DIRS, FileEntry, scan
from matching import group_by_exact_name, group_by_similar_name, filter_by_size
import hashing
import cleanup
import tracing
import damaged

# Minimum seconds between hash-progress signals sent to the GUI.
PROGRESS_INTERVAL = 0.1


def _file_dict(f) -> dict:
    return {
        "name": f.name,
        "size": f.size,
        "folder": os.path.dirname(f.path),
        "mtime": f.mtime,
    }


def exclude_dirs_for(roots, skip_hidden: bool) -> set:
    """Folder names to skip during a scan.

    With skip_hidden the app-data folder names are excluded, except a name
    that is the basename of a root the user chose on purpose (scanning
    ~/snap directly must not silently scan nothing).
    """
    if not skip_hidden:
        return set()
    chosen = {os.path.basename(os.path.normpath(r)) for r in roots}
    return set(APP_DATA_DIRS) - chosen


def build_groups(entries, mode, case_sensitive, include_empty) -> list[dict]:
    """Build the display-ready group list for the given entries.

    mode is "exact", "similar" or "content". Returns a list of dicts in the
    same shape as make_fake_groups(): {"title": str, "size": int, "files": [...]}.
    Sorted by size descending.
    """
    if mode == "exact":
        grouped = filter_by_size(
            group_by_exact_name(entries, case_sensitive), include_empty
        )
        groups = [
            {"title": key, "size": size, "files": [_file_dict(f) for f in members]}
            for (key, size), members in grouped.items()
        ]
    elif mode == "similar":
        grouped = filter_by_size(
            group_by_similar_name(entries), include_empty
        )
        groups = [
            {"title": key, "size": size, "files": [_file_dict(f) for f in members]}
            for (key, size), members in grouped.items()
        ]
    elif mode == "content":
        grouped = hashing.group_all_by_size(entries, include_empty)
        groups = [
            {"title": members[0].name, "size": size, "files": [_file_dict(f) for f in members]}
            for size, members in grouped.items()
        ]
    else:
        raise ValueError(f"unknown mode: {mode}")

    groups.sort(key=lambda g: g["size"], reverse=True)
    return groups


def verify_groups(groups, workers=4, progress_cb=None, cancel_flag=None):
    """Verify display groups by re-hashing their files.

    Takes display groups ({"title", "size", "files": [{"name", "size", "folder",
    "mtime"}]}), rebuilds each file as a FileEntry and runs hashing.find_duplicates
    over one batch per input group (groups with fewer than 2 files are skipped).
    Returns (new_groups, stats): display dicts (title = first file's name,
    size = that group's file size, files via _file_dict) sorted by size
    descending, and the stats dict from find_duplicates.
    """
    size_groups: dict = {}
    for i, group in enumerate(groups):
        files = group.get("files") or []
        if len(files) < 2:
            continue
        size_groups[i] = [
            FileEntry(
                path=os.path.join(f["folder"], f["name"]),
                name=f["name"],
                size=f["size"],
                mtime=f["mtime"],
            )
            for f in files
        ]

    hashed_groups, stats = hashing.find_duplicates(
        size_groups,
        workers=workers,
        progress_cb=progress_cb,
        cancel_flag=cancel_flag,
    )

    new_groups = []
    for members in hashed_groups.values():
        if len(members) < 2:
            continue
        new_groups.append(
            {
                "title": members[0].name,
                "size": members[0].size,
                "files": [_file_dict(f) for f in members],
            }
        )
    new_groups.sort(key=lambda g: g["size"], reverse=True)
    return new_groups, stats


class HashWorker(QObject):
    """Verifies display groups in a worker thread and emits progress/finished/failed."""

    progress = Signal(int, int, str)     # done, total, path
    finished = Signal(list, dict, bool)  # groups, stats, cancelled
    failed = Signal(str)                 # error message

    def __init__(self, groups):
        super().__init__()
        self._groups = groups
        self._cancel_flag = threading.Event()

    def run(self):
        """Verify the groups and emit finished (or failed on error)."""
        try:
            last_emit = [0.0]

            def on_progress(done: int, total: int, path: str) -> None:
                # Throttle: ~10 updates/s, always emit the final one.
                now = time.monotonic()
                if done >= total or now - last_emit[0] >= PROGRESS_INTERVAL:
                    last_emit[0] = now
                    self.progress.emit(done, total, path)

            groups, stats = verify_groups(
                self._groups,
                progress_cb=on_progress,
                cancel_flag=self._cancel_flag,
            )
            self.finished.emit(groups, stats, self._cancel_flag.is_set())
        except Exception as e:
            self.failed.emit(str(e))

    def cancel(self):
        """Signal the verification to stop. run() still emits finished."""
        self._cancel_flag.set()


class TrashWorker(QObject):
    """Moves planned files to the Trash in a worker thread."""

    progress = Signal(int, int, str)  # done, total, path
    finished = Signal(dict)           # result dict
    failed = Signal(str)              # error message

    def __init__(self, groups, plan, trash_fn, protection=None):
        super().__init__()
        self._groups = groups
        self._plan = plan
        self._trash_fn = trash_fn
        self._protection = protection
        self._cancel_flag = threading.Event()

    def run(self):
        """Execute the plan and emit finished (or failed on error)."""
        try:
            last_emit = [0.0]
            total = len(self._plan)

            def on_progress(done: int, total_: int, path: str) -> None:
                # Throttle: ~10 updates/s, always emit the final one.
                now = time.monotonic()
                if done >= total_ or now - last_emit[0] >= PROGRESS_INTERVAL:
                    last_emit[0] = now
                    self.progress.emit(done, total_, path)

            result = cleanup.execute_trash(
                self._groups,
                self._plan,
                self._trash_fn,
                cancel_flag=self._cancel_flag,
                progress_cb=on_progress,
                protection=self._protection,
            )
            self.finished.emit(result)
        except Exception as e:
            self.failed.emit(str(e))

    def cancel(self):
        """Signal the trash to stop. run() still emits finished."""
        self._cancel_flag.set()


class TraceWorker(QObject):
    """Traces what depends on a list of files, in a worker thread."""

    progress = Signal(int, int, str)       # done, total, path
    finished = Signal(object, list, bool)  # {path: evidence}, notes, cancelled
    failed = Signal(str)                   # error message

    def __init__(self, paths, roots):
        super().__init__()
        self._paths = list(paths)
        self._roots = list(roots)
        self._cancel_flag = threading.Event()

    def run(self):
        """Trace the files and emit finished (or failed on error)."""
        try:
            last_emit = [0.0]

            def on_progress(done: int, total: int, path: str) -> None:
                now = time.monotonic()
                if done >= total or now - last_emit[0] >= PROGRESS_INTERVAL:
                    last_emit[0] = now
                    self.progress.emit(done, total, path)

            results, notes = tracing.trace_files(
                self._paths,
                roots=self._roots,
                progress_cb=on_progress,
                cancel_flag=self._cancel_flag,
            )
            self.finished.emit(results, notes, self._cancel_flag.is_set())
        except Exception as e:
            self.failed.emit(str(e))

    def cancel(self):
        """Signal the trace to stop. run() still emits finished (partial results)."""
        self._cancel_flag.set()


class DamagedWorker(QObject):
    """Scans folders and looks for unreadable images that have a readable twin."""

    progress = Signal(int, int, str)  # done, total, path
    finished = Signal(list, bool)     # findings, cancelled
    failed = Signal(str)              # error message

    def __init__(self, roots, skip_hidden=True, skip_projects=True):
        super().__init__()
        self._roots = list(roots)
        self._skip_hidden = skip_hidden
        self._skip_projects = skip_projects
        self._cancel_flag = threading.Event()

    def run(self):
        """Scan, look for damaged copies and emit finished (or failed on error)."""
        try:
            entries, _ = scan(
                self._roots,
                exclude_dirs_for(self._roots, self._skip_hidden),
                cancel_flag=self._cancel_flag,
                skip_hidden=self._skip_hidden,
                skip_projects=self._skip_projects,
            )
            last_emit = [0.0]

            def on_progress(done: int, total: int, path: str) -> None:
                now = time.monotonic()
                if done >= total or now - last_emit[0] >= PROGRESS_INTERVAL:
                    last_emit[0] = now
                    self.progress.emit(done, total, path)

            findings = damaged.find_damaged(
                entries, progress_cb=on_progress, cancel_flag=self._cancel_flag
            )
            self.finished.emit(findings, self._cancel_flag.is_set())
        except Exception as e:
            self.failed.emit(str(e))

    def cancel(self):
        """Signal the search to stop. run() still emits finished."""
        self._cancel_flag.set()


class MusicWorker(QObject):
    """Scans folders and finds duplicate music (identical audio and same tune).

    The audio modules are imported here, not at the top of the file, so the app
    starts even when the optional audio packages are not installed.
    """

    progress = Signal(str, int, int)  # phase, done, total
    finished = Signal(list, bool)     # groups, cancelled
    failed = Signal(str)              # error message

    def __init__(self, roots, threshold, cache_path, skip_hidden=True,
                 skip_projects=True, use_fingerprint=True):
        super().__init__()
        self._roots = list(roots)
        self._threshold = threshold
        self._cache_path = cache_path
        self._skip_hidden = skip_hidden
        self._skip_projects = skip_projects
        self._use_fingerprint = use_fingerprint
        self._cancel_flag = threading.Event()

    def run(self):
        """Scan, find the groups and emit finished (or failed on error)."""
        try:
            import music

            entries, _ = scan(
                self._roots,
                exclude_dirs_for(self._roots, self._skip_hidden),
                cancel_flag=self._cancel_flag,
                skip_hidden=self._skip_hidden,
                skip_projects=self._skip_projects,
            )
            last = {"t": 0.0, "phase": ""}

            def on_progress(phase: str, done: int, total: int) -> None:
                now = time.monotonic()
                if phase != last["phase"] or done >= total or now - last["t"] >= PROGRESS_INTERVAL:
                    last["t"], last["phase"] = now, phase
                    self.progress.emit(phase, done, total)

            groups = music.find_music_duplicates(
                entries,
                cache_path=self._cache_path,
                threshold=self._threshold,
                use_fingerprint=self._use_fingerprint,
                progress_cb=on_progress,
                cancel_flag=self._cancel_flag,
            )
            self.finished.emit(groups, self._cancel_flag.is_set())
        except Exception as e:
            self.failed.emit(str(e))

    def cancel(self):
        """Signal the search to stop. run() still emits finished."""
        self._cancel_flag.set()


class ScanWorker(QObject):
    """Scans roots in a worker thread and emits progress/finished/failed."""

    progress = Signal(int, str)        # files_found, current_dir
    finished = Signal(list, int, int)  # groups, total_files_scanned, skipped
    failed = Signal(str)               # error message

    def __init__(self, roots, mode, case_sensitive, include_empty, skip_hidden=False,
                 skip_projects=False):
        super().__init__()
        self._skip_projects = skip_projects
        self._roots = roots
        self._mode = mode
        self._case_sensitive = case_sensitive
        self._include_empty = include_empty
        self._skip_hidden = skip_hidden
        self._cancel_flag = threading.Event()

    def run(self):
        """Scan, build groups and emit finished (or failed on error)."""
        try:
            entries, skipped = scan(
                self._roots,
                exclude_dirs_for(self._roots, self._skip_hidden),
                progress_cb=self._on_progress,
                cancel_flag=self._cancel_flag,
                skip_hidden=self._skip_hidden,
                skip_projects=self._skip_projects,
            )
            groups = build_groups(
                entries, self._mode, self._case_sensitive, self._include_empty
            )
            self.finished.emit(groups, len(entries), skipped)
        except Exception as e:
            self.failed.emit(str(e))

    def _on_progress(self, files_found, current_dir):
        self.progress.emit(files_found, current_dir)

    def cancel(self):
        """Signal the scan to stop. run() still emits finished with partial results."""
        self._cancel_flag.set()


if __name__ == "__main__":
    testdata = Path(__file__).parent / "testdata"
    entries, skipped = scan([str(testdata)], set())

    # exact, defaults -> 3 groups (big_file.bin, dup_a.txt, large_pair.bin)
    exact = build_groups(entries, "exact", False, False)
    assert len(exact) == 3, f"exact defaults: expected 3 groups, got {len(exact)}"
    titles = {g["title"] for g in exact}
    assert titles == {"big_file.bin", "dup_a.txt", "large_pair.bin"}, (
        f"unexpected exact titles: {titles}"
    )

    # exact with include_empty=True -> 4 groups
    exact_empty = build_groups(entries, "exact", False, True)
    assert len(exact_empty) == 4, (
        f"exact include_empty: expected 4 groups, got {len(exact_empty)}"
    )

    # similar -> one group contains the 4 report variants
    similar = build_groups(entries, "similar", False, False)
    four = [g for g in similar if len(g["files"]) == 4]
    assert len(four) == 1, f"similar: expected one group of 4, got {len(four)}"
    names = {f["name"] for f in four[0]["files"]}
    assert names == {
        "report.pdf",
        "report (1).pdf",
        "Copy of report.pdf",
        "report - Copy.pdf",
    }, f"unexpected similar names: {names}"

    # content -> one group of 4 files (the report variants)
    content = build_groups(entries, "content", False, False)
    four = [g for g in content if len(g["files"]) == 4]
    assert len(four) == 1, f"content: expected one group of 4, got {len(four)}"
    names = {f["name"] for f in four[0]["files"]}
    assert names == {
        "report.pdf",
        "report (1).pdf",
        "Copy of report.pdf",
        "report - Copy.pdf",
    }, f"unexpected content names: {names}"

    # verify_groups on exact -> 2 groups (large_pair.bin dropped)
    exact_verified, exact_stats = verify_groups(
        build_groups(entries, "exact", False, False)
    )
    assert len(exact_verified) == 2, (
        f"exact verify: expected 2 groups, got {len(exact_verified)}"
    )
    verified_titles = {g["title"] for g in exact_verified}
    assert verified_titles == {"big_file.bin", "dup_a.txt"}, (
        f"unexpected verified titles: {verified_titles}"
    )
    assert exact_stats["full_hashed"] == 4, (
        f"exact verify: expected full_hashed == 4, got {exact_stats['full_hashed']}"
    )
    assert exact_stats["backend"] == "blake3", (
        f"unexpected backend: {exact_stats['backend']}"
    )

    # verify_groups on similar -> 3 groups, one with the 4 report variants
    similar_verified, _ = verify_groups(
        build_groups(entries, "similar", False, False)
    )
    assert len(similar_verified) == 3, (
        f"similar verify: expected 3 groups, got {len(similar_verified)}"
    )
    four = [g for g in similar_verified if len(g["files"]) == 4]
    assert len(four) == 1, f"similar verify: expected one group of 4, got {len(four)}"
    names = {f["name"] for f in four[0]["files"]}
    assert names == {
        "report.pdf",
        "report (1).pdf",
        "Copy of report.pdf",
        "report - Copy.pdf",
    }, f"unexpected similar verified names: {names}"

    # verify_groups on content -> 3 groups, one with 4 files
    content_verified, _ = verify_groups(
        build_groups(entries, "content", False, False)
    )
    assert len(content_verified) == 3, (
        f"content verify: expected 3 groups, got {len(content_verified)}"
    )
    four = [g for g in content_verified if len(g["files"]) == 4]
    assert len(four) == 1, f"content verify: expected one group of 4, got {len(four)}"

    # cancelled run: set the flag before the call, assert it returns without raising
    cancel_flag = threading.Event()
    cancel_flag.set()
    cancelled_groups, _ = verify_groups(
        build_groups(entries, "exact", False, False), cancel_flag=cancel_flag
    )
    assert isinstance(cancelled_groups, list), (
        f"cancelled verify: expected a list, got {type(cancelled_groups)}"
    )

    # --- hidden / app-data folder exclusion ---
    import shutil
    import tempfile

    tmp = tempfile.mkdtemp()
    try:
        def touch(rel):
            full = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(b"same")
            return full

        for rel in (
            "normal/a.txt", "normal2/a.txt",
            ".hidden/a.txt", "sub/.cache/a.txt",
            "node_modules/a.txt", "snap/a.txt", "__pycache__/a.txt",
        ):
            touch(rel)

        def rels(found):
            return sorted(os.path.relpath(f.path, tmp).replace(os.sep, "/") for f in found)

        everything, _ = scan([tmp], set())
        assert len(everything) == 7, rels(everything)

        skipped_run, _ = scan(
            [tmp], exclude_dirs_for([tmp], True), skip_hidden=True
        )
        assert rels(skipped_run) == ["normal/a.txt", "normal2/a.txt"], rels(skipped_run)

        # skip_hidden off: nothing is excluded.
        assert exclude_dirs_for([tmp], False) == set()

        # A root the user chose on purpose is still scanned, even if its name
        # is on the app-data list or is hidden.
        snap_root = os.path.join(tmp, "snap")
        assert "snap" not in exclude_dirs_for([snap_root], True)
        got, _ = scan([snap_root], exclude_dirs_for([snap_root], True), skip_hidden=True)
        assert rels(got) == ["snap/a.txt"], rels(got)
        hidden_root = os.path.join(tmp, ".hidden")
        got, _ = scan([hidden_root], exclude_dirs_for([hidden_root], True), skip_hidden=True)
        assert rels(got) == [".hidden/a.txt"], rels(got)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # --- project folder skipping ---
    tmp = tempfile.mkdtemp()
    try:
        def touch2(rel):
            full = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(b"same")

        for rel in ("plain/a.txt", "plain2/a.txt", "repo/a.txt", "repo/src/a.txt",
                    "other/hg/a.txt"):
            touch2(rel)
        os.makedirs(os.path.join(tmp, "repo", ".git"))
        os.makedirs(os.path.join(tmp, "other", "hg", ".hg"))

        def rels2(found):
            return sorted(os.path.relpath(f.path, tmp).replace(os.sep, "/") for f in found)

        got, _ = scan([tmp], set(), skip_projects=True)
        assert rels2(got) == ["plain/a.txt", "plain2/a.txt"], rels2(got)
        got, _ = scan([tmp], set(), skip_projects=False)
        assert len(got) == 5, rels2(got)
        touch2("profile/a.txt")
        touch2("profile/sub/a.txt")
        open(os.path.join(tmp, "profile", "prefs.js"), "w").close()
        got, _ = scan([tmp], set(), skip_projects=True)
        assert not any("profile" in r for r in rels2(got)), rels2(got)
        touch2("webapp/a.txt")
        touch2("webapp/static/a.txt")
        open(os.path.join(tmp, "webapp", "package.json"), "w").close()
        got, _ = scan([tmp], set(), skip_projects=True)
        assert not any("webapp" in r for r in rels2(got)), rels2(got)
        # A project chosen as a root on purpose is scanned (but not the
        # nested project folders below it).
        got, _ = scan([os.path.join(tmp, "repo")], set(), skip_projects=True)
        assert rels2(got) == ["repo/a.txt", "repo/src/a.txt"], rels2(got)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("WORKER SELFTEST OK")


class ImageWorker(QObject):
    """Scans folders and finds near-duplicate pictures (see images.py)."""

    progress = Signal(str, int, int)  # phase, done, total
    finished = Signal(list, bool)     # groups, cancelled
    failed = Signal(str)              # error message

    def __init__(self, roots, max_bits, cache_path, skip_hidden=True, skip_projects=True):
        super().__init__()
        self._roots = list(roots)
        self._max_bits = max_bits
        self._cache_path = cache_path
        self._skip_hidden = skip_hidden
        self._skip_projects = skip_projects
        self._cancel_flag = threading.Event()

    def run(self):
        try:
            import images  # needs numpy: imported here so the app starts without it

            entries, _ = scan(
                self._roots,
                exclude_dirs_for(self._roots, self._skip_hidden),
                cancel_flag=self._cancel_flag,
                skip_hidden=self._skip_hidden,
                skip_projects=self._skip_projects,
            )
            last = {"t": 0.0, "phase": ""}

            def on_progress(phase: str, done: int, total: int) -> None:
                now = time.monotonic()
                if phase != last["phase"] or done >= total or now - last["t"] >= PROGRESS_INTERVAL:
                    last["t"], last["phase"] = now, phase
                    self.progress.emit(phase, done, total)

            groups = images.find_image_duplicates(
                entries, cache_path=self._cache_path, max_bits=self._max_bits,
                progress_cb=on_progress, cancel_flag=self._cancel_flag,
            )
            self.finished.emit(groups, self._cancel_flag.is_set())
        except Exception as e:
            self.failed.emit(str(e))

    def cancel(self):
        self._cancel_flag.set()


class VideoWorker(QObject):
    """Scans folders and finds the same video saved more than once (see videos.py)."""

    progress = Signal(str, int, int)  # phase, done, total
    finished = Signal(list, bool)     # groups, cancelled
    failed = Signal(str)              # error message

    def __init__(self, roots, max_bits, cache_path, skip_hidden=True, skip_projects=True):
        super().__init__()
        self._roots = list(roots)
        self._max_bits = max_bits
        self._cache_path = cache_path
        self._skip_hidden = skip_hidden
        self._skip_projects = skip_projects
        self._cancel_flag = threading.Event()

    def run(self):
        try:
            import videos  # needs av + numpy: imported here so the app starts without them

            entries, _ = scan(
                self._roots,
                exclude_dirs_for(self._roots, self._skip_hidden),
                cancel_flag=self._cancel_flag,
                skip_hidden=self._skip_hidden,
                skip_projects=self._skip_projects,
            )
            last = {"t": 0.0, "phase": ""}

            def on_progress(phase: str, done: int, total: int) -> None:
                now = time.monotonic()
                if phase != last["phase"] or done >= total or now - last["t"] >= PROGRESS_INTERVAL:
                    last["t"], last["phase"] = now, phase
                    self.progress.emit(phase, done, total)

            groups = videos.find_video_duplicates(
                entries, cache_path=self._cache_path, max_bits=self._max_bits,
                progress_cb=on_progress, cancel_flag=self._cancel_flag,
            )
            self.finished.emit(groups, self._cancel_flag.is_set())
        except Exception as e:
            self.failed.emit(str(e))

    def cancel(self):
        self._cancel_flag.set()


class ModelWorker(QObject):
    """Scans folders and finds the same 3D model (STL) saved more than once (see models.py)."""

    progress = Signal(str, int, int)  # phase, done, total
    finished = Signal(dict, bool)     # result {"files", "edges"}, cancelled
    failed = Signal(str)              # error message

    def __init__(self, roots, cache_path, skip_hidden=True, skip_projects=True):
        super().__init__()
        self._roots = list(roots)
        self._cache_path = cache_path
        self._skip_hidden = skip_hidden
        self._skip_projects = skip_projects
        self._cancel_flag = threading.Event()

    def run(self):
        try:
            import models  # needs numpy: imported here so the app starts without it

            entries, _ = scan(
                self._roots,
                exclude_dirs_for(self._roots, self._skip_hidden),
                cancel_flag=self._cancel_flag,
                skip_hidden=self._skip_hidden,
                skip_projects=self._skip_projects,
            )
            last = {"t": 0.0, "phase": ""}

            def on_progress(phase: str, done: int, total: int) -> None:
                now = time.monotonic()
                if phase != last["phase"] or done >= total or now - last["t"] >= PROGRESS_INTERVAL:
                    last["t"], last["phase"] = now, phase
                    self.progress.emit(phase, done, total)

            result = models.find_model_matches(
                entries, cache_path=self._cache_path,
                progress_cb=on_progress, cancel_flag=self._cancel_flag,
            )
            self.finished.emit(result or {"files": [], "edges": []}, self._cancel_flag.is_set())
        except Exception as e:
            self.failed.emit(str(e))

    def cancel(self):
        self._cancel_flag.set()

