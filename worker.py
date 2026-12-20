"""Background workers for the duplicate file finder.

Pure helpers (build_groups, verify_groups) plus BaseWorker - the plumbing
every background job shares (cancel flag, ~10 Hz progress throttle,
finished/failed signals WITH the traceback) - and the jobs themselves, each
a QObject that lives in a worker thread. No GUI code beyond the
QObject/Signal declarations.
"""

from __future__ import annotations

import os
import threading
import time
import traceback
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from scanner import APP_DATA_DIRS, FileEntry, scan
from matching import group_by_exact_name, group_by_similar_name, filter_by_size
import cleanup
import damaged
import export
import hashing
import tracing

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

    mode is "exact", "similar" or "content". Returns a list of dicts of the
    shape {"title": str, "size": int, "files": [{"name", "size", "folder",
    "mtime"}]}. Sorted by size descending.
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


def verify_groups(groups, workers=4, progress_cb=None, cancel_flag=None, bytes_cb=None):
    """Verify display groups by re-hashing their files.

    Takes display groups ({"title", "size", "files": [{"name", "size", "folder",
    "mtime"}]}), rebuilds each file as a FileEntry and runs hashing.find_duplicates
    over one batch per input group (groups with fewer than 2 files are skipped).
    Returns (new_groups, stats): display dicts (title = first file's name,
    size = that group's file size, files via _file_dict) sorted by size
    descending, and the stats dict from find_duplicates. bytes_cb is passed on
    (byte progress, see hashing.find_duplicates).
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
        bytes_cb=bytes_cb,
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


class BaseWorker(QObject):
    """Plumbing every background job shares; subclasses implement _work().

    The nine jobs used to repeat the same boilerplate: a threading.Event
    cancel flag, cancel(), an identical ~10 Hz progress throttle, and
    "except Exception as e: self.failed.emit(str(e))" - the last one losing
    the traceback ENTIRELY, which is fatal in an AppImage with no terminal.
    All of it lives here now:

      * cancel() sets cancel_flag, the flag handed to the underlying call;
      * run() wraps _work() so an exception becomes failed(message, traceback);
      * emit_throttled() is the shared ~10 Hz progress gate (CountedWorker /
        PhasedWorker build the concrete report_progress methods on it);
      * finished carries Signal(object): the nine jobs have different payload
        shapes, so each emits its payload wrapped in a tuple and the GUI
        unpacks it.
    """

    finished = Signal(object)   # the job's payload, wrapped in a tuple
    failed = Signal(str, str)   # message, traceback (format_exc())

    def __init__(self) -> None:
        super().__init__()
        self._cancel = threading.Event()
        self._last_emit = 0.0
        self._phase = ""

    @property
    def cancel_flag(self) -> threading.Event:
        """The flag passed to the underlying call; set() by cancel()."""
        return self._cancel

    def cancel(self) -> None:
        """Signal the job to stop; run() still emits finished."""
        self._cancel.set()

    def run(self) -> None:
        """Run _work(), turning an exception into failed(message, traceback).

        The traceback matters as much as the message: without a terminal the
        GUI shows it in the error dialog's Details and appends it to
        errors.log.
        """
        try:
            self._work()
        except Exception as e:
            self.failed.emit(str(e), traceback.format_exc())

    def _work(self) -> None:
        """The job body. Subclasses override; finished is emitted here."""
        raise NotImplementedError

    def emit_throttled(self, force: bool, emit) -> None:
        """Call emit() now unless the last emit was < PROGRESS_INTERVAL ago.

        force=True always emits (the final update, or a new phase): the
        progress bar must never end on a stale value.
        """
        now = time.monotonic()
        if force or now - self._last_emit >= PROGRESS_INTERVAL:
            self._last_emit = now
            emit()


class CountedWorker(BaseWorker):
    """A job that reports progress as (done, total, path)."""

    progress = Signal(int, int, str)  # done, total, path

    def report_progress(self, done: int, total: int, path: str) -> None:
        """Throttled progress; the final update (done >= total) always goes out."""
        self.emit_throttled(
            done >= total, lambda: self.progress.emit(done, total, path)
        )


class PhasedWorker(BaseWorker):
    """A job that reports progress as (phase, done, total) (the matchers)."""

    progress = Signal(str, int, int)  # phase, done, total

    def report_progress(self, phase: str, done: int, total: int) -> None:
        """Throttled progress; a new phase or the final update always goes out."""
        force = phase != self._phase or done >= total
        if force:
            self._phase = phase
        self.emit_throttled(force, lambda: self.progress.emit(phase, done, total))


class HashWorker(BaseWorker):
    """Verifies display groups in a worker thread and emits progress/finished/failed.

    Progress is in BYTES (phase, done_bytes, total_bytes, done_files,
    total_files): with the biggest files first, a file count sat near 0 %
    while most of the data had already been read. The byte values ride as
    Python objects because a Qt int is 32-bit (20 GB would overflow).
    """

    progress = Signal(str, object, object, int, int)

    def __init__(self, groups):
        super().__init__()
        self._groups = groups

    def report_bytes(self, phase, done, total, done_files, total_files) -> None:
        """Throttled; a phase's first and last update always go out."""
        self.emit_throttled(
            done == 0 or done >= total,
            lambda: self.progress.emit(phase, done, total, done_files, total_files),
        )

    def _work(self) -> None:
        """Verify the groups and emit finished ((groups, stats, cancelled),)."""
        groups, stats = verify_groups(
            self._groups,
            cancel_flag=self.cancel_flag,
            bytes_cb=self.report_bytes,
        )
        self.finished.emit((groups, stats, self.cancel_flag.is_set()))


class TrashWorker(CountedWorker):
    """Moves planned files to the Trash in a worker thread.

    log_path: the undo log. append_log runs INSIDE the worker, immediately
    after execute_trash, so a crash in that window cannot leave trashed
    files without an undo record any more. If append_log raises, the job
    STILL finishes: the files are in the Trash, so the GUI must learn which
    ones moved. The result carries "log_error" (message) and "log_traceback".
    """

    def __init__(self, groups, plan, trash_fn, protection=None, log_path=None):
        super().__init__()
        self._groups = groups
        self._plan = plan
        self._trash_fn = trash_fn
        self._protection = protection
        self._log_path = log_path

    def _work(self) -> None:
        """Execute the plan, write the undo log, emit finished ((result,),)."""
        result = cleanup.execute_trash(
            self._groups,
            self._plan,
            self._trash_fn,
            cancel_flag=self.cancel_flag,
            progress_cb=self.report_progress,
            protection=self._protection,
        )
        if self._log_path is not None:
            try:
                cleanup.append_log(
                    self._log_path, result["moved"], result.get("destinations")
                )
            except OSError as e:
                result["log_error"] = (
                    f"The {len(result['moved'])} file(s) are already in the Trash, "
                    f"but the undo log could not be written ({e}) - Undo is unavailable "
                    "for this batch."
                )
                result["log_traceback"] = traceback.format_exc()
        self.finished.emit((result,))


class TraceWorker(CountedWorker):
    """Traces what depends on a list of files, in a worker thread."""

    def __init__(self, paths, roots):
        super().__init__()
        self._paths = list(paths)
        self._roots = list(roots)

    def _work(self) -> None:
        """Trace the files; finished (({path: evidence}, notes, cancelled),)."""
        results, notes = tracing.trace_files(
            self._paths,
            roots=self._roots,
            progress_cb=self.report_progress,
            cancel_flag=self.cancel_flag,
        )
        self.finished.emit((results, notes, self.cancel_flag.is_set()))


class DamagedWorker(CountedWorker):
    """Scans folders and looks for unreadable images that have a readable twin."""

    def __init__(self, roots, skip_hidden=True, skip_projects=True):
        super().__init__()
        self._roots = list(roots)
        self._skip_hidden = skip_hidden
        self._skip_projects = skip_projects

    def _work(self) -> None:
        """Scan, look for damaged copies; finished ((findings, cancelled),)."""
        entries, _ = scan(
            self._roots,
            exclude_dirs_for(self._roots, self._skip_hidden),
            cancel_flag=self.cancel_flag,
            skip_hidden=self._skip_hidden,
            skip_projects=self._skip_projects,
        )
        findings = damaged.find_damaged(
            entries, progress_cb=self.report_progress, cancel_flag=self.cancel_flag
        )
        self.finished.emit((findings, self.cancel_flag.is_set()))


class MusicWorker(PhasedWorker):
    """Scans folders and finds duplicate music (identical audio and same tune).

    The audio modules are imported here, not at the top of the file, so the app
    starts even when the optional audio packages are not installed.
    """

    def __init__(self, roots, threshold, cache_path, skip_hidden=True,
                 skip_projects=True, use_fingerprint=True):
        super().__init__()
        self._roots = list(roots)
        self._threshold = threshold
        self._cache_path = cache_path
        self._skip_hidden = skip_hidden
        self._skip_projects = skip_projects
        self._use_fingerprint = use_fingerprint

    def _work(self) -> None:
        """Scan, find the groups; finished ((groups, cancelled),)."""
        import music

        entries, _ = scan(
            self._roots,
            exclude_dirs_for(self._roots, self._skip_hidden),
            cancel_flag=self.cancel_flag,
            skip_hidden=self._skip_hidden,
            skip_projects=self._skip_projects,
        )
        groups = music.find_music_duplicates(
            entries,
            cache_path=self._cache_path,
            threshold=self._threshold,
            use_fingerprint=self._use_fingerprint,
            progress_cb=self.report_progress,
            cancel_flag=self.cancel_flag,
        )
        self.finished.emit((groups, self.cancel_flag.is_set()))


class ScanWorker(BaseWorker):
    """Scans roots in a worker thread and emits progress/finished/failed.

    Its progress shape ((files_found, current_dir), no total) matches the
    scanner's own callback, and scanner.py already throttles it to every
    0.2 s - so it passes the signal straight through instead of going
    through CountedWorker's (done, total, path) gate.
    """

    progress = Signal(int, str)        # files_found, current_dir

    def __init__(self, roots, mode, case_sensitive, include_empty, skip_hidden=False,
                 skip_projects=False):
        super().__init__()
        self._skip_projects = skip_projects
        self._roots = roots
        self._mode = mode
        self._case_sensitive = case_sensitive
        self._include_empty = include_empty
        self._skip_hidden = skip_hidden

    def _work(self) -> None:
        """Scan, build groups; finished ((groups, total_files, skipped),)."""
        entries, skipped = scan(
            self._roots,
            exclude_dirs_for(self._roots, self._skip_hidden),
            progress_cb=self.progress.emit,
            cancel_flag=self.cancel_flag,
            skip_hidden=self._skip_hidden,
            skip_projects=self._skip_projects,
        )
        groups = build_groups(
            entries, self._mode, self._case_sensitive, self._include_empty
        )
        self.finished.emit((groups, len(entries), skipped))


class ImageWorker(PhasedWorker):
    """Scans folders and finds near-duplicate pictures (see images.py)."""

    def __init__(self, roots, max_bits, cache_path, skip_hidden=True, skip_projects=True):
        super().__init__()
        self._roots = list(roots)
        self._max_bits = max_bits
        self._cache_path = cache_path
        self._skip_hidden = skip_hidden
        self._skip_projects = skip_projects

    def _work(self) -> None:
        """Scan, match the pictures; finished ((groups, cancelled),)."""
        import images  # needs numpy: imported here so the app starts without it

        entries, _ = scan(
            self._roots,
            exclude_dirs_for(self._roots, self._skip_hidden),
            cancel_flag=self.cancel_flag,
            skip_hidden=self._skip_hidden,
            skip_projects=self._skip_projects,
        )
        groups = images.find_image_duplicates(
            entries, cache_path=self._cache_path, max_bits=self._max_bits,
            progress_cb=self.report_progress, cancel_flag=self.cancel_flag,
        )
        self.finished.emit((groups, self.cancel_flag.is_set()))


class VideoWorker(PhasedWorker):
    """Scans folders and finds the same video saved more than once (see videos.py)."""

    def __init__(self, roots, max_bits, cache_path, skip_hidden=True, skip_projects=True):
        super().__init__()
        self._roots = list(roots)
        self._max_bits = max_bits
        self._cache_path = cache_path
        self._skip_hidden = skip_hidden
        self._skip_projects = skip_projects

    def _work(self) -> None:
        """Scan, match the videos; finished ((groups, cancelled),)."""
        import videos  # needs av + numpy: imported here so the app starts without them

        entries, _ = scan(
            self._roots,
            exclude_dirs_for(self._roots, self._skip_hidden),
            cancel_flag=self.cancel_flag,
            skip_hidden=self._skip_hidden,
            skip_projects=self._skip_projects,
        )
        groups = videos.find_video_duplicates(
            entries, cache_path=self._cache_path, max_bits=self._max_bits,
            progress_cb=self.report_progress, cancel_flag=self.cancel_flag,
        )
        self.finished.emit((groups, self.cancel_flag.is_set()))


class ModelWorker(PhasedWorker):
    """Scans folders and finds the same 3D model (STL) saved more than once (see models.py)."""

    def __init__(self, roots, cache_path, skip_hidden=True, skip_projects=True):
        super().__init__()
        self._roots = list(roots)
        self._cache_path = cache_path
        self._skip_hidden = skip_hidden
        self._skip_projects = skip_projects

    def _work(self) -> None:
        """Scan, match the models; finished ((result, cancelled),)."""
        import models  # needs numpy: imported here so the app starts without it

        entries, _ = scan(
            self._roots,
            exclude_dirs_for(self._roots, self._skip_hidden),
            cancel_flag=self.cancel_flag,
            skip_hidden=self._skip_hidden,
            skip_projects=self._skip_projects,
        )
        result = models.find_model_matches(
            entries, cache_path=self._cache_path,
            progress_cb=self.report_progress, cancel_flag=self.cancel_flag,
        )
        # find_model_matches returns None on cancel; an empty result keeps the
        # GUI's payload shape one thing either way.
        self.finished.emit((result or {"files": [], "edges": []}, self.cancel_flag.is_set()))


class ArchiveWorker(PhasedWorker):
    """Scans folders and looks inside .zip/.rar/.7z archives (see archives.py)."""

    def __init__(self, roots, cache_path, skip_hidden=True, skip_projects=True):
        super().__init__()
        self._roots = list(roots)
        self._cache_path = cache_path
        self._skip_hidden = skip_hidden
        self._skip_projects = skip_projects

    def _work(self) -> None:
        """Scan, compare the archives; finished ((result, cancelled),)."""
        import archives

        self.report_progress("Scanning folders", 0, 1)
        entries, _ = scan(
            self._roots,
            exclude_dirs_for(self._roots, self._skip_hidden),
            cancel_flag=self.cancel_flag,
            skip_hidden=self._skip_hidden,
            skip_projects=self._skip_projects,
        )
        result = None
        if not self.cancel_flag.is_set():
            result = archives.find_archive_matches(
                entries, cache_path=self._cache_path,
                progress_cb=self.report_progress, cancel_flag=self.cancel_flag,
            )
        self.finished.emit((result, self.cancel_flag.is_set()))


class FolderDupesWorker(PhasedWorker):
    """Finds whole folders that are duplicates (see folder_dupes.py). Reads the
    verified groups and lists the candidate folders on disk; hashes nothing."""

    def __init__(self, groups, roots):
        super().__init__()
        self._groups = groups
        self._roots = list(roots)

    def _work(self) -> None:
        """Compare the folders; finished ((result, cancelled),)."""
        import folder_dupes

        result = folder_dupes.find_folder_matches(
            self._groups, self._roots,
            progress_cb=self.report_progress, cancel_flag=self.cancel_flag,
        )
        self.finished.emit((result, self.cancel_flag.is_set()))


class UndoWorker(BaseWorker):
    """Restores the most recent Trash batch (cleanup.undo_last) in a thread.

    No progress signal: undo_last reports none, and the batch is normally
    small (one trash run) - even on a network share it finishes quickly.
    """

    def __init__(self, log_path, entries):
        super().__init__()
        self._log_path = log_path
        self._entries = entries

    def _work(self) -> None:
        """Undo the batch; finished ((result,),)."""
        result = cleanup.undo_last(self._log_path, self._entries)
        self.finished.emit((result,))


class ExportWorker(BaseWorker):
    """Writes the results CSV (export.export_csv) in a thread.

    A huge result set (hundreds of thousands of rows) takes seconds to write,
    which used to freeze the window behind the Export button.
    """

    def __init__(self, groups, path):
        super().__init__()
        self._groups = groups
        self._path = path

    def _work(self) -> None:
        """Export; finished ((rows, path),) - the path rides along so the GUI
        needs no extra state to report where it wrote."""
        n = export.export_csv(self._groups, self._path)
        self.finished.emit((n, self._path))


class ImportWorker(CountedWorker):
    """Reads an exported CSV back and checks every listed file on disk.

    On a network share every row is a round trip, so this runs in a thread
    with progress and Cancel like the other jobs.
    """

    def __init__(self, path):
        super().__init__()
        self._path = path

    def _work(self) -> None:
        """Import; finished ((groups, report, path),)."""
        groups, report = export.import_csv(
            self._path, progress_cb=self.report_progress, cancel_flag=self.cancel_flag
        )
        self.finished.emit((groups, report, self._path))


if __name__ == "__main__":
    # testdata/ is not in the repo, so build the same tree in a temp folder.
    import tempfile
    from make_test_data import write_tree

    tmp = tempfile.TemporaryDirectory()
    testdata = Path(tmp.name).resolve()
    write_tree(testdata)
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

    # --- BaseWorker: cancel flag, traceback on failure, progress throttle ---
    class _Boom(BaseWorker):
        def _work(self):
            raise ValueError("boom")

    boom = _Boom()
    failures = []
    boom.failed.connect(lambda msg, tb: failures.append((msg, tb)))
    boom.run()
    assert failures and failures[0][0] == "boom", failures
    # The traceback is the point: an AppImage has no terminal.
    assert "Traceback" in failures[0][1] and "ValueError: boom" in failures[0][1]

    class _CountedProbe(CountedWorker):
        def _work(self):
            pass

    probe = _CountedProbe()
    probe.cancel()
    assert probe.cancel_flag.is_set()
    emitted = []
    probe.progress.connect(lambda d, t, p: emitted.append((d, t)))
    probe.report_progress(1, 10, "/a")    # first call: the throttle window is empty
    probe.report_progress(2, 10, "/b")    # immediate second call: throttled away
    probe.report_progress(10, 10, "/c")   # the final update always goes out
    assert emitted == [(1, 10), (10, 10)], emitted

    class _PhaseProbe(PhasedWorker):
        def _work(self):
            pass

    phase_probe = _PhaseProbe()
    phases = []
    phase_probe.progress.connect(lambda ph, d, t: phases.append(ph))
    phase_probe.report_progress("Reading", 1, 10)   # new phase: goes out
    phase_probe.report_progress("Reading", 2, 10)   # same phase, throttled window: held
    phase_probe.report_progress("Hashing", 3, 10)   # new phase: always goes out
    assert phases == ["Reading", "Hashing"], phases

    # --- TrashWorker: an unwritable undo log must not lose the result ---
    import tempfile as _tf
    with _tf.TemporaryDirectory() as _td:
        _src = os.path.join(_td, "a.txt")
        _keep = os.path.join(_td, "b.txt")
        for _p in (_src, _keep):
            with open(_p, "w") as _fh:
                _fh.write("same")
        _st = os.stat(_src)
        _files = [{"name": n, "folder": _td, "size": _st.st_size, "mtime": os.stat(os.path.join(_td, n)).st_mtime}
                  for n in ("a.txt", "b.txt")]
        _groups = [{"title": "a", "size": _st.st_size, "files": _files}]
        _plan, _ = cleanup.plan_trash(_groups, {_src})
        _got, _failed = [], []

        def _fake_trash(p):
            dest = os.path.join(_td, "trashed_" + os.path.basename(p))
            os.rename(p, dest)
            return dest

        # log path is inside a regular FILE, so makedirs/open raise OSError
        _blocker = os.path.join(_td, "blocker")
        open(_blocker, "w").close()
        _tw = TrashWorker(_groups, _plan, _fake_trash, log_path=os.path.join(_blocker, "log.txt"))
        _tw.finished.connect(lambda payload: _got.append(payload))
        _tw.failed.connect(lambda m, t: _failed.append(m))
        _tw.run()
        assert not _failed and len(_got) == 1, (_got, _failed)
        _res = _got[0][0]
        assert _res["moved"] == [_src] and not os.path.exists(_src), _res
        assert "undo log could not be written" in _res["log_error"], _res
        assert "Traceback" in _res["log_traceback"]
        # with a good log path there is no log_error
        _got.clear()
        _ok = os.path.join(_td, "log.txt")
        with open(os.path.join(_td, "c.txt"), "w") as _fh:
            _fh.write("same")
        _cst = os.stat(os.path.join(_td, "c.txt"))
        _g2 = [{"title": "c", "size": _cst.st_size, "files": [
            {"name": "c.txt", "folder": _td, "size": _cst.st_size, "mtime": _cst.st_mtime},
            {"name": "b.txt", "folder": _td, "size": _cst.st_size, "mtime": os.stat(_keep).st_mtime}]}]
        _p3, _ = cleanup.plan_trash(_g2, {os.path.join(_td, "c.txt")})
        _tw2 = TrashWorker(_g2, _p3, _fake_trash, log_path=_ok)
        _tw2.finished.connect(lambda payload: _got.append(payload))
        _tw2.run()
        assert _got and "log_error" not in _got[0][0], _got
        assert os.path.isfile(_ok)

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

    # --- ImageWorker / VideoWorker / ModelWorker (need the optional extras) ---
    # A tiny picture pair, video clip pair and STL pair; each worker runs on
    # the calling thread (run() is a plain method) and its signals are
    # collected synchronously. Skipped where the extras are not installed -
    # the app itself must start without them.
    try:
        import av
        import numpy as np
        HAVE_EXTRAS = True
    except ImportError:
        HAVE_EXTRAS = False

    if HAVE_EXTRAS:
        import struct

        from PySide6.QtGui import QColor, QImage

        tmp = tempfile.mkdtemp()
        try:
            img = QImage(64, 48, QImage.Format_RGB32)
            for y in range(48):
                for x in range(64):
                    img.setPixelColor(x, y, QColor((x * 3) % 256, (y * 5) % 256, 128))
            assert img.save(os.path.join(tmp, "pic.jpg"), "JPEG")
            shutil.copyfile(os.path.join(tmp, "pic.jpg"), os.path.join(tmp, "pic copy.jpg"))

            # A busy clip (moving coloured rectangles): a flat clip fingerprints
            # too few informative frames (videos.MIN_INFORMATIVE).
            rnd = np.random.default_rng(7)
            rects = [(int(rnd.integers(0, 56)), int(rnd.integers(0, 32)),
                      int(rnd.integers(10, 25)), int(rnd.integers(10, 25)),
                      rnd.integers(0, 256, 3)) for _ in range(6)]
            video = os.path.join(tmp, "clip.mp4")
            with av.open(video, "w") as out:
                stream = out.add_stream("mpeg4", rate=12)
                stream.width, stream.height, stream.pix_fmt = 96, 72, "yuv420p"
                for n in range(24):
                    img = np.full((72, 96, 3), 40, np.uint8)
                    for (x, y, rw, rh, col) in rects:
                        x2 = (x + n) % (96 - rw)
                        y2 = (y + n) % (72 - rh)
                        img[y2:y2 + rh, x2:x2 + rw] = col
                    frame = av.VideoFrame.from_ndarray(img, format="rgb24")
                    for packet in stream.encode(frame):
                        out.mux(packet)
                for packet in stream.encode(None):
                    out.mux(packet)
            shutil.copyfile(video, os.path.join(tmp, "clip copy.mp4"))

            # One tetrahedron (4 triangles), written twice.
            verts = [(0, 0, 0), (10, 0, 0), (5, 20, 0), (5, 10, 15)]
            tris = [(0, 1, 2), (0, 1, 3), (1, 2, 3), (2, 0, 3)]
            stl = b"\0" * 80 + struct.pack("<I", len(tris))
            for tri in tris:
                stl += struct.pack("<3f", 0, 0, 0)
                for k in tri:
                    stl += struct.pack("<3f", *verts[k])
                stl += b"\0\0"
            with open(os.path.join(tmp, "box.stl"), "wb") as fh:
                fh.write(stl)
            shutil.copyfile(os.path.join(tmp, "box.stl"), os.path.join(tmp, "box copy.stl"))

            def run_job(worker):
                """Run a worker here and now; return its (payload,) or error."""
                seen = []
                worker.finished.connect(lambda payload: seen.append(payload))
                worker.failed.connect(lambda m, tb: seen.append(("FAILED", m, tb)))
                worker.run()
                assert len(seen) == 1, f"expected one signal, got {seen}"
                return seen[0]

            payload = run_job(ImageWorker([tmp], 12, None))
            assert payload[1] is False, payload          # not cancelled
            groups = payload[0]
            assert len(groups) == 1 and len(groups[0]["files"]) == 2, groups

            payload = run_job(VideoWorker([tmp], 10, None))
            assert payload[1] is False, payload
            groups = payload[0]
            assert len(groups) == 1 and len(groups[0]["files"]) == 2, groups

            payload = run_job(ModelWorker([tmp], None))
            assert payload[1] is False, payload
            result = payload[0]
            assert len(result["files"]) == 2 and len(result["edges"]) == 1, result

            # Cancelled before it starts: the matchers return empty results and
            # the payload says so (models.py returns None -> the worker's
            # `result or {...}` keeps the shape).
            for worker in (ImageWorker([tmp], 12, None),
                           VideoWorker([tmp], 10, None),
                           ModelWorker([tmp], None)):
                worker.cancel()
                payload = run_job(worker)
                assert payload[1] is True, payload
                empty = payload[0]
                count = len(empty) if isinstance(empty, list) else len(empty["files"])
                assert count == 0, payload

            # UndoWorker + ExportWorker: the two jobs with no progress signal.
            log = os.path.join(tmp, "undo-log.txt")
            src = os.path.join(tmp, "src")
            os.makedirs(src)
            group_files = []
            for name in ("a.txt", "keeper.txt"):   # S5 needs a keeper of the group
                full = os.path.join(src, name)
                with open(full, "wb") as fh:
                    fh.write(b"x")
                os.utime(full, (1.0, 1.0))          # S4/S5 compare the recorded mtime
                group_files.append(
                    {"name": name, "size": 1, "folder": src, "mtime": 1.0}
                )

            def _trash(path):
                dest = os.path.join(tmp, "moved-" + os.path.basename(path))
                shutil.move(path, dest)
                return dest

            plan_result = cleanup.execute_trash(
                [{"title": "a", "size": 1, "files": group_files}],
                [{"path": os.path.join(src, "a.txt"), "name": "a.txt", "size": 1,
                  "mtime": 1.0, "group_index": 0}],
                _trash,
            )
            assert plan_result["moved"] == [os.path.join(src, "a.txt")], plan_result
            cleanup.append_log(log, plan_result["moved"], plan_result["destinations"])
            entries_pending = cleanup.pending_undo(log)
            assert len(entries_pending) == 1, entries_pending
            payload = run_job(UndoWorker(log, entries_pending))
            assert payload[0]["restored"] == [os.path.join(src, "a.txt")], payload
            assert cleanup.pending_undo(log) == []

            csv_path = os.path.join(tmp, "out.csv")
            payload = run_job(ExportWorker(exact, csv_path))
            assert payload[0] > 0 and payload[1] == csv_path, payload
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
                assert len(fh.read().splitlines()) > 1
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    else:
        print("ImageWorker/VideoWorker/ModelWorker checks skipped (no numpy/av)")

    print("WORKER SELFTEST OK")
