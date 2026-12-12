"""Shared helpers used by several modules.

Stdlib only (numpy is imported lazily inside popcount), so the GUI, the
dialogs and the matchers can all import it cheaply. One copy of the size
formatting and the worker-count rule keeps them from drifting apart - they
had four copies of each before.
"""
from __future__ import annotations

import os


def format_size(n: int) -> str:
    """Format a byte count: "0 B", "1.5 KB", "6.0 MB", "2.3 GB"."""
    if n < 1024:
        return f"{n} B"
    units = ["KB", "MB", "GB", "TB"]
    u = -1
    v = float(n)
    while v >= 1024 and u < len(units) - 1:
        v /= 1024.0
        u += 1
    return f"{v:.1f} {units[u]}"


def format_size_exact(n: int) -> str:
    """The readable size plus the exact count: "1.5 MB (1,572,864 bytes)"."""
    if n < 1024:
        return f"{n} B"
    value, unit = float(n), "B"
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024.0
        if value < 1024:
            break
    return f"{value:.1f} {unit} ({n:,} bytes)"


def default_workers(cap: int = 12) -> int:
    """Worker processes for the ProcessPoolExecutor-based matchers.

    models.py passes cap=4 because big meshes are memory hungry.
    """
    return min(max((os.cpu_count() or 2) // 2, 2), cap)


def popcount(a):
    """Hamming weight of every element of an unsigned-integer ndarray."""
    import numpy as np

    if hasattr(np, "bitwise_count"):
        return np.bitwise_count(a).astype(np.int16)
    table = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)
    return table[a.view(np.uint8).reshape(a.shape + (8,))].sum(axis=-1).astype(np.int16)


if __name__ == "__main__":
    # Self-test.
    assert format_size(0) == "0 B"
    assert format_size(512) == "512 B"
    assert format_size(1536) == "1.5 KB"
    assert format_size(6_291_456) == "6.0 MB"
    assert format_size(2_465_739_571) == "2.3 GB"
    assert format_size_exact(1_572_864) == "1.5 MB (1,572,864 bytes)"
    assert 2 <= default_workers() <= 12
    assert default_workers(cap=4) <= 4
    try:
        import numpy as np
        a = np.array([0b1011, 0b11111111], dtype=np.uint8)
        assert list(popcount(a)) == [3, 8]
    except ImportError:
        pass
    print("util OK")