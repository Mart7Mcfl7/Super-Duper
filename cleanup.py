"""Trash-related helpers for the duplicate file finder.

Standard library only. No Qt imports.

Files are only ever moved to the system Trash (never permanently deleted)
so the user can restore them. This module is the single place that knows
how to build and execute a trash plan.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import sys
import tempfile
import threading
from datetime import datetime

import folder_rules
from scanner import PROJECT_MARKERS  # used by Protection._has_marker below


# Files with these endings are databases or database side files (SQLite
# write-ahead logs, journals...). Programs open them by name and "identical"
# ones are common (e.g. empty -wal files), so they are never trashable.
PROTECTED_SUFFIXES = (
    ".sqlite", ".sqlite3", ".db", ".db3", "-wal", "-shm", "-journal",
)


def _system_dirs():
    """Folders that hold the operating system / installed programs."""
    if sys.platform.startswith("linux"):
        return ["/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32",
                "/etc", "/boot", "/opt", "/var", "/sys", "/proc", "/dev",
                "/run", "/snap"]
    if sys.platform == "darwin":
        return ["/System", "/Library", "/Applications", "/usr", "/bin",
                "/sbin", "/etc", "/private/etc"]
    dirs = []
    for var in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        value = os.environ.get(var)
        if value:
            dirs.append(value)
    return dirs


def _real(path):
    return os.path.normcase(os.path.realpath(path))


# Drives the user mounted (network shares, removable media) live under /run on
# Linux, but they are the user's files, not the operating system's.
_USER_MOUNT = re.compile(r"^/run/(user/\d+/gvfs|media)(/|$)")


def _is_user_mount(path):
    return sys.platform.startswith("linux") and bool(_USER_MOUNT.match(path))


def _under(path, folder):
    """True if path is folder itself or inside it (both already normalised)."""
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


class Protection:
    """Decides which files must never be moved to the Trash.

    A file is protected when its folder is
      * a database file (see PROTECTED_SUFFIXES), or
      * on the safe list (files / folders added after a usage trace), or
      * inside an operating-system folder (/usr, /etc, /opt, /var, ...), or
      * inside one of the user's "keep" folders, or
      * inside a folder matched by a "Keep" folder rule (folder_rules), or
      * (protect_projects) inside a project folder, i.e. a folder below the
        scan roots that contains a PROJECT_MARKERS entry (.git, package.json,
        pyproject.toml ...). A scan root you chose
        yourself is never treated as a project, and neither is anything above it.

    reason(path) returns a short human-readable reason, or None if the file
    may be trashed. Results are cached per folder.
    """

    def __init__(self, keep_dirs=(), roots=(), protect_projects=True,
                 safe_files=(), safe_dirs=(), folder_rules=None):
        self.keep_dirs = [_real(d) for d in keep_dirs if d]
        # folder_rules.FolderRules (or None): Keep rules protect here, and
        # auto_select reads the "Prefer to remove" rules from this attribute.
        self.folder_rules = folder_rules
        self.safe_files = {_real(f) for f in safe_files if f}
        self.safe_dirs = [_real(d) for d in safe_dirs if d]
        self.roots = [_real(r) for r in roots if r]
        self.protect_projects = protect_projects
        self._system = [_real(d) for d in _system_dirs()]
        self._dir_reason = {}
        self._marker = {}

    def reason(self, path):
        if os.path.basename(path).lower().endswith(PROTECTED_SUFFIXES):
            return "database file"
        if self.safe_files and _real(path) in self.safe_files:
            return "on the safe list"
        parent = os.path.dirname(os.path.abspath(path))
        try:
            return self._dir_reason[parent]
        except KeyError:
            pass
        result = self._reason_for_dir(parent)
        self._dir_reason[parent] = result
        return result

    def in_keep_folder(self, path):
        """True if path is inside a keep folder or a folder kept by a rule."""
        parent = os.path.dirname(os.path.abspath(path))
        real = _real(parent)
        if any(_under(real, folder) for folder in self.keep_dirs):
            return True
        rules = self.folder_rules
        return bool(rules and rules.match_dir(parent, folder_rules.KEEP))

    def _reason_for_dir(self, parent):
        real = _real(parent)
        for folder in self._system:
            if _under(real, folder) and not _is_user_mount(real):
                return f"system folder {folder}"
        for folder in self.keep_dirs:
            if _under(real, folder):
                return f"inside kept folder {folder}"
        if self.folder_rules:
            pattern = self.folder_rules.match_dir(parent, folder_rules.KEEP)
            if pattern:
                return f'inside a folder named "{pattern}" (Keep rule)'
        for folder in self.safe_dirs:
            if _under(real, folder):
                return f"inside safe-listed folder {folder}"
        if self.protect_projects:
            project = self._project_dir(real)
            if project:
                return f"inside project folder {project}"
        return None

    def _has_marker(self, folder):
        try:
            return self._marker[folder]
        except KeyError:
            pass
        found = any(
            os.path.lexists(os.path.join(folder, m)) for m in PROJECT_MARKERS
        )
        self._marker[folder] = found
        return found

    def _project_dir(self, real):
        root = None
        for r in self.roots:
            if _under(real, r) and (root is None or len(r) > len(root)):
                root = r
        d = real
        while True:
            if d == root:
                return None
            if self._has_marker(d):
                return d
            up = os.path.dirname(d)
            if up == d:
                return None
            d = up


def auto_select(groups, keep="oldest", protection=None, rules=None):
    """Return the set of full paths to select in every group of 2+ files.

    Which file survives, per group:
      * If a copy sits in a keep folder, every protected file survives and
        ALL the unprotected copies are selected.
      * Else, if any file is protected for another reason (database file,
        system or project folder) the group is left alone: "do not touch"
        must never turn its identical siblings into deletion targets.
      * Otherwise keep="oldest" keeps the smallest mtime, "newest" the
        largest, "shortest" the shortest path. Ties are broken by path, so
        the result is deterministic. "Prefer to remove" folder rules come
        first: a copy outside such folders is always kept over one inside,
        and if every copy is inside, the rule has no effect.
    rules is a folder_rules.FolderRules; by default protection.folder_rules.
    Groups made only of empty files are never auto-selected. Raises
    ValueError for an unknown keep value.
    """
    if keep not in ("oldest", "newest", "shortest"):
        raise ValueError(f"unknown keep value: {keep!r}")
    if rules is None and protection is not None:
        rules = getattr(protection, "folder_rules", None)
    spare = rules.is_spare if rules and rules.has(folder_rules.SPARE) else (lambda _p: False)
    selected = set()
    for group in groups:
        files = group.get("files") or []
        if len(files) < 2:
            continue
        if all(f["size"] == 0 for f in files):
            continue
        entries = [(os.path.join(f["folder"], f["name"]), f) for f in files]
        if protection is not None:
            protected = {p for p, _ in entries if protection.reason(p)}
            if protected:
                if any(protection.in_keep_folder(p) for p, _ in entries):
                    selected.update(p for p, _ in entries if p not in protected)
                continue
        if keep == "oldest":
            keeper = min(entries, key=lambda e: (spare(e[0]), e[1]["mtime"], e[0]))[0]
        elif keep == "newest":
            keeper = min(entries, key=lambda e: (spare(e[0]), -e[1]["mtime"], e[0]))[0]
        else:
            keeper = min(entries, key=lambda e: (spare(e[0]), len(e[0]),
                                                 e[1]["mtime"], e[0]))[0]
        selected.update(p for p, _ in entries if p != keeper)
    return selected


def select_spares(groups, protection=None, rules=None):
    """Tick ONLY the copies inside "Prefer to remove" folders.

    Per group: when at least one copy is OUTSIDE such folders, every copy
    inside them is selected and every copy outside stays (even several of
    them - filing a file twice on purpose is the user's business, not the
    rule's). Groups where every copy (or no copy) is inside are left alone,
    as are groups with a protected copy for a reason other than a keep folder
    or Keep rule, and protected copies themselves are never selected.
    Empty files are never selected. rules defaults to protection.folder_rules.
    """
    if rules is None and protection is not None:
        rules = getattr(protection, "folder_rules", None)
    if not rules or not rules.has(folder_rules.SPARE):
        return set()
    selected = set()
    for group in groups:
        files = group.get("files") or []
        if len(files) < 2 or all(f["size"] == 0 for f in files):
            continue
        paths = [os.path.join(f["folder"], f["name"]) for f in files]
        spares = {p for p in paths if rules.is_spare(p)}
        if not spares or len(spares) == len(paths):
            continue
        if protection is not None:
            protected = {p for p in paths if protection.reason(p)}
            if protected - {p for p in protected if protection.in_keep_folder(p)}:
                continue      # "do not touch" (database, system, project) wins
            spares -= protected
        selected.update(spares)
    return selected


def plan_trash(groups, selected_paths, protection=None):
    """Build a trash plan from the given selection.

    Returns (plan, problems). plan is a list of dicts {"path", "name", "size",
    "mtime", "group_index"} for each selected path found in groups. problems is
    a list of human-readable strings: one per selected path that is not in any
    group, one per selected path that is protected (the whole plan must then
    be refused), and one per group whose files are all selected (S3 — that group is
    left out of the plan entirely). An empty plan with problems means refuse.
    """
    selected = set(selected_paths)
    problems = []

    # Only membership matters here (which selected paths exist in some
    # group); the (group index, file dict) values were never read.
    grouped_paths = set()
    for group in groups:
        for f in group.get("files") or []:
            grouped_paths.add(os.path.join(f["folder"], f["name"]))

    protected_paths = set()
    for path in sorted(selected):
        if path not in grouped_paths:
            problems.append(f"Not in any group: {path}")
        elif protection is not None:
            why = protection.reason(path)
            if why:
                problems.append(f"Protected ({why}): {path}")
                protected_paths.add(path)

    all_selected = set()
    for i, group in enumerate(groups):
        files = group.get("files") or []
        if not files:
            continue
        full = {os.path.join(f["folder"], f["name"]) for f in files}
        if full.issubset(selected):
            all_selected.add(i)
    for i in sorted(all_selected):
        title = groups[i].get("title", "")
        problems.append(
            f"Group {i + 1} ({title}): every file is selected; at least one file must be kept"
        )

    plan = []
    for i, group in enumerate(groups):
        if i in all_selected:
            continue
        for f in group.get("files") or []:
            path = os.path.join(f["folder"], f["name"])
            if path in selected and path not in protected_paths:
                plan.append(
                    {
                        "path": path,
                        "name": f["name"],
                        "size": f["size"],
                        "mtime": f["mtime"],
                        "group_index": i,
                    }
                )
    return plan, problems


def execute_trash(groups, plan, trash_fn, cancel_flag=None, progress_cb=None,
                  protection=None):
    """Execute a trash plan.

    For each plan item: apply S5 (at least one non-selected file of the group
    still exists with the recorded size), then S4 (the file exists, is a
    regular file and not a symlink, and its size and mtime still equal the
    values recorded in the group, mtime within 0.001 s), then call
    trash_fn(path) -> bool. True means moved; False or an exception means
    failed. The cancel flag is checked before every file; progress_cb is
    called after every item, best-effort: an exception from the callback is
    swallowed so the already-computed result (and the files in the Trash)
    are never lost. trash_fn may return True, or the string path the file
    now has in the Trash (needed for undo).

    Returns a dict with keys "moved" (list of paths), "skipped" (list of
    (path, reason)), "failed" (list of (path, reason)), "cancelled" (bool),
    "bytes_moved" (int) and "destinations" ({original path: trash path} for
    the moved files whose trash location is known).
    """
    moved = []
    skipped = []
    failed = []
    destinations = {}
    bytes_moved = 0
    cancelled = False
    total = len(plan)

    def _report(done: int, path: str) -> None:
        """Best-effort progress: a raising callback must not lose the result."""
        if progress_cb is not None:
            try:
                progress_cb(done, total, path)
            except Exception:
                # The files still move and the caller still gets the dict;
                # only the progress display is lost.
                pass

    selected_by_group = {}
    for item in plan:
        selected_by_group.setdefault(item["group_index"], set()).add(item["path"])

    for idx, item in enumerate(plan):
        if cancel_flag is not None and cancel_flag.is_set():
            cancelled = True
            break
        path = item["path"]
        group_index = item["group_index"]
        done = idx + 1
        group = groups[group_index] if 0 <= group_index < len(groups) else None
        if group is None:
            skipped.append((path, "group no longer exists"))
            _report(done, path)
            continue

        # Protected files are re-checked here as well (defence in depth).
        if protection is not None:
            why = protection.reason(path)
            if why:
                skipped.append((path, f"protected ({why})"))
                _report(done, path)
                continue

        # S5: at least one non-selected file of the group must still exist as
        # a regular file (not a symlink) with the recorded size AND mtime, so
        # it is still the file that was verified.
        sel_paths = selected_by_group.get(group_index, set())
        keeper_ok = False
        for f in group.get("files") or []:
            p = os.path.join(f["folder"], f["name"])
            if p in sel_paths:
                continue
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if (
                stat.S_ISREG(st.st_mode)
                and st.st_size == f["size"]
                and abs(st.st_mtime - f["mtime"]) <= 0.001
            ):
                keeper_ok = True
                break
        if not keeper_ok:
            skipped.append((path, "no non-selected file of the group remains"))
            _report(done, path)
            continue

        # S4: the file must exist, be a regular file (not a symlink), and its
        # size and mtime must still match the recorded values.
        reason = None
        try:
            if os.path.islink(path):
                reason = "is a symlink"
            else:
                st = os.stat(path)
                if not stat.S_ISREG(st.st_mode):
                    reason = "not a regular file"
                elif st.st_size != item["size"]:
                    reason = f"size changed ({st.st_size} != {item['size']})"
                elif abs(st.st_mtime - item["mtime"]) > 0.001:
                    reason = "modified since scan"
        except OSError:
            reason = "file not found"
        if reason is not None:
            skipped.append((path, reason))
            _report(done, path)
            continue

        try:
            ok = trash_fn(path)
        except Exception as e:
            failed.append((path, str(e)))
            _report(done, path)
            continue
        if ok:
            moved.append(path)
            bytes_moved += item["size"]
            if isinstance(ok, str):
                destinations[path] = ok
        else:
            failed.append((path, "trash operation failed"))
        _report(done, path)

    return {
        "moved": moved,
        "skipped": skipped,
        "failed": failed,
        "cancelled": cancelled,
        "bytes_moved": bytes_moved,
        "destinations": destinations,
    }


def _esc(text):
    return text.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")


# The log timestamp format. Existing logs use it, so it must not change;
# only the COMPARISON below is allowed to become smarter.
LOG_TIME_FORMAT = "%Y-%m-%d %H:%M:%S.%f"


def _parse_log_time(text):
    """Parse a log timestamp, or None when it does not match the log format."""
    try:
        return datetime.strptime(text, LOG_TIME_FORMAT)
    except ValueError:
        return None


def _unesc(text):
    out = []
    i = 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            out.append({"t": "\t", "n": "\n", "\\": "\\"}.get(nxt, c + nxt))
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def append_log(log_path, moved_paths, destinations=None):
    """Append one line per moved file to log_path.

    Each line is "timestamp<TAB>original path<TAB>trash path<TAB>status"
    (tabs/newlines/backslashes inside paths are escaped). The trash path is
    empty when unknown (such a file cannot be restored); status is empty for
    a trashed file. All lines of one call share a timestamp, which is what
    "undo last" uses to find the batch. Lets OSError propagate.
    """
    destinations = destinations or {}
    parent = os.path.dirname(log_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    timestamp = datetime.now().strftime(LOG_TIME_FORMAT)
    with open(log_path, "a", encoding="utf-8") as f:
        for path in moved_paths:
            f.write(
                f"{timestamp}\t{_esc(path)}\t{_esc(destinations.get(path, ''))}\t\n"
            )


def pending_undo(log_path):
    """Return the log entries that can still be restored, oldest first.

    Each entry is {"time", "path", "trash"}. Entries without a known trash
    location, entries already marked restored, and entries whose file is no
    longer in the Trash (emptied) are not returned.
    """
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            lines = f.read().split("\n")
    except OSError:
        return []
    pending = {}
    for line in lines:
        parts = line.split("\t")
        if len(parts) < 4:
            continue  # old-format line (no trash location) or blank
        when, path, trash, status = parts[0], _unesc(parts[1]), _unesc(parts[2]), parts[3]
        if not trash:
            continue
        key = (path, trash)
        if status == "restored":
            pending.pop(key, None)
        else:
            pending[key] = {"time": when, "path": path, "trash": trash}
    return [e for e in pending.values() if os.path.lexists(e["trash"])]


def undo_last(log_path, entries=None):
    """Restore the files of the most recent Trash run.

    Never overwrites: if something already exists at the original path the
    file stays in the Trash. Missing parent folders are recreated. The
    freedesktop .trashinfo record is removed so the Trash stays consistent.
    Returns {"restored": [paths], "skipped": [(path, reason)], "time": str}.
    "time" is the batch's log timestamp.
    """
    if entries is None:
        entries = pending_undo(log_path)
    result = {"restored": [], "skipped": [], "time": ""}
    if not entries:
        return result

    # Batch selection compares PARSED times, not the raw strings. The log
    # stores LOCAL time with no UTC offset: a DST fall-back can make a later
    # run's wall clock compare smaller ("02:15" after the switch is smaller
    # than "02:45" before it), and a format drift would break plain string
    # order too. Unparseable values fall back to string order, so an odd old
    # line still selects a batch instead of crashing. (The format is
    # fixed-width today, so both orders agree except inside a repeated
    # local hour, which the format cannot disambiguate.)
    def _newest_key(when: str):
        parsed = _parse_log_time(when)
        if parsed is not None:
            return (1, parsed, when)
        return (0, datetime.min, when)

    last = max((e["time"] for e in entries), key=_newest_key)
    batch = [e for e in entries if e["time"] == last]
    result["time"] = last
    done = []
    for e in batch:
        path, trash = e["path"], e["trash"]
        if not os.path.lexists(trash):
            result["skipped"].append((path, "no longer in the Trash (emptied?)"))
            continue
        if os.path.lexists(path):
            result["skipped"].append((path, "something already exists at the original location"))
            continue
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            try:
                os.rename(trash, path)
            except OSError:
                shutil.move(trash, path)
        except OSError as exc:
            result["skipped"].append((path, str(exc)))
            continue
        trash_dir = os.path.dirname(trash)
        if os.path.basename(trash_dir) == "files":
            info = os.path.join(
                os.path.dirname(trash_dir), "info", os.path.basename(trash) + ".trashinfo"
            )
            try:
                os.remove(info)
            except OSError:
                pass
        result["restored"].append(path)
        done.append(e)
    if done:
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                stamp = datetime.now().strftime(LOG_TIME_FORMAT)
                for e in done:
                    f.write(f"{stamp}\t{_esc(e['path'])}\t{_esc(e['trash'])}\trestored\n")
        except OSError:
            pass
    return result


if __name__ == "__main__":
    def _make_group(tmpdir, title, n, size=100, base_mtime=1000.0, step=1000.0):
        gdir = os.path.join(tmpdir, title)
        os.makedirs(gdir, exist_ok=True)
        files = []
        for i in range(n):
            p = os.path.join(gdir, f"{title}_file{i}.txt")
            with open(p, "wb") as f:
                f.write(b"x" * size)
            mtime = base_mtime + i * step
            os.utime(p, (mtime, mtime))
            files.append(
                {
                    "name": os.path.basename(p),
                    "size": size,
                    "folder": gdir,
                    "mtime": mtime,
                }
            )
        return {"title": title, "size": size, "files": files}

    def _fake_trash_factory(trash_dir):
        def fake_trash(path):
            dest = os.path.join(trash_dir, os.path.basename(path))
            counter = 1
            while os.path.exists(dest):
                stem, ext = os.path.splitext(os.path.basename(path))
                dest = os.path.join(trash_dir, f"{stem}_{counter}{ext}")
                counter += 1
            shutil.move(path, dest)
            return True

        return fake_trash

    # --- auto_select ---
    with tempfile.TemporaryDirectory() as td:
        gA = _make_group(td, "A", 3, 100, 1000.0, 1000.0)
        gB = _make_group(td, "B", 2, 50, 5000.0, 1000.0)
        groups = [gA, gB]
        sel_oldest = auto_select(groups, keep="oldest")
        assert sel_oldest == {
            os.path.join(td, "A", "A_file1.txt"),
            os.path.join(td, "A", "A_file2.txt"),
            os.path.join(td, "B", "B_file1.txt"),
        }, f"unexpected oldest selection: {sel_oldest}"
        sel_newest = auto_select(groups, keep="newest")
        assert sel_newest == {
            os.path.join(td, "A", "A_file0.txt"),
            os.path.join(td, "A", "A_file1.txt"),
            os.path.join(td, "B", "B_file0.txt"),
        }, f"unexpected newest selection: {sel_newest}"
        for group in groups:
            paths = {os.path.join(f["folder"], f["name"]) for f in group["files"]}
            assert len(paths - sel_oldest) == 1, "oldest must keep exactly one file"
            assert len(paths - sel_newest) == 1, "newest must keep exactly one file"
        try:
            auto_select(groups, keep="sideways")
            raise AssertionError("expected ValueError for bad keep value")
        except ValueError:
            pass

    # --- plan_trash ---
    with tempfile.TemporaryDirectory() as td:
        gA = _make_group(td, "A", 3, 100, 1000.0, 1000.0)
        gB = _make_group(td, "B", 2, 50, 5000.0, 1000.0)
        groups = [gA, gB]
        all_a = {os.path.join(f["folder"], f["name"]) for f in gA["files"]}
        plan, problems = plan_trash(groups, all_a)
        assert plan == [], f"expected empty plan for fully-selected group, got {plan}"
        assert problems, "expected an S3 problem"
        assert any("A" in p for p in problems), f"problem should name the group: {problems}"
        plan, problems = plan_trash(groups, {"/does/not/exist.txt"})
        assert plan == [], f"expected empty plan for unknown path, got {plan}"
        assert any("Not in any group" in p for p in problems), problems
        sel = {os.path.join(td, "A", "A_file1.txt"), os.path.join(td, "B", "B_file1.txt")}
        plan, problems = plan_trash(groups, sel)
        assert problems == [], f"unexpected problems: {problems}"
        assert [p["path"] for p in plan] == [
            os.path.join(td, "A", "A_file1.txt"),
            os.path.join(td, "B", "B_file1.txt"),
        ]
        assert plan[0]["group_index"] == 0 and plan[1]["group_index"] == 1
        assert plan[0]["size"] == 100 and plan[1]["size"] == 50

    # --- execute_trash: normal move ---
    with tempfile.TemporaryDirectory() as td:
        trash = os.path.join(td, "trash")
        os.makedirs(trash)
        gA = _make_group(td, "A", 3, 100, 1000.0, 1000.0)
        gB = _make_group(td, "B", 2, 50, 5000.0, 1000.0)
        groups = [gA, gB]
        sel = {
            os.path.join(td, "A", "A_file1.txt"),
            os.path.join(td, "A", "A_file2.txt"),
            os.path.join(td, "B", "B_file1.txt"),
        }
        plan, problems = plan_trash(groups, sel)
        assert problems == [], problems
        progress = []
        result = execute_trash(
            groups,
            plan,
            _fake_trash_factory(trash),
            progress_cb=lambda done, total, path: progress.append((done, total, path)),
        )
        assert result["cancelled"] is False
        assert result["skipped"] == [], result["skipped"]
        assert result["failed"] == [], result["failed"]
        assert result["moved"] == [
            os.path.join(td, "A", "A_file1.txt"),
            os.path.join(td, "A", "A_file2.txt"),
            os.path.join(td, "B", "B_file1.txt"),
        ], result["moved"]
        assert result["bytes_moved"] == 250
        assert os.path.isfile(os.path.join(td, "A", "A_file0.txt"))
        assert os.path.isfile(os.path.join(td, "B", "B_file0.txt"))
        assert not os.path.exists(os.path.join(td, "A", "A_file1.txt"))
        assert len(os.listdir(trash)) == 3
        assert len(progress) == 3
        assert progress[-1][0] == 3 and progress[-1][1] == 3

    # --- execute_trash: modified file skipped (S4) ---
    with tempfile.TemporaryDirectory() as td:
        trash = os.path.join(td, "trash")
        os.makedirs(trash)
        gA = _make_group(td, "A", 2, 100, 1000.0, 1000.0)
        groups = [gA]
        sel = {os.path.join(td, "A", "A_file1.txt")}
        plan, _ = plan_trash(groups, sel)
        with open(os.path.join(td, "A", "A_file1.txt"), "wb") as f:
            f.write(b"y" * 200)
        result = execute_trash(groups, plan, _fake_trash_factory(trash))
        assert result["moved"] == []
        assert len(result["skipped"]) == 1
        assert result["skipped"][0][0] == os.path.join(td, "A", "A_file1.txt")
        assert os.path.isfile(os.path.join(td, "A", "A_file1.txt"))

    # --- execute_trash: symlink skipped (S4) ---
    with tempfile.TemporaryDirectory() as td:
        trash = os.path.join(td, "trash")
        os.makedirs(trash)
        gA = _make_group(td, "A", 2, 100, 1000.0, 1000.0)
        groups = [gA]
        sel_path = os.path.join(td, "A", "A_file1.txt")
        os.remove(sel_path)
        os.symlink(os.path.join(td, "A", "A_file0.txt"), sel_path)
        plan, _ = plan_trash(groups, {sel_path})
        result = execute_trash(groups, plan, _fake_trash_factory(trash))
        assert result["moved"] == []
        assert len(result["skipped"]) == 1
        assert os.path.islink(sel_path)

    # --- execute_trash: keeper deleted (S5) ---
    with tempfile.TemporaryDirectory() as td:
        trash = os.path.join(td, "trash")
        os.makedirs(trash)
        gA = _make_group(td, "A", 3, 100, 1000.0, 1000.0)
        groups = [gA]
        os.remove(os.path.join(td, "A", "A_file0.txt"))
        sel = {os.path.join(td, "A", "A_file1.txt"), os.path.join(td, "A", "A_file2.txt")}
        plan, problems = plan_trash(groups, sel)
        assert problems == [], problems
        result = execute_trash(groups, plan, _fake_trash_factory(trash))
        assert result["moved"] == []
        assert len(result["skipped"]) == 2
        assert os.path.isfile(os.path.join(td, "A", "A_file1.txt"))
        assert os.path.isfile(os.path.join(td, "A", "A_file2.txt"))

    # --- execute_trash: keeper rewritten after verify (S5: size AND mtime) ---
    with tempfile.TemporaryDirectory() as td:
        trash = os.path.join(td, "trash")
        os.makedirs(trash)
        gA = _make_group(td, "A", 3, 100, 1000.0, 1000.0)
        groups = [gA]
        keeper = os.path.join(td, "A", "A_file0.txt")
        with open(keeper, "wb") as f:
            f.write(b"y" * 100)  # same size, different content, new mtime
        sel = {os.path.join(td, "A", "A_file1.txt"), os.path.join(td, "A", "A_file2.txt")}
        plan, problems = plan_trash(groups, sel)
        assert problems == [], problems
        result = execute_trash(groups, plan, _fake_trash_factory(trash))
        assert result["moved"] == [], "keeper was modified; nothing may be moved"
        assert len(result["skipped"]) == 2
        assert os.path.isfile(os.path.join(td, "A", "A_file1.txt"))
        assert os.path.isfile(os.path.join(td, "A", "A_file2.txt"))

    # --- execute_trash: keeper replaced by a symlink (S5) ---
    with tempfile.TemporaryDirectory() as td:
        trash = os.path.join(td, "trash")
        os.makedirs(trash)
        gA = _make_group(td, "A", 3, 100, 1000.0, 1000.0)
        groups = [gA]
        keeper = os.path.join(td, "A", "A_file0.txt")
        target = os.path.join(td, "A", "A_file1.txt")
        os.remove(keeper)
        os.symlink(target, keeper)
        sel = {target, os.path.join(td, "A", "A_file2.txt")}
        plan, problems = plan_trash(groups, sel)
        assert problems == [], problems
        result = execute_trash(groups, plan, _fake_trash_factory(trash))
        assert result["moved"] == [], "keeper is a symlink; nothing may be moved"
        assert len(result["skipped"]) == 2
        assert os.path.isfile(target)

    # --- execute_trash: trash_fn raises / returns False ---
    with tempfile.TemporaryDirectory() as td:
        gA = _make_group(td, "A", 2, 100, 1000.0, 1000.0)
        groups = [gA]
        sel = {os.path.join(td, "A", "A_file1.txt")}
        plan, _ = plan_trash(groups, sel)

        def raising_trash(path):
            raise RuntimeError("boom")

        result = execute_trash(groups, plan, raising_trash)
        assert result["moved"] == []
        assert len(result["failed"]) == 1
        assert "boom" in result["failed"][0][1]

        def false_trash(path):
            return False

        result = execute_trash(groups, plan, false_trash)
        assert result["moved"] == []
        assert len(result["failed"]) == 1
        assert os.path.isfile(os.path.join(td, "A", "A_file1.txt"))

    # --- execute_trash: pre-set cancel flag ---
    with tempfile.TemporaryDirectory() as td:
        trash = os.path.join(td, "trash")
        os.makedirs(trash)
        gA = _make_group(td, "A", 2, 100, 1000.0, 1000.0)
        groups = [gA]
        sel = {os.path.join(td, "A", "A_file1.txt")}
        plan, _ = plan_trash(groups, sel)
        cancel = threading.Event()
        cancel.set()
        result = execute_trash(groups, plan, _fake_trash_factory(trash), cancel_flag=cancel)
        assert result["cancelled"] is True
        assert result["moved"] == []
        assert os.path.isfile(os.path.join(td, "A", "A_file1.txt"))

    # --- append_log ---
    with tempfile.TemporaryDirectory() as td:
        log_path = os.path.join(td, "sub", "trash-log.txt")
        append_log(log_path, ["/tmp/a.txt", "/tmp/b.txt"])
        with open(log_path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        assert len(lines) == 2
        assert lines[0].split("\t")[1] == "/tmp/a.txt"
        assert lines[1].split("\t")[1] == "/tmp/b.txt"
        assert len(lines[0].split("\t")) == 4

    # --- Protection: kept folders, system folders, projects ---
    with tempfile.TemporaryDirectory() as td:
        td = os.path.realpath(td)
        keep = os.path.join(td, "keep")
        other = os.path.join(td, "other")
        proj = os.path.join(td, "proj", "sub")
        for d in (keep, other, proj):
            os.makedirs(d)
        os.makedirs(os.path.join(td, "proj", ".git"))
        prot = Protection(keep_dirs=[keep], roots=[td], protect_projects=True)
        assert prot.reason(os.path.join(keep, "a.txt"))
        assert prot.reason(os.path.join(keep, "deeper", "a.txt"))
        assert prot.reason(os.path.join(other, "a.txt")) is None
        assert prot.reason(os.path.join(proj, "a.txt")), "project file must be protected"
        assert "project" in prot.reason(os.path.join(proj, "a.txt"))
        assert prot.reason("/usr/share/x.txt") and prot.reason("/etc/hosts")
        if sys.platform.startswith("linux"):
            # a mounted network share / removable drive under /run is the user's, not the system's
            assert prot.reason("/run/lock/x") and prot.reason("/run/user/1000/bus")
            assert not prot.reason("/run/user/1000/gvfs/smb-share:server=nas,share=d/x.stl")
            assert not prot.reason("/run/media/alice/USB/x.jpg")
        assert prot.reason(os.path.join(td, "keepsake", "a.txt")) is None, "prefix must match whole folder names"
        # protect_projects off -> project files are fine
        assert Protection(roots=[td], protect_projects=False).reason(os.path.join(proj, "a.txt")) is None
        # A root chosen on purpose is not a project, even if it holds .git,
        # and neither is anything above it.
        assert Protection(roots=[os.path.join(td, "proj")]).reason(os.path.join(proj, "a.txt")) is None
        assert Protection(roots=[proj]).reason(os.path.join(proj, "a.txt")) is None

        def grp(title, specs, size=10):
            return {"title": title, "size": size, "files": [
                {"name": os.path.basename(p_), "size": size, "folder": os.path.dirname(p_), "mtime": m}
                for p_, m in specs]}

        # auto_select with a kept folder: the kept copy survives even though
        # it is the newest; every other copy is selected.
        g = grp("g", [(os.path.join(keep, "a.txt"), 3000.0),
                      (os.path.join(other, "a.txt"), 1000.0),
                      (os.path.join(td, "x", "a.txt"), 2000.0)])
        sel = auto_select([g], keep="oldest", protection=prot)
        assert sel == {os.path.join(other, "a.txt"), os.path.join(td, "x", "a.txt")}, sel
        # a copy that is protected for another reason (database file) does NOT
        # make its identical siblings deletion targets
        gdb = grp("gdb", [(os.path.join(other, "x.sqlite"), 1.0), (os.path.join(other, "x.sql"), 2.0)])
        assert auto_select([gdb], protection=prot) == set()
        # all copies protected -> nothing selected
        g2 = grp("g2", [(os.path.join(keep, "a.txt"), 1.0), (os.path.join(keep, "b.txt"), 2.0)])
        assert auto_select([g2], protection=prot) == set()
        # empty files are never auto-selected
        g3 = grp("g3", [(os.path.join(other, "e1"), 1.0), (os.path.join(other, "e2"), 2.0)], size=0)
        assert auto_select([g3], protection=prot) == set()
        # shortest path, deterministic tie-break on equal mtimes
        g4 = grp("g4", [(os.path.join(other, "long_name_dir", "a.txt"), 5.0),
                        (os.path.join(other, "a.txt"), 5.0)])
        assert auto_select([g4], keep="shortest") == {os.path.join(other, "long_name_dir", "a.txt")}
        g5 = grp("g5", [(os.path.join(other, "b.txt"), 5.0), (os.path.join(other, "a.txt"), 5.0)])
        assert auto_select([g5], keep="oldest") == {os.path.join(other, "b.txt")}

        # Folder rules. "Prefer to remove" beats oldest/newest/shortest, but
        # never selects every copy; "Keep" protects like a keep folder.
        sorted_ = os.path.join(td, "Tau", "Parts", "a.txt")
        spare_a = os.path.join(td, "Tau", "_to sort", "a.txt")
        spare_b = os.path.join(td, "Orks", "To-Sort", "deep", "a.txt")
        fr = folder_rules.FolderRules([(folder_rules.SPARE, "to_sort")], roots=[td])
        prot_fr = Protection(roots=[td], folder_rules=fr)
        gs = grp("gs", [(spare_a, 1.0), (sorted_, 9.0), (spare_b, 2.0)])
        for how in ("oldest", "newest", "shortest"):
            assert auto_select([gs], keep=how, protection=prot_fr) == {spare_a, spare_b}, how
            assert auto_select([gs], keep=how, rules=fr) == {spare_a, spare_b}, how
        assert prot_fr.reason(spare_a) is None, "a spare rule must not protect anything"
        g_all = grp("g_all", [(spare_a, 1.0), (spare_b, 2.0)])
        assert auto_select([g_all], keep="oldest", protection=prot_fr) == {spare_b}
        assert auto_select([gs], keep="oldest") == {sorted_, spare_b}, "no rules: unchanged"
        kr = folder_rules.FolderRules([(folder_rules.KEEP, "painted"),
                                       (folder_rules.SPARE, "_to sort")], roots=[td])
        prot_kr = Protection(roots=[td], folder_rules=kr)
        kept = os.path.join(td, "Tau", "Painted", "a.txt")
        assert "Keep rule" in prot_kr.reason(kept) and prot_kr.in_keep_folder(kept)
        assert prot_kr.reason(os.path.join(td, "Tau", "Painted stuff", "a.txt")) is None
        gk = grp("gk", [(kept, 9.0), (sorted_, 1.0), (spare_a, 2.0)])
        assert auto_select([gk], protection=prot_kr) == {sorted_, spare_a}
        # select_spares: only copies inside "Prefer to remove" folders, never
        # a filed copy (not even a second filed copy), never a whole group
        sorted2 = os.path.join(td, "Tau", "Elites", "a.txt")
        g2s = grp("g2s", [(spare_a, 1.0), (sorted_, 9.0), (sorted2, 5.0)])
        assert select_spares([g2s], protection=prot_fr) == {spare_a}
        assert select_spares([gs], rules=fr) == {spare_a, spare_b}
        assert select_spares([g_all], protection=prot_fr) == set(), "every copy inside: no say"
        assert select_spares([g5], protection=prot_fr) == set(), "no copy inside: no say"
        assert select_spares([gs]) == set(), "no rules, nothing"
        gdb2 = grp("gdb2", [(os.path.join(td, "Tau", "_to sort", "x.db"), 1.0),
                            (os.path.join(td, "Tau", "Parts", "x.db"), 2.0)])
        assert select_spares([gdb2], protection=prot_fr) == set(), "protected files stay"
        gk2 = grp("gk2", [(kept, 9.0), (spare_a, 2.0)])
        assert select_spares([gk2], protection=prot_kr) == {spare_a}, "a Keep-rule copy may stay"
        # a copy in a folder matched by BOTH kinds of rule is kept
        both = os.path.join(td, "Tau", "_to sort", "Painted", "a.txt")
        assert prot_kr.reason(both) and not kr.is_spare(both)
        plan, problems = plan_trash([gk], {kept, sorted_}, protection=prot_kr)
        assert [p_["path"] for p_ in plan] == [sorted_] and any("Keep rule" in x for x in problems)

        # plan_trash refuses protected files; execute_trash skips them.
        trash = os.path.join(td, "trashbin")
        os.makedirs(trash)
        for name, mt in (("a.txt", 1000.0), ("b.txt", 2000.0)):
            for d in (keep, other):
                fp = os.path.join(d, name)
                with open(fp, "wb") as fh:
                    fh.write(b"x" * 10)
                os.utime(fp, (mt, mt))
        gk = grp("k", [(os.path.join(keep, "a.txt"), 1000.0), (os.path.join(other, "a.txt"), 1000.0)])
        plan, problems = plan_trash([gk], {os.path.join(keep, "a.txt")}, protection=prot)
        assert plan == [] and any("Protected" in x for x in problems), problems
        plan, problems = plan_trash([gk], {os.path.join(other, "a.txt")}, protection=prot)
        assert problems == [] and len(plan) == 1
        # a forged plan that includes a protected file is still stopped
        forged = [{"path": os.path.join(keep, "a.txt"), "name": "a.txt", "size": 10,
                   "mtime": 1000.0, "group_index": 0}]
        result = execute_trash([gk], forged, _fake_trash_factory(trash), protection=prot)
        assert result["moved"] == [] and "protected" in result["skipped"][0][1]
        assert os.path.isfile(os.path.join(keep, "a.txt"))

    # --- safe list: files and folders ---
    with tempfile.TemporaryDirectory() as td:
        td = os.path.realpath(td)
        sf = os.path.join(td, "res", "icon_wall_multiplier.png")
        sd = os.path.join(td, "app", "static")
        prot = Protection(roots=[td], safe_files=[sf], safe_dirs=[sd])
        assert prot.reason(sf) == "on the safe list"
        assert prot.reason(os.path.join(td, "res", "other.png")) is None
        assert "safe-listed folder" in prot.reason(os.path.join(sd, "x", "y.png"))
        assert prot.reason(os.path.join(td, "app", "static2", "y.png")) is None
        assert prot.reason(os.path.join(td, "app", "y.png")) is None
        # a safe-listed copy is "do not touch": it must not make siblings deletion targets
        mk = lambda p_, m: {"name": os.path.basename(p_), "size": 9, "folder": os.path.dirname(p_), "mtime": m}
        gs = {"title": "g", "size": 9, "files": [mk(sf, 1.0), mk(os.path.join(td, "res", "copy.png"), 2.0)]}
        assert auto_select([gs], protection=prot) == set()
        plan, problems = plan_trash([gs], {sf}, protection=prot)
        assert plan == [] and any("safe list" in x for x in problems), problems

    # --- database files and wider project markers ---
    with tempfile.TemporaryDirectory() as td:
        td = os.path.realpath(td)
        prot = Protection(roots=[td])
        for name in ("a.sqlite", "A.SQLite3", "x.db", "cookies.sqlite-wal", "x.sqlite-shm", "y-journal"):
            assert prot.reason(os.path.join(td, "d", name)) == "database file", name
        assert prot.reason(os.path.join(td, "d", "photo.jpg")) is None
        assert prot.reason(os.path.join(td, "d", "dbnotes.txt")) is None
        # package.json / pyproject.toml make a folder a project (below the roots)
        app = os.path.join(td, "app", "static")
        os.makedirs(app)
        open(os.path.join(td, "app", "package.json"), "w").close()
        assert "project" in Protection(roots=[td]).reason(os.path.join(app, "i.png"))
        assert Protection(roots=[os.path.join(td, "app")]).reason(os.path.join(app, "i.png")) is None

    # --- undo: log with trash locations, restore, safety ---
    with tempfile.TemporaryDirectory() as td:
        trash = os.path.join(td, "Trash", "files")
        info = os.path.join(td, "Trash", "info")
        os.makedirs(trash)
        os.makedirs(info)
        src = os.path.join(td, "src dir")
        os.makedirs(src)

        def trashing(path):
            dest = os.path.join(trash, os.path.basename(path))
            shutil.move(path, dest)
            with open(os.path.join(info, os.path.basename(path) + ".trashinfo"), "w") as fh:
                fh.write("[Trash Info]\n")
            return dest  # a str return value records the trash location

        gA = _make_group(src, "A", 3, 100, 1000.0, 1000.0)
        sel = {os.path.join(src, "A", "A_file1.txt"), os.path.join(src, "A", "A_file2.txt")}
        plan, _ = plan_trash([gA], sel)
        res = execute_trash([gA], plan, trashing)
        assert len(res["moved"]) == 2 and len(res["destinations"]) == 2, res
        log = os.path.join(td, "log", "trash-log.txt")
        append_log(log, res["moved"], res["destinations"])
        assert len(pending_undo(log)) == 2
        # tab / newline / backslash in names survive the log round trip
        weird = os.path.join(src, "we\tird\nna\\me.txt")
        open(os.path.join(trash, "w"), "w").close()
        append_log(log, [weird], {weird: os.path.join(trash, "w")})
        assert any(e["path"] == weird for e in pending_undo(log))
        # drop the weird entry again by restoring only a bogus-free view:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(f"2099-01-01 00:00:00\t{_esc(weird)}\t{_esc(os.path.join(trash, 'w'))}\trestored\n")
        assert len(pending_undo(log)) == 2

        # one file got emptied from the Trash, one has a new file in its place
        assert os.path.exists(os.path.join(src, "A", "A_file1.txt")) is False
        os.remove(res["destinations"][os.path.join(src, "A", "A_file2.txt")])
        r = undo_last(log)
        assert r["restored"] == [os.path.join(src, "A", "A_file1.txt")], r
        assert r["skipped"] == [], r
        assert os.path.isfile(os.path.join(src, "A", "A_file1.txt"))
        assert not os.path.exists(os.path.join(info, "A_file1.txt.trashinfo")), ".trashinfo must be removed"
        assert pending_undo(log) == [], "restored / emptied entries must not be offered"

        # never overwrite an existing file
        f1 = os.path.join(src, "A", "A_file1.txt")
        plan, _ = plan_trash([gA], {f1})
        res2 = execute_trash([gA], plan, trashing)
        append_log(log, res2["moved"], res2["destinations"])
        with open(f1, "w") as fh:
            fh.write("new content")
        r2 = undo_last(log)
        assert r2["restored"] == [] and "already exists" in r2["skipped"][0][1], r2
        assert open(f1).read() == "new content"
        # recreates a vanished parent folder
        os.remove(f1)
        shutil.rmtree(os.path.join(src, "A"))
        r3 = undo_last(log)
        assert r3["restored"] == [f1], r3
        # old-format log lines (no trash location) are ignored
        old = os.path.join(td, "old-log.txt")
        with open(old, "w") as fh:
            fh.write("2026-01-01 10:00:00\t/some/file\n")
        assert pending_undo(old) == [] and undo_last(old)["restored"] == []
        assert pending_undo(os.path.join(td, "missing.txt")) == []

    # --- execute_trash: a raising progress callback must not lose the result ---
    with tempfile.TemporaryDirectory() as td:
        trash = os.path.join(td, "trash")
        os.makedirs(trash)
        gA = _make_group(td, "A", 2, 100, 1000.0, 1000.0)
        groups = [gA]
        sel = {os.path.join(td, "A", "A_file1.txt")}
        plan, _ = plan_trash(groups, sel)

        def broken_cb(done, total_, path):
            raise RuntimeError("gui is gone")

        result = execute_trash(
            groups, plan, _fake_trash_factory(trash), progress_cb=broken_cb
        )
        # The callback raises on the very first item; the file still moves
        # and the full result dict still comes back.
        assert result["moved"] == [os.path.join(td, "A", "A_file1.txt")], result
        assert result["bytes_moved"] == 100
        assert result["failed"] == [] and result["skipped"] == []
        assert os.path.isfile(os.path.join(trash, "A_file1.txt"))

    # --- undo_last: the batch is chosen by PARSED time, not string order ---
    with tempfile.TemporaryDirectory() as td:
        trash = os.path.join(td, "Trash", "files")
        os.makedirs(trash)
        log_path = os.path.join(td, "batch-log.txt")

        def trashed(name):
            dest = os.path.join(trash, name)
            open(dest, "w").close()
            return dest

        a_trash, b_trash = trashed("a.txt"), trashed("b.txt")
        src_a = os.path.join(td, "src", "a.txt")
        src_b = os.path.join(td, "src", "b.txt")
        # Batch 1 was logged at 9:30, batch 2 at 10:15. As STRINGS "10:15"
        # compares smaller than "9:30"; a DST fall-back or a non-zero-padded
        # line produces exactly this ordering, and the parsed comparison
        # must still treat the 10:15 run as the later one.
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(f"2026-10-25 9:30:00.000000\t{_esc(src_a)}\t{_esc(a_trash)}\t\n")
            fh.write(f"2026-10-25 10:15:00.000000\t{_esc(src_b)}\t{_esc(b_trash)}\t\n")
        assert len(pending_undo(log_path)) == 2
        r = undo_last(log_path)
        assert r["time"] == "2026-10-25 10:15:00.000000", r
        assert r["restored"] == [src_b], r
        assert os.path.isfile(src_b) and not os.path.exists(src_a)

        # An unparseable timestamp never crashes the selection: among
        # unparseable values the string order decides.
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(f"not-a-time\t{_esc(src_a)}\t{_esc(a_trash)}\t\n")
        r = undo_last(log_path)
        assert r["time"] == "not-a-time" and r["restored"] == [src_a], r

    print("CLEANUP SELFTEST OK")
