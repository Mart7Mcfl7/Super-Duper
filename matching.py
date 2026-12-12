"""Name-based grouping and size filtering for the duplicate file finder.

Standard library only. No GUI code.
"""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path

from scanner import FileEntry, scan


def group_by_exact_name(
    files: list[FileEntry], case_sensitive: bool = False
) -> dict[str, list[FileEntry]]:
    """Group files by exact filename. Only groups with 2+ files are returned."""
    groups: dict[str, list[FileEntry]] = {}
    for f in files:
        key = f.name if case_sensitive else f.name.lower()
        groups.setdefault(key, []).append(f)
    return {k: v for k, v in groups.items() if len(v) >= 2}


_RULES = [
    r"^copy\s*\(\d+\)\s+of\s+",               # "copy (2) of report"
    r"^copy\s+of\s+",                          # "copy of report"
    r"\s*-\s*copy(\s*\(\d+\))?$",              # "report - copy", "report - copy (2)"
    r"\s*\(\d+\)$",                            # "report (1)"
    r"[\s_-]copy(\s*\(\d+\)|\s+\d+)?$",        # "report copy", "notes_copy", "report copy 2"
]


def normalize_name(name: str, ignore_extension: bool = False) -> str:
    """Normalize a filename for similarity comparison.
    Lowercases and strips copy markers from the stem one rule at a time,
    restarting after each change, so stacked markers are fully removed.
    Ordinary numbers ("photo1") and words containing "copy" ("photocopy") are kept.
    """
    n = name.strip().lower()
    p = Path(n)
    stem, ext = p.stem, p.suffix
    if ignore_extension:
        ext = ""
    changed = True
    while changed:
        changed = False
        stem = stem.strip()
        for pattern in _RULES:
            new = re.sub(pattern, "", stem)
            if new != stem:
                stem = new
                changed = True
                break
    stem = re.sub(r"\s+", " ", stem).strip()
    return stem + ext


def group_by_similar_name(
    files: list[FileEntry], ignore_extension: bool = False
) -> dict[str, list[FileEntry]]:
    """Group files by normalized name. Only groups with 2+ files are returned."""
    groups: dict[str, list[FileEntry]] = {}
    for f in files:
        key = normalize_name(f.name, ignore_extension=ignore_extension)
        groups.setdefault(key, []).append(f)
    return {k: v for k, v in groups.items() if len(v) >= 2}


def filter_by_size(
    groups: dict[str, list[FileEntry]], include_empty: bool = False
) -> dict[tuple[str, int], list[FileEntry]]:
    """Split each name group into sub-groups of identical size.

    Returns {(group_key, size): [FileEntry, ...]} for sub-groups with 2+ files.
    0-byte files are skipped unless include_empty is True.
    """
    result: dict[tuple[str, int], list[FileEntry]] = {}
    for key, entries in groups.items():
        buckets: dict[int, list[FileEntry]] = {}
        for f in entries:
            if f.size == 0 and not include_empty:
                continue
            buckets.setdefault(f.size, []).append(f)
        for size, bucket in buckets.items():
            if len(bucket) >= 2:
                result[(key, size)] = bucket
    return result


def _self_test() -> None:
    """Run assert checks on all four public functions. Raises AssertionError on failure.

    The data is built in memory (FileEntry is a plain dataclass), so the
    self-test needs no folder on disk - `python matching.py` works with no
    arguments.
    """
    # --- normalize_name ---
    assert normalize_name("report (1).pdf") == "report.pdf"
    assert normalize_name("report (2).pdf") == "report.pdf"
    assert normalize_name("Copy of report.pdf") == "report.pdf"
    assert normalize_name("copy of report.pdf") == "report.pdf"
    assert normalize_name("report - Copy (2).pdf") == "report.pdf"
    assert normalize_name("report - Copy.pdf") == "report.pdf"
    assert normalize_name("photo1.jpg") == "photo1.jpg"
    assert normalize_name("photo2.jpg") == "photo2.jpg"
    assert normalize_name("photo1.jpg") != normalize_name("photo2.jpg")
    assert normalize_name("My File.TXT") == "my file.txt"
    assert normalize_name("notes_copy.txt") == "notes.txt"
    assert normalize_name("notes copy.txt") == "notes.txt"
    assert normalize_name("report.pdf") == "report.pdf"
    assert normalize_name("my  file.txt") == "my file.txt"
    assert normalize_name("report (10).pdf") == "report.pdf"
    assert normalize_name("file - copy (3).txt") == "file.txt"
    assert normalize_name("report (1).pdf", ignore_extension=True) == "report"
    assert normalize_name("My File.TXT", ignore_extension=True) == "my file"
    assert normalize_name("  padded  name.txt  ") == "padded name.txt"
    assert normalize_name("report - Copy - Copy.pdf") == "report.pdf"
    assert normalize_name("Copy of Copy of report.pdf") == "report.pdf"
    assert normalize_name("report (1) (2).pdf") == "report.pdf"
    assert normalize_name("Copy (2) of report.pdf") == "report.pdf"
    assert normalize_name("report copy 2.pdf") == "report.pdf"
    assert normalize_name("photocopy 2.jpg") == "photocopy 2.jpg"
    assert normalize_name("photocopy (2).jpg") == "photocopy.jpg"
    assert normalize_name("photocopy.txt") == "photocopy.txt"

    # --- group_by_exact_name ---
    def fe(name: str, size: int) -> FileEntry:
        return FileEntry(path=f"/somewhere/{name}", name=name, size=size, mtime=0.0)

    files = [fe("Report.pdf", 10), fe("report.pdf", 10), fe("report.pdf", 20), fe("solo.txt", 5)]
    groups = group_by_exact_name(files)
    assert set(groups) == {"report.pdf"}, groups          # case-insensitive key, 2+ only
    assert len(groups["report.pdf"]) == 3
    cs = group_by_exact_name(files, case_sensitive=True)
    assert set(cs) == {"report.pdf"}, cs                  # "Report.pdf" alone is not a group
    assert len(cs["report.pdf"]) == 2
    assert group_by_exact_name([fe("lonely.txt", 1)]) == {}

    # --- group_by_similar_name ---
    files = [fe("report.pdf", 10), fe("report (1).pdf", 10), fe("Copy of report.pdf", 10),
             fe("photo1.jpg", 3), fe("photo2.jpg", 3)]
    groups = group_by_similar_name(files)
    assert set(groups) == {"report.pdf"}, groups          # copy markers collapse, numbers stay
    assert len(groups["report.pdf"]) == 3
    ie = group_by_similar_name(files, ignore_extension=True)
    assert set(ie) == {"report"}, ie
    assert len(ie["report"]) == 3

    # --- filter_by_size (incl. the zero-byte-skip rule) ---
    groups = {"report.pdf": [fe("report.pdf", 10), fe("report (1).pdf", 10),
                             fe("report copy.pdf", 20), fe("empty.pdf", 0), fe("empty (1).pdf", 0)]}
    by_size = filter_by_size(groups)
    # the zero-byte pair is skipped, the lone 20-byte file has no partner -> one group only
    assert set(by_size) == {("report.pdf", 10)}, by_size
    assert len(by_size[("report.pdf", 10)]) == 2
    by_size = filter_by_size(groups, include_empty=True)
    assert set(by_size) == {("report.pdf", 10), ("report.pdf", 0)}, by_size
    assert len(by_size[("report.pdf", 0)]) == 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Group duplicate files by name/size.")
    parser.add_argument("folder", nargs="?", default=None,
                        help="Folder to scan (omit to run the self-test only)")
    parser.add_argument(
        "--exclude",
        nargs="*",
        default=[],
        help="Directory names to exclude (basename match)",
    )
    args = parser.parse_args()

    _self_test()
    print("matching self-test OK")
    if args.folder is None:
        raise SystemExit(0)

    entries, skipped = scan([args.folder], set(args.exclude))
    root = os.path.abspath(args.folder)

    def rel(path: str) -> str:
        return os.path.relpath(path, root)

    def print_groups(title: str, groups: dict) -> None:
        print(f"\n=== {title} ===")
        if not groups:
            print("(none)")
            return
        for key, members in groups.items():
            print(f"{key}  ({len(members)} files)")
            for f in members:
                print(f"  - {rel(f.path)}  ({f.size} bytes)")

    exact = group_by_exact_name(entries)
    similar = group_by_similar_name(entries)
    by_size = filter_by_size(exact)

    print(f"Scanned {len(entries)} files ({skipped} skipped)")
    print_groups("Exact-name groups", exact)
    print_groups("Similar-name groups", similar)
    print_groups("Size-filtered (from exact-name groups)", by_size)
