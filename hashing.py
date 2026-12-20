"""BLAKE3 hashing and duplicate detection for the duplicate file finder.

Standard library + blake3. No GUI code.
"""

from __future__ import annotations

import os
import threading
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Callable, Optional

import blake3

from scanner import FileEntry  # scan is only used by the self-test below

HASH_BACKEND = "blake3"
CHUNK_SIZE = 1024 * 1024  # 1 MiB
# The quick check also samples MIDDLE_SAMPLES chunks between head and tail, for
# files above MIDDLE_MIN_SIZE (so the chunks never overlap the head or tail).
MIDDLE_SAMPLES = 6
MIDDLE_MIN_SIZE = 1024 * 1024
# How often (seconds) byte progress is reported while big files are being read.
BYTES_TICK = 0.2
QUICK_PHASE = "Quick check"
FULL_PHASE = "Comparing contents"


def partial_read_size(size: int, sample: int = 65536) -> int:
    """How many bytes partial_hash reads for a file of this size."""
    if size <= 2 * sample:
        return size
    return sample * (2 + (MIDDLE_SAMPLES if size > MIDDLE_MIN_SIZE else 0))


class _ByteCounter:
    """Bytes read so far, added to from the hashing threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.value = 0

    def add(self, n: int) -> None:
        with self._lock:
            self.value += n


def partial_hash(path: str, size: int, sample: int = 65536) -> str:
    """Hash the first and last `sample` bytes of a file.

    If the file is at most 2*sample bytes, the whole file is hashed.
    The file size is mixed into the hash. Returns the hex digest.
    """
    h = blake3.blake3()
    h.update(str(size).encode("utf-8"))
    with open(path, "rb") as f:
        if size <= 2 * sample:
            # Small file: hash the whole thing.
            while True:
                chunk = f.read(CHUNK_SIZE)
                if not chunk:
                    break
                h.update(chunk)
        else:
            head = f.read(sample)
            h.update(head)
            # Evenly spaced chunks from the middle: two different files that
            # share a header and a trailer (same-size archives, re-encoded
            # media with a common container) are told apart here instead of
            # costing two full reads. Offsets depend only on the size, so
            # identical files always sample identical bytes.
            if size > MIDDLE_MIN_SIZE:
                for k in range(1, MIDDLE_SAMPLES + 1):
                    f.seek(sample + (size - 3 * sample) * k // (MIDDLE_SAMPLES + 1))
                    h.update(f.read(sample))
            f.seek(size - sample)
            tail = f.read(sample)
            h.update(tail)
    return h.hexdigest()


def full_hash(path: str, on_chunk: Optional[Callable[[int], None]] = None) -> str:
    """Hash the entire file in 1 MiB chunks. Returns the hex digest.

    on_chunk(n) is called after every chunk with its length (progress).
    """
    h = blake3.blake3()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
            if on_chunk is not None:
                on_chunk(len(chunk))
    return h.hexdigest()


def group_all_by_size(
    files: list[FileEntry], include_empty: bool = False
) -> dict[int, list[FileEntry]]:
    """Group files by size only (any name). Keeps groups with 2+ files.

    0-byte files are skipped unless include_empty is True.
    """
    groups: dict[int, list[FileEntry]] = {}
    for f in files:
        if f.size == 0 and not include_empty:
            continue
        groups.setdefault(f.size, []).append(f)
    return {size: members for size, members in groups.items() if len(members) >= 2}


def _safe_hash(hash_fn: Callable[[FileEntry], str], entry: FileEntry) -> Optional[str]:
    """Run hash_fn, returning None when the file cannot be read (OSError).

    PermissionError and FileNotFoundError are OSErrors, so one except covers
    "file unreadable". Anything ELSE is a coding bug, not a file problem: it
    is deliberately NOT swallowed here (see _parallel_hash).
    """
    try:
        return hash_fn(entry)
    except OSError:
        return None


def _parallel_hash(
    entries: list[FileEntry],
    hash_fn: Callable[[FileEntry], str],
    workers: int,
    cancel_flag: Optional[threading.Event],
    stats: dict,
    progress_cb: Optional[Callable[[int, int, str], None]],
    total: int,
    counter_key: str,
    tick: Optional[Callable[[int], None]] = None,
) -> tuple[list[tuple[FileEntry, str]], int]:
    """Hash entries in parallel; return (results, done).

    results is a list of (FileEntry, hexdigest) for successful hashes.
    done is the number of files processed (hashed or errored) in this call.
    Progress callbacks fire from the main thread as futures complete.
    tick(done), if given, is also called from the main thread every
    BYTES_TICK seconds while files are being read, and after every file,
    so byte progress keeps moving during one long read.
    """
    results: list[tuple[FileEntry, str]] = []
    queue = deque(entries)
    futures: dict = {}
    done = 0

    def _cancel_set() -> bool:
        return cancel_flag is not None and cancel_flag.is_set()

    with ThreadPoolExecutor(max_workers=workers) as executor:
        # Submit up to `workers * 4` initial tasks to keep the pool busy.
        while queue and len(futures) < workers * 4:
            if _cancel_set():
                break
            entry = queue.popleft()
            futures[executor.submit(_safe_hash, hash_fn, entry)] = entry

        while futures:
            done_futs, _ = wait(list(futures), return_when=FIRST_COMPLETED,
                                timeout=BYTES_TICK if tick is not None else None)
            if tick is not None:
                tick(done + len(done_futs))
            for fut in done_futs:
                entry = futures.pop(fut)
                # _safe_hash already turned unreadable files into None.
                # Anything else reaching here is a coding bug (a broken
                # hash_fn, not a broken file), so it propagates instead of
                # being counted as "errors" forever like a permissions error.
                h = fut.result()
                if h is None:
                    stats["errors"] += 1
                else:
                    stats[counter_key] += 1
                    results.append((entry, h))
                done += 1
                if progress_cb is not None:
                    progress_cb(done, total, entry.path)
                # Submit the next queued task.
                if queue and not _cancel_set():
                    next_entry = queue.popleft()
                    futures[executor.submit(_safe_hash, hash_fn, next_entry)] = next_entry

            # If cancelled, stop submitting and cancel pending futures.
            if _cancel_set():
                for fut in list(futures):
                    fut.cancel()
                futures.clear()

    return results, done


def find_duplicates(
    size_groups: dict,
    workers: int = 4,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_flag: Optional[threading.Event] = None,
    bytes_cb: Optional[Callable[[str, int, int, int, int], None]] = None,
) -> tuple[dict[str, list[FileEntry]], dict]:
    """Find exact duplicate files within size-grouped batches.

    Each value in size_groups is a list of FileEntry that already share a size
    (accepts both {(name, size): [...]} and {size: [...]} shapes). The groups
    must be disjoint (each path in at most one group); a path listed twice
    raises ValueError instead of silently losing its first group.
    Hard-link duplicates are removed before hashing. Files are partial-hashed
    first; sub-groups with fewer than 2 files are dropped, then survivors are
    full-hashed. Returns (groups keyed by full hash hexdigest, stats).

    progress_cb(done, total, path) counts FILES, per phase. bytes_cb(phase,
    done_bytes, total_bytes, done_files, total_files) counts BYTES read
    (QUICK_PHASE, then FULL_PHASE), including partway through a big file, so a
    few huge files at the start no longer leave the progress near 0 %.
    Unreadable files count as done, so both phases always end at 100 %.
    """
    stats: dict = {
        "partial_hashed": 0,
        "full_hashed": 0,
        "errors": 0,
        "backend": HASH_BACKEND,
    }

    def _cancel_set() -> bool:
        return cancel_flag is not None and cancel_flag.is_set()

    # Phase 0: remove hard-link duplicates per group.
    prepared: list[list[FileEntry]] = []
    for entries in size_groups.values():
        deduped: list[FileEntry] = []
        seen: set[tuple[int, int]] = set()
        for f in entries:
            try:
                st = os.stat(f.path)
            except OSError:
                stats["errors"] += 1
                continue
            if st.st_ino == 0:
                # Windows may report st_ino 0; treat as unique.
                deduped.append(f)
                continue
            key = (st.st_dev, st.st_ino)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(f)
        if len(deduped) >= 2:
            prepared.append(deduped)

    # Phase 1: partial-hash every file in one pass; drop sub-groups with < 2 files.
    flat: list[FileEntry] = []
    path_to_group: dict[str, int] = {}
    for group_index, deduped in enumerate(prepared):
        for entry in deduped:
            # path_to_group is a last-wins dict: a path listed in two groups
            # would silently lose its first group (its partial hash would be
            # attributed to the wrong group). Fail loudly instead.
            if entry.path in path_to_group:
                raise ValueError(
                    f"size groups must be disjoint; {entry.path} appears in "
                    f"two of them"
                )
            flat.append(entry)
            path_to_group[entry.path] = group_index
    total_partial = len(flat)
    survivors: list[FileEntry] = []
    quick_cb = progress_cb
    if bytes_cb is not None:
        quick_total = sum(partial_read_size(e.size) for e in flat)
        quick_done = [0, 0]   # bytes, files
        bytes_cb(QUICK_PHASE, 0, quick_total, 0, total_partial)

        def quick_cb(done, total, path, _sizes={e.path: e.size for e in flat}):
            quick_done[0] += partial_read_size(_sizes.get(path, 0))
            bytes_cb(QUICK_PHASE, quick_done[0], quick_total, done, total)
            if progress_cb is not None:
                progress_cb(done, total, path)
    results, _ = _parallel_hash(
        flat,
        lambda e: partial_hash(e.path, e.size),
        workers,
        cancel_flag,
        stats,
        quick_cb,
        total_partial,
        "partial_hashed",
    )
    if _cancel_set():
        return {}, stats
    by_partial: dict[tuple[int, str], list[FileEntry]] = {}
    for entry, h in results:
        gi = path_to_group[entry.path]
        by_partial.setdefault((gi, h), []).append(entry)
    for members in by_partial.values():
        if len(members) >= 2:
            survivors.extend(members)

    # Phase 2: full-hash the survivors; keep groups with 2+ files.
    total_full = len(survivors)
    counter = _ByteCounter()
    full_cb = progress_cb
    tick = None
    if bytes_cb is not None:
        full_total = sum(e.size for e in survivors)
        finished_short = [0]   # bytes NOT read from files that failed partway
        bytes_cb(FULL_PHASE, 0, full_total, 0, total_full)
        sizes = {e.path: e.size for e in survivors}
        read_by_path: dict = {}
        lock = threading.Lock()

        def on_chunk_for(path):
            def on_chunk(n):
                counter.add(n)
                with lock:
                    read_by_path[path] = read_by_path.get(path, 0) + n
            return on_chunk

        def full_cb(done, total, path):
            # a file that ended early (unreadable, shrank) still counts as done
            with lock:
                short = sizes.get(path, 0) - read_by_path.get(path, 0)
            if short > 0:
                finished_short[0] += short
            if progress_cb is not None:
                progress_cb(done, total, path)

        def tick(done_files):
            done_bytes = min(counter.value + finished_short[0], full_total)
            bytes_cb(FULL_PHASE, done_bytes, full_total, min(done_files, total_full), total_full)

        hash_one = lambda e: full_hash(e.path, on_chunk_for(e.path))
    else:
        hash_one = lambda e: full_hash(e.path)
    full_results, _ = _parallel_hash(
        survivors,
        hash_one,
        workers,
        cancel_flag,
        stats,
        full_cb,
        total_full,
        "full_hashed",
        tick,
    )
    if bytes_cb is not None and not _cancel_set():
        bytes_cb(FULL_PHASE, full_total, full_total, total_full, total_full)
    by_full: dict[str, list[FileEntry]] = {}
    for entry, h in full_results:
        by_full.setdefault(h, []).append(entry)
    groups = {h: members for h, members in by_full.items() if len(members) >= 2}

    return groups, stats


if __name__ == "__main__":
    # scan and the matcher helpers are used by NOTHING but this self-test,
    # so they stay out of the module's import surface (agent B owns matching).
    from scanner import scan
    from matching import group_by_exact_name, filter_by_size

    # testdata/ is not in the repo, so build the same tree in a temp folder.
    import tempfile
    from make_test_data import write_tree

    tmp = tempfile.TemporaryDirectory()
    testdata = Path(tmp.name).resolve()
    write_tree(testdata)
    entries, skipped = scan([str(testdata)], set())

    def rel(path: str) -> str:
        return Path(path).relative_to(testdata).as_posix()

    # Pipeline A: exact name -> size filter -> find_duplicates
    exact = group_by_exact_name(entries)
    by_size_a = filter_by_size(exact)
    groups_a, stats_a = find_duplicates(by_size_a)

    print("=== Pipeline A: exact name -> size -> hash ===")
    print(f"Groups: {len(groups_a)}")
    for h, members in groups_a.items():
        print(f"  [{h[:12]}] ({len(members)} files)")
        for f in members:
            print(f"    - {rel(f.path)}")
    print(f"  stats: {stats_a}")

    # Pipeline B: size only -> find_duplicates
    by_size_b = group_all_by_size(entries)
    groups_b, stats_b = find_duplicates(by_size_b)

    print("\n=== Pipeline B: size only -> hash ===")
    print(f"Groups: {len(groups_b)}")
    for h, members in groups_b.items():
        print(f"  [{h[:12]}] ({len(members)} files)")
        for f in members:
            print(f"    - {rel(f.path)}")
    print(f"  stats: {stats_b}")

    assert len(groups_a) == 2, f"Pipeline A: expected 2 groups, got {len(groups_a)}"
    assert stats_a["full_hashed"] == 4, f"Pipeline A: expected full_hashed == 4, got {stats_a['full_hashed']}"
    assert len(groups_b) == 3, f"Pipeline B: expected 3 groups, got {len(groups_b)}"
    assert stats_a["backend"] == "blake3"
    assert stats_b["backend"] == "blake3"

    # Verify Pipeline A contains the dup_a pair and the big_file pair only.
    a_paths = {rel(f.path) for members in groups_a.values() for f in members}
    assert "docs/alpha/dup_a.txt" in a_paths
    assert "docs/beta/gamma/dup_a.txt" in a_paths
    assert "docs/xi/found/big_file.bin" in a_paths
    assert "media/backup/big_file.bin" in a_paths
    assert not any("large_pair" in p for p in a_paths)
    assert not any("empty.txt" in p for p in a_paths)

    # Verify Pipeline B contains the extra report group of 4.
    b_sizes = {len(members) for members in groups_b.values()}
    assert 4 in b_sizes, f"Pipeline B: expected a group of 4, got sizes {b_sizes}"

    # Verify Pipeline B's group of 4 is exactly the 4 report variants.
    report_group = next((members for members in groups_b.values() if len(members) == 4), None)
    assert report_group is not None, "Pipeline B: expected a group of 4"
    report_names = {f.name for f in report_group}
    assert report_names == {
        "report.pdf",
        "report (1).pdf",
        "Copy of report.pdf",
        "report - Copy.pdf",
    }, f"Pipeline B: unexpected report group members: {report_names}"

    b_paths = {rel(f.path) for members in groups_b.values() for f in members}
    assert not any("large_pair" in p for p in b_paths)
    assert not any("empty.txt" in p for p in b_paths)

    # Quick check: same size, same head, same tail, different middle -> the
    # partial hashes differ, so the pair never reaches the full read.
    import tempfile as _tf
    with _tf.TemporaryDirectory() as _td:
        _n = 4 * 1024 * 1024
        _a, _b, _c = (os.path.join(_td, x) for x in ("a.bin", "b.bin", "c.bin"))
        _base = bytearray(os.urandom(_n))
        for _p, _mut in ((_a, None), (_b, None), (_c, _n // 2)):
            _d = bytearray(_base)
            if _mut is not None:
                _d[_mut] ^= 0xFF
            with open(_p, "wb") as _fh:
                _fh.write(_d)
        assert partial_hash(_a, _n) == partial_hash(_b, _n)       # identical files agree
        # a byte flipped at a sampled offset is caught by the quick check
        _off = 65536 + (_n - 3 * 65536) * 3 // (MIDDLE_SAMPLES + 1)
        _d = bytearray(_base)
        _d[_off] ^= 0xFF
        with open(_c, "wb") as _fh:
            _fh.write(_d)
        assert partial_hash(_a, _n) != partial_hash(_c, _n), "middle sample missed"
        _ents = [FileEntry(path=p, name=os.path.basename(p), size=_n, mtime=0.0) for p in (_a, _b, _c)]
        _groups, _st = find_duplicates({_n: _ents})
        assert [sorted(e.name for e in g) for g in _groups.values()] == [["a.bin", "b.bin"]], _groups
        assert _st["full_hashed"] == 2, _st                       # c.bin was never fully read

    # Overlapping size groups are refused (path_to_group would be last-wins).
    first, second = entries[0], entries[1]
    try:
        find_duplicates({1: [first, second], 2: [second, first]})
        raise AssertionError("expected ValueError for overlapping size groups")
    except ValueError as exc:
        assert "disjoint" in str(exc), exc

    # bytes_cb: byte progress per phase, monotonic, ending at exactly 100 %
    import tempfile as _tf
    with _tf.TemporaryDirectory() as _td:
        _big = os.urandom(5 * CHUNK_SIZE + 123)
        _paths = []
        for _i, _data in enumerate((_big, _big, b"x" * 300, b"x" * 300, b"y" * 300)):
            _p = os.path.join(_td, f"f{_i}")
            with open(_p, "wb") as _fh:
                _fh.write(_data)
            _paths.append(FileEntry(path=_p, name=f"f{_i}", size=len(_data), mtime=0.0))
        _seen = []
        _g, _st = find_duplicates({1: _paths[:2], 2: _paths[2:]}, bytes_cb=lambda *a: _seen.append(a))
        assert len(_g) == 2, _g
        _quick = [a for a in _seen if a[0] == QUICK_PHASE]
        _full = [a for a in _seen if a[0] == FULL_PHASE]
        assert _quick and _full and _seen.index(_full[0]) > _seen.index(_quick[-1]), "quick first"
        assert _quick[-1][1] == _quick[-1][2] and _quick[-1][3] == _quick[-1][4] == 5, _quick[-1]
        assert _full[-1] == (FULL_PHASE, 2 * len(_big) + 600, 2 * len(_big) + 600, 4, 4), _full[-1]
        _vals = [a[1] for a in _full]
        assert _vals == sorted(_vals) and all(a[1] <= a[2] for a in _seen), "bytes never go back or past 100 %"
        # a file deleted between the quick check and the full read: still ends at 100 %
        _victim = _paths[3].path
        _real_full = full_hash

        def _vanishing(path, on_chunk=None):
            if path == _victim and os.path.exists(_victim):
                os.remove(_victim)
            return _real_full(path, on_chunk)

        globals()["full_hash"] = _vanishing
        try:
            _seen.clear()
            find_duplicates({3: [_paths[2], _paths[3]]}, bytes_cb=lambda *a: _seen.append(a))
        finally:
            globals()["full_hash"] = _real_full
        assert _seen[-1][0] == FULL_PHASE and _seen[-1][1] == _seen[-1][2], _seen[-1]
    print("bytes progress OK")

    print("\nALL SELF-TESTS PASSED")
