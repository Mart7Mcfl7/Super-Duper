#!/usr/bin/env python3
"""
make_test_data.py - build a folder tree with known duplicates for testing.

Usage:
    python make_test_data.py ./testdata   (no argument: run the self-test)

Creates:
  - Exact duplicates: same name, same content, different folders
  - Same name, different content and different size
  - Same name, same size, different content (differs only after the first 100 KB)
  - Name variants with identical content ("report.pdf", "report (1).pdf", ...)
  - Unique files that match nothing
  - A pair of large (6 MB) identical files
  - A pair of empty (0 byte) files

Then prints what each stage of the duplicate finder SHOULD detect.
"""

from __future__ import annotations

import hashlib
import random
import sys
from collections import defaultdict
from pathlib import Path

KB = 1024
MB = 1024 * 1024


def deterministic_bytes(seed: int, size: int) -> bytes:
    """Return `size` bytes of repeatable pseudo-random content."""
    return random.Random(seed).randbytes(size)


def build_specs() -> list[tuple[str, bytes]]:
    """List of (relative path, content) for every test file."""
    specs: list[tuple[str, bytes]] = []

    # 1. Exact duplicates: same name, same content, different folders
    dup = deterministic_bytes(11, 50 * KB)
    specs.append(("docs/alpha/dup_a.txt", dup))
    specs.append(("docs/beta/gamma/dup_a.txt", dup))

    # 2. Same name, different content AND different size
    specs.append(("docs/delta/epsilon/same_name_diff.bin", deterministic_bytes(21, 12 * KB)))
    specs.append(("docs/delta/zeta/same_name_diff.bin", deterministic_bytes(22, 20 * KB)))

    # 3. Same name, same size (150 KB), identical first 100 KB, different tail
    base = deterministic_bytes(31, 100 * KB)
    specs.append(("media/eta/large_pair.bin", base + deterministic_bytes(32, 50 * KB)))
    specs.append(("media/theta/iota/large_pair.bin", base + deterministic_bytes(33, 50 * KB)))

    # 4. Name variants, identical content
    report = deterministic_bytes(41, 80 * KB)
    specs.append(("reports/kappa/report.pdf", report))
    specs.append(("reports/lambda/report (1).pdf", report))
    specs.append(("reports/mu/nu/report - Copy.pdf", report))
    specs.append(("reports/Copy of report.pdf", report))

    # 5. Unique files (one 4 levels deep)
    specs.append(("docs/xi/found/unique_one.dat", deterministic_bytes(51, 30 * KB)))
    specs.append(("docs/xi/found/unique_two.dat", deterministic_bytes(52, 40 * KB)))
    specs.append(("docs/xi/found/deep4/deep_unique.txt", deterministic_bytes(54, 10 * KB)))

    # 6. Large identical pair (> 5 MB) - tests chunked hashing
    big = deterministic_bytes(53, 6 * MB)
    specs.append(("docs/xi/found/big_file.bin", big))
    specs.append(("media/backup/big_file.bin", big))

    # 7. Empty pair
    specs.append(("docs/alpha/empty.txt", b""))
    specs.append(("media/eta/empty.txt", b""))

    return specs


def write_tree(target) -> list[tuple[str, bytes]]:
    """Write every test file under `target` (also used by the GUI self-test). Returns the specs."""
    specs = build_specs()
    for rel, content in specs:
        path = Path(target) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return specs


def print_groups(title: str, groups: dict, note: str = "") -> None:
    print(f"\n=== {title} ===")
    if note:
        print(f"    ({note})")
    found = {k: v for k, v in groups.items() if len(v) > 1}
    if not found:
        print("    (none)")
    for key, paths in sorted(found.items(), key=lambda kv: str(kv[0])):
        print(f"  {key}")
        for p in sorted(paths):
            print(f"      {p}")


def selftest() -> int:
    """No-argument mode: build the tree in a temp folder and verify it."""
    import tempfile

    specs = build_specs()
    rels = [rel for rel, _ in specs]
    assert len(rels) == len(set(rels)), "every relative path must be unique"
    # deterministic content: the same seed gives the same bytes, so the
    # test data is reproducible across runs.
    assert deterministic_bytes(11, 64) == deterministic_bytes(11, 64)
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "data"
        written = write_tree(target)
        assert written == specs
        for rel, content in specs:
            path = target / rel
            assert path.is_file(), rel
            assert path.read_bytes() == content, rel
    print("MAKE_TEST_DATA SELFTEST OK")
    return 0


def main() -> int:
    if len(sys.argv) > 2:
        print("Usage: python make_test_data.py <target_folder>")
        return 1
    if len(sys.argv) == 1:
        return selftest()

    target = Path(sys.argv[1]).resolve()
    if target.exists() and any(target.iterdir()):
        print(f"Refusing to run: {target} already exists and is not empty.")
        return 1

    specs = write_tree(target)

    total = sum(len(c) for _, c in specs)
    print(f"Created {len(specs)} files ({total / MB:.1f} MB) in {target}")

    # Expected results, worked out from the data itself
    by_name: dict = defaultdict(list)
    by_name_size: dict = defaultdict(list)
    by_hash: dict = defaultdict(list)
    for rel, content in specs:
        name = Path(rel).name
        by_name[name].append(rel)
        by_name_size[(name, len(content))].append(rel)
        by_hash[hashlib.sha256(content).hexdigest()[:12]].append(rel)

    print_groups("Stage A - exact name matches", by_name,
                 "expect 5 groups: dup_a, same_name_diff, large_pair, big_file, empty")
    print_groups("Stage B - exact name + same size", by_name_size,
                 "same_name_diff should DROP OUT here (sizes differ)")
    print_groups("Stage C - identical content (hash), any name", by_hash,
                 "large_pair should DROP OUT here; the 4 report variants should appear")

    print("\n=== Similar-name matching (normalised) should also group ===")
    print("  report.pdf, report (1).pdf, report - Copy.pdf, Copy of report.pdf")
    print("\nNotes:")
    print("  - large_pair.bin: same name + size, differs only after 100 KB.")
    print("    A hash of only the first 64 KB would wrongly call it a duplicate.")
    print("  - empty.txt: 0-byte pair. Groups everywhere unless empty files are skipped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
