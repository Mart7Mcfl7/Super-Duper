"""CSV export for the duplicate file finder.

Standard library only. No Qt imports.
"""

from __future__ import annotations

import csv
import os
import stat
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


# --- CSV import -------------------------------------------------------------

REQUIRED_COLUMNS = ("group", "name", "folder")


def _cell_candidates(text: str) -> list[str]:
    """What a cell may have been before _safe_cell: "'=x" was "=x" or "'=x".

    The quote _safe_cell adds is ambiguous on its own (a file may really be
    called "'=x"), so both readings are returned and the disk decides.
    """
    if text.startswith("'") and text[1:].startswith(_FORMULA_PREFIXES):
        return [text[1:], text]
    return [text]


def _parse_int(text) -> int | None:
    """An integer cell, tolerating spreadsheet edits ("1786866260.0")."""
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        try:
            value = float(str(text).strip())
        except (TypeError, ValueError):
            return None
        return int(value) if value.is_integer() else None


def _read_rows(path: str) -> list[dict]:
    """Read the CSV as dicts; tolerate a spreadsheet's re-save (encoding, ; or tab)."""
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            text = f.read()
    except UnicodeDecodeError:
        with open(path, "r", encoding="latin-1", newline="") as f:
            text = f.read()
    first = text.split("\n", 1)[0]
    delimiter = max((",", ";", "\t"), key=first.count)
    reader = csv.DictReader(text.splitlines(), delimiter=delimiter)
    header = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        raise ValueError(
            "This does not look like a Super Duper CSV export: no "
            + ", ".join(f'"{c}"' for c in missing) + " column."
        )
    reader.fieldnames = header
    return [{k: (v if isinstance(v, str) else "") for k, v in row.items() if k}
            for row in reader]


def _find_on_disk(row: dict):
    """(path, stat) of the regular file a row names, or (best guess, None)."""
    guesses = []
    if row.get("full_path"):
        guesses += _cell_candidates(row["full_path"])
    for folder in _cell_candidates(row.get("folder", "")):
        for name in _cell_candidates(row.get("name", "")):
            if folder and name:
                guesses.append(os.path.join(folder, name))
    seen = set()
    for guess in guesses:
        if guess in seen:
            continue
        seen.add(guess)
        try:
            st = os.lstat(guess)
        except (OSError, ValueError):
            continue
        if stat.S_ISREG(st.st_mode):
            return guess, st
    return (guesses[0] if guesses else ""), None


def import_csv(path: str, progress_cb=None, cancel_flag=None):
    """Read an exported CSV back as candidate groups, checked against the disk.

    The CSV is a list of things to check, never proof: every row is looked up
    on disk and its size and modified time are taken from the DISK, not the
    CSV (the CSV keeps whole seconds only; the Trash safety check compares
    exact times). Rows whose file is gone (or is no longer a regular file)
    are dropped, and so are rows whose CSV size no longer matches the disk.
    Inside a group, files are regrouped by their size on disk; only groups
    that still have 2+ files are returned. Nothing here says the files are
    identical: the caller must show them as NOT verified.

    Returns (groups, report). groups use the display shape {"title", "size",
    "files": [{"name", "size", "folder", "mtime"}]}, sorted by size
    descending. report = {"rows", "files", "missing": [paths],
    "changed": [paths], "bad_rows": int, "dropped_groups": int,
    "cancelled": bool}. Raises ValueError if the file is not an export, and
    lets OSError from reading the CSV propagate.
    """
    rows = _read_rows(path)
    report = {"rows": len(rows), "files": 0, "missing": [], "changed": [],
              "bad_rows": 0, "dropped_groups": 0, "cancelled": False}
    by_group: dict[str, dict[str, dict]] = {}
    total = len(rows)
    for done, row in enumerate(rows, start=1):
        if cancel_flag is not None and cancel_flag.is_set():
            report["cancelled"] = True
            break
        key = (row.get("group") or "").strip()
        if not key or not row.get("name") or not row.get("folder"):
            report["bad_rows"] += 1
            continue
        found, st = _find_on_disk(row)
        if progress_cb is not None:
            progress_cb(done, total, found)
        if st is None:
            report["missing"].append(found)
            continue
        expected = _parse_int(row.get("size_bytes"))
        if expected is not None and expected != st.st_size:
            report["changed"].append(found)
            continue
        files = by_group.setdefault(key, {})
        files[os.path.realpath(found)] = {
            "name": os.path.basename(found),
            "size": st.st_size,
            "folder": os.path.dirname(found),
            "mtime": st.st_mtime,
        }
    groups = []
    for key, files in by_group.items():
        by_size: dict[int, list[dict]] = {}
        for f in files.values():
            by_size.setdefault(f["size"], []).append(f)
        kept = False
        for size, members in by_size.items():
            if len(members) >= 2:
                groups.append({"title": members[0]["name"], "size": size, "files": members})
                kept = True
        if not kept:
            report["dropped_groups"] += 1
    groups.sort(key=lambda g: g["size"], reverse=True)
    report["files"] = sum(len(g["files"]) for g in groups)
    return groups, report


def common_root(groups) -> list[str]:
    """The deepest folder holding every file: the "scan root" of an import."""
    folders = {f["folder"] for g in groups for f in g.get("files") or []}
    if not folders:
        return []
    try:
        return [os.path.commonpath(sorted(folders))]
    except ValueError:      # different drives (Windows): no common folder
        return sorted({os.path.splitdrive(f)[0] + os.sep for f in folders})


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
    # --- import_csv: round trip, checked against the disk ---
    import threading
    with tempfile.TemporaryDirectory() as tmpdir:
        def mk(rel, data, mtime=1700000000.5):
            full = os.path.join(tmpdir, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(data)
            os.utime(full, (mtime, mtime))
            return full
        a1 = mk("A/x.stl", b"same" * 10)
        a2 = mk("B/_to sort/y.stl", b"same" * 10, 1700000123.25)
        a3 = mk("C/gone.stl", b"same" * 10)
        b1 = mk("A/=sum.txt", b"bb")                 # exported as "'=sum.txt"
        b2 = mk("B/'=quoted.txt", b"bb")              # really starts with a quote
        c1 = mk("A/c.txt", b"cccc")
        c2 = mk("B/c.txt", b"cccc")
        d1 = mk("A/d.txt", b"dd")                     # will change size
        d2 = mk("B/d.txt", b"dd")
        gs = []
        for title, paths in (("a", [a1, a2, a3]), ("b", [b1, b2]), ("c", [c1, c2]),
                             ("d", [d1, d2])):
            files = [{"name": os.path.basename(p_), "folder": os.path.dirname(p_),
                      "size": os.path.getsize(p_), "mtime": os.path.getmtime(p_)}
                     for p_ in paths]
            gs.append({"title": title, "size": files[0]["size"], "files": files})
        csv_path = os.path.join(tmpdir, "out.csv")
        export_csv(gs, csv_path)
        os.remove(a3)
        with open(d1, "ab") as fh:
            fh.write(b"more")
        seen = []
        groups, rep = import_csv(csv_path, progress_cb=lambda d, t, p_: seen.append((d, t)))
        assert rep["rows"] == 9 and rep["missing"] == [a3] and rep["changed"] == [d1], rep
        assert rep["dropped_groups"] == 1 and rep["bad_rows"] == 0 and not rep["cancelled"]
        assert seen and seen[-1] == (9, 9), seen
        got = {g["title"]: sorted(os.path.join(f["folder"], f["name"]) for f in g["files"]) for g in groups}
        assert got == {"x.stl": sorted([a1, a2]), "=sum.txt": sorted([b1, b2]),
                       "c.txt": sorted([c1, c2])}, got
        assert rep["files"] == 6
        assert [g["size"] for g in groups] == [40, 4, 2], "sorted by size, largest first"
        # times come from the disk, exactly (the CSV only has whole seconds)
        mt = {os.path.join(f["folder"], f["name"]): f["mtime"] for g in groups for f in g["files"]}
        assert mt[a2] == os.stat(a2).st_mtime and mt[a2] % 1 == 0.25, mt[a2]
        assert common_root(groups) == [tmpdir]
        assert common_root([]) == []

        # a spreadsheet re-save: semicolons, no BOM, sizes as "40.0", a row deleted,
        # the same file listed twice, and a row with no group
        lines = ["Group;Name;Folder;Size_Bytes"]
        lines += [f"1;{os.path.basename(p_)};{os.path.dirname(p_)};{os.path.getsize(p_)}.0"
                  for p_ in (c1, c2, c2)]
        lines += [f";stray.txt;{tmpdir};1"]
        with open(csv_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        groups, rep = import_csv(csv_path)
        assert [len(g["files"]) for g in groups] == [2] and rep["bad_rows"] == 1, (groups, rep)

        # cancelled: no groups, flagged
        stop = threading.Event()
        stop.set()
        groups, rep = import_csv(csv_path, cancel_flag=stop)
        assert rep["cancelled"] and groups == []

        # not an export at all
        with open(csv_path, "w", encoding="utf-8") as fh:
            fh.write("date,amount\n2026-01-01,5\n")
        try:
            import_csv(csv_path)
            raise AssertionError("a foreign CSV must be refused")
        except ValueError as exc:
            assert "group" in str(exc)
    print("EXPORT SELFTEST OK")
