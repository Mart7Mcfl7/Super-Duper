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

from scanner import FileEntry, scan
from matching import group_by_exact_name, filter_by_size

HASH_BACKEND = "blake3"
CHUNK_SIZE = 1024 * 1024  # 1 MiB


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
            f.seek(size - sample)
            tail = f.read(sample)
            h.update(tail)
    return h.hexdigest()


def full_hash(path: str) -> str:
    """Hash the entire file in 1 MiB chunks. Returns the hex digest."""
    h = blake3.blake3()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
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
    """Run hash_fn, returning None on OSError/PermissionError."""
    try:
        return hash_fn(entry)
    except (OSError, PermissionError):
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
) -> tuple[list[tuple[FileEntry, str]], int]:
    """Hash entries in parallel; return (results, done).

    results is a list of (FileEntry, hexdigest) for successful hashes.
    done is the number of files processed (hashed or errored) in this call.
    Progress callbacks fire from the main thread as futures complete.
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
            done_futs, _ = wait(list(futures), return_when=FIRST_COMPLETED)
            for fut in done_futs:
                entry = futures.pop(fut)
                try:
                    h = fut.result()
                except Exception:
                    h = None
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
) -> tuple[dict[str, list[FileEntry]], dict]:
    """Find exact duplicate files within size-grouped batches.

    Each value in size_groups is a list of FileEntry that already share a size
    (accepts both {(name, size): [...]} and {size: [...]} shapes).
    Hard-link duplicates are removed before hashing. Files are partial-hashed
    first; sub-groups with fewer than 2 files are dropped, then survivors are
    full-hashed. Returns (groups keyed by full hash hexdigest, stats).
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
            flat.append(entry)
            path_to_group[entry.path] = group_index
    total_partial = len(flat)
    survivors: list[FileEntry] = []
    results, _ = _parallel_hash(
        flat,
        lambda e: partial_hash(e.path, e.size),
        workers,
        cancel_flag,
        stats,
        progress_cb,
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
    full_results, _ = _parallel_hash(
        survivors,
        lambda e: full_hash(e.path),
        workers,
        cancel_flag,
        stats,
        progress_cb,
        total_full,
        "full_hashed",
    )
    by_full: dict[str, list[FileEntry]] = {}
    for entry, h in full_results:
        by_full.setdefault(h, []).append(entry)
    groups = {h: members for h, members in by_full.items() if len(members) >= 2}

    return groups, stats


if __name__ == "__main__":
    testdata = Path(__file__).parent / "testdata"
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

    print("\nALL SELF-TESTS PASSED")
