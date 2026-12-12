"""CSV export for the duplicate file finder.

Standard library only. No Qt imports.
"""

from __future__ import annotations

import csv
import os
import tempfile
from datetime import datetime


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe_cell(text: str) -> str:
    """Neutralise spreadsheet formula injection.

    A text cell starting with = + - @ (or tab/CR) can be run as a formula
    when the CSV is opened in Excel/LibreOffice. File names are untrusted,
    so such cells get a leading single quote.
    """
    if text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text


def _format_mtime(mtime: float) -> str:
    """Local time "YYYY-MM-DD HH:MM:SS" for the CSV's modified column.

    datetime.fromtimestamp raises ValueError for out-of-range timestamps
    (before year 1 or after year 9999 — exotic mtimes from odd filesystems
    do occur). The docstring of export_csv promises only OSError, so an
    out-of-range value is clamped to the datetime range instead of failing
    the whole export over one row.
    """
    try:
        dt = datetime.fromtimestamp(mtime)
    except (ValueError, OverflowError, OSError):
        dt = datetime.min if mtime < 0 else datetime.max
    return dt.isoformat(sep=" ", timespec="seconds")   # always a 4-digit year


def export_csv(groups: list[dict], path: str) -> int:
    """Write duplicate groups to a CSV file.

    groups use the display shape {"title", "size", "files": [{"name", "size",
    "folder", "mtime"}]}. One row per file; group is the 1-based group number;
    full_path = os.path.join(folder, name); modified is local time
    "YYYY-MM-DD HH:MM:SS" (an out-of-range mtime is clamped to the datetime
    range, see _format_mtime). The file is written to a temp file next to
    `path` and renamed into place, so a failed write never leaves a
    half-written CSV behind. Returns the number of file rows written.
    Lets OSError from the write propagate.
    """
    rows = 0
    parent = os.path.dirname(os.path.abspath(path))
    fd, tmp_name = tempfile.mkstemp(dir=parent, prefix=".export-", suffix=".csv")
    try:
        # mkstemp creates the temp file 0600; give it the usual umask
        # permissions so the export is not more private than every other
        # file the app writes.
        umask = os.umask(0)
        os.umask(umask)
        os.chmod(tmp_name, 0o666 & ~umask)
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                "group",
                "group_size_bytes",
                "name",
                "size_bytes",
                "folder",
                "full_path",
                "modified",
            ])
            for i, group in enumerate(groups, start=1):
                for file_ in group.get("files", []):
                    full_path = os.path.join(file_["folder"], file_["name"])
                    writer.writerow([
                        i,
                        group["size"],
                        _safe_cell(file_["name"]),
                        file_["size"],
                        _safe_cell(file_["folder"]),
                        _safe_cell(full_path),
                        _format_mtime(file_["mtime"]),
                    ])
                    rows += 1
        os.replace(tmp_name, path)  # atomic: the old file stays until this line
    except BaseException:
        # A failed write leaves no half-file at `path` and no temp behind.
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise
    return rows


if __name__ == "__main__":
    tricky_name = 'weird, "quoted".txt'
    nonascii_name = "résumé.txt"
    groups = [
        {
            "title": "group one",
            "size": 123,
            "files": [
                {"name": tricky_name, "size": 123, "folder": "/tmp/a", "mtime": 1700000000.0},
            ],
        },
        {
            "title": "group two",
            "size": 456,
            "files": [
                {"name": nonascii_name, "size": 456, "folder": "/tmp/b", "mtime": 1700000001.0},
            ],
        },
    ]
    with tempfile.TemporaryDirectory() as tmpdir:
        path = os.path.join(tmpdir, "export_selftest.csv")
        n = export_csv(groups, path)
        assert n == 2, f"expected 2 rows, got {n}"
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        assert rows[0] == [
            "group", "group_size_bytes", "name", "size_bytes",
            "folder", "full_path", "modified",
        ], f"unexpected header: {rows[0]}"
        assert len(rows) == 3, f"expected header + 2 rows, got {len(rows)}"
        assert rows[1][0] == "1", f"unexpected group number: {rows[1][0]}"
        assert rows[1][2] == tricky_name, f"tricky name did not round-trip: {rows[1][2]!r}"
        assert rows[2][0] == "2", f"unexpected group number: {rows[2][0]}"
        assert rows[2][2] == nonascii_name, f"non-ASCII name did not round-trip: {rows[2][2]!r}"
        assert rows[2][5] == os.path.join("/tmp/b", nonascii_name)
        assert n == len(rows) - 1, f"return value {n} != data rows {len(rows) - 1}"

        # Formula injection: dangerous leading characters get a quote prefix.
        evil = [
            {
                "title": "evil",
                "size": 1,
                "files": [
                    {"name": name, "size": 1, "folder": "/tmp/c", "mtime": 1700000002.0}
                    for name in ("=cmd|x.txt", "+1.txt", "-2.txt", "@sum.txt", "safe.txt")
                ],
            }
        ]
        export_csv(evil, path)
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            names = [r[2] for r in list(csv.reader(f))[1:]]
        assert names == ["'=cmd|x.txt", "'+1.txt", "'-2.txt", "'@sum.txt", "safe.txt"], names

        # A failed write is atomic: the previous file survives untouched and
        # no temp file is left behind.
        before = open(path, "r", encoding="utf-8-sig", newline="").read()
        broken = [
            {
                "title": "broken",
                "size": 1,
                "files": [{"name": "n.txt", "folder": "/tmp/c"}],  # no size/mtime
            }
        ]
        try:
            export_csv(broken, path)
            raise AssertionError("expected the incomplete row to raise")
        except KeyError:
            pass
        assert open(path, "r", encoding="utf-8-sig", newline="").read() == before
        assert not [n for n in os.listdir(tmpdir) if n.startswith(".export-")], os.listdir(tmpdir)

        # An out-of-range mtime is clamped instead of raising ValueError.
        far = [
            {
                "title": "far",
                "size": 1,
                "files": [
                    {"name": "old.txt", "size": 1, "folder": "/tmp", "mtime": -1e12},
                    {"name": "future.txt", "size": 1, "folder": "/tmp", "mtime": 1e12},
                ],
            }
        ]
        export_csv(far, path)
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))[1:]
        assert rows[0][6] == "0001-01-01 00:00:00", rows[0][6]
        assert rows[1][6] == "9999-12-31 23:59:59", rows[1][6]
    print("EXPORT SELFTEST OK")
