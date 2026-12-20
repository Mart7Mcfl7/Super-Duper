"""Duplicate folders: whole folders whose every file is also somewhere else.

Standard library only (no Qt). Works on the VERIFIED duplicate groups of the main
window (every group = files with identical content), plus a listing of the folders
on disk, so a folder's unique files are seen even though they are in no group.

Which folders are looked at: for every pair of copies, each file's folders from its
own folder up to the folder just below the place where the two paths part. Two
downloads of one pack give the two pack folders (wherever they are filed); a part saved
in two packs gives the two packs; a merged files/ folder next to per-model folders
gives files/ and the model folder. Only the TOPMOST complete copy is listed.

A folder is a COMPLETE COPY when every file in it (all subfolders included) has an
identical copy OUTSIDE it, so moving the whole folder to the Trash loses nothing.
Anything else in it - a file with no copy, a file whose only copies are inside the
same folder, a symlink, an empty file (empty files are never verified), something
that is not a regular file - makes it PARTLY SHARED: keep both, nothing to tick.

Two folders can each be a complete copy of the other (the same pack twice): either
may go, never both. check_selection() says which ticked folders would take the last
copy of a file with them; the dialog refuses those, and cleanup.plan_trash /
execute_trash check every file again (one copy of every group stays, nothing changed
since the scan) when the files are really moved.
"""

from __future__ import annotations

import os
import stat
from collections import Counter, defaultdict
from typing import Callable, Iterable, Optional

PAIR_LIMIT = 40          # a group with many copies: each file is paired with at most this many others
PARTIAL_MIN_SHARED = 2   # partly shared folders are listed only with at least this many shared files
PARTIAL_MIN_SHARE = 0.2  # ... and when at least this part of their files is shared (not whole army folders)
BLOCKER_EXAMPLES = 5     # files without a copy kept per folder, to show why it must stay


def _under(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def _divergence(a: str, b: str) -> tuple[Optional[str], Optional[str]]:
    """The folders just below where the paths of files a and b part (None: the file
    itself sits right there, so on that side there is no folder)."""
    da, db = os.path.dirname(a), os.path.dirname(b)
    try:
        common = os.path.commonpath([da, db])
    except ValueError:           # different drives (Windows)
        return None, None

    def below(d: str) -> Optional[str]:
        if d == common:
            return None
        rest = os.path.relpath(d, common).split(os.sep)[0]
        return os.path.join(common, rest)
    return below(da), below(db)


def _counterpart(path: str, copy: str, folder: str) -> str:
    """The folder on the copy's side that matches `folder` on this side: same relative
    path below it when the layouts agree, else simply the copy's own folder."""
    rel = os.path.relpath(path, folder)
    if copy.endswith(os.sep + rel):
        return copy[: -len(rel) - 1]
    return os.path.dirname(copy)


def default_lister(folder: str):
    """(files, subfolders, problems) directly in `folder`. files: (path, kind, size)
    with kind "file", "empty", "link" or "other"; nothing is followed."""
    files, subdirs, problems = [], [], []
    try:
        with os.scandir(folder) as it:
            for e in it:
                try:
                    if e.is_symlink():
                        files.append((e.path, "link", 0))
                    elif e.is_dir(follow_symlinks=False):
                        subdirs.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        size = e.stat(follow_symlinks=False).st_size
                        files.append((e.path, "file" if size else "empty", size))
                    else:
                        files.append((e.path, "other", 0))
                except OSError as exc:
                    problems.append((e.path, str(exc)))
    except OSError as exc:
        problems.append((folder, str(exc)))
    return files, subdirs, problems


class _Tree:
    """Recursive file lists of folders, each directory listed once (NAS-friendly)."""

    def __init__(self, lister):
        self._lister = lister
        self._direct: dict[str, tuple] = {}

    def files(self, folder: str, cancel_flag=None):
        out, problems, stack = [], [], [folder]
        while stack:
            if cancel_flag is not None and cancel_flag.is_set():
                break
            d = stack.pop()
            if d not in self._direct:
                self._direct[d] = self._lister(d)
            files, subdirs, probs = self._direct[d]
            out.extend(files)
            problems.extend(probs)
            stack.extend(subdirs)
        return out, problems


def find_folder_matches(groups: list, roots: Iterable[str], progress_cb: Optional[Callable] = None,
                        cancel_flag=None, lister: Callable = default_lister) -> dict:
    """Complete-copy and partly-shared folders among verified duplicate `groups`.

    Returns {"complete": [row], "partial": [row], "checked": n, "problems": [(path, why)],
    "all_copies": {group: [every verified copy]}}.
    A row: {"folder", "count", "size", "files": [{"path", "size", "mtime", "group"}],
    "partners": [(folder, n files whose copy is there)], "identical_to": folder or None,
    "shared": n, "unshared": n, "blockers": [(path, why)] (examples)}.
    Complete rows are sorted biggest first; a folder inside a complete one is not listed.
    """
    roots = [os.path.normpath(r) for r in roots]
    group_of: dict[str, int] = {}
    record: dict[str, dict] = {}
    for gi, g in enumerate(groups):
        for f in g.get("files") or []:
            p = os.path.join(f["folder"], f["name"])
            group_of[p] = gi
            record[p] = f
    members = defaultdict(list)
    for p, gi in group_of.items():
        members[gi].append(p)

    def inside_root(folder: str) -> bool:
        return any(_under(folder, r) and folder != r for r in roots)

    candidates: set[str] = set()
    for paths in members.values():
        paths = sorted(paths)
        for i, a in enumerate(paths):
            for b in paths[i + 1:i + 1 + PAIR_LIMIT]:
                for path, top in zip((a, b), _divergence(a, b)):
                    if top is None:
                        continue
                    d = os.path.dirname(path)     # every folder from the file's own up to `top`
                    while _under(d, top):
                        if inside_root(d):
                            candidates.add(d)
                        if d == top:
                            break
                        d = os.path.dirname(d)

    tree = _Tree(lister)
    rows: dict[str, dict] = {}
    problems: list = []
    ordered = sorted(candidates)
    for n, folder in enumerate(ordered):
        if cancel_flag is not None and cancel_flag.is_set():
            break
        if progress_cb is not None:
            progress_cb("Checking folders", n, len(ordered))
        listed, probs = tree.files(folder, cancel_flag)
        problems.extend(probs)
        files, blockers, partners = [], [], Counter()
        shared = unshared = 0
        for path, kind, size in listed:
            if kind != "file":
                why = {"link": "a link", "empty": "an empty file", "other": "not a regular file"}[kind]
                blockers.append((path, why))
                unshared += 1
                continue
            gi = group_of.get(path)
            if gi is None:
                blockers.append((path, "no copy found"))
                unshared += 1
                continue
            outside = [q for q in members[gi] if not _under(q, folder)]
            if not outside:
                blockers.append((path, "its only copies are inside this folder"))
                unshared += 1
                continue
            shared += 1
            f = record[path]
            files.append({"path": path, "size": f["size"], "mtime": f["mtime"], "group": gi})
            for where in {_counterpart(path, q, folder) for q in outside}:
                partners[where] += 1
        if probs:                                   # could not see everything: never "complete"
            blockers.extend((p, f"could not be read: {why}") for p, why in probs[:BLOCKER_EXAMPLES])
            unshared += len(probs)
        rows[folder] = {
            "folder": folder,
            "count": len(listed),
            "size": sum(f["size"] for f in files),
            "files": files,
            "partners": partners.most_common(),
            "identical_to": None,
            "shared": shared,
            "unshared": unshared,
            "blockers": blockers[:BLOCKER_EXAMPLES],
        }
    if progress_cb is not None:
        progress_cb("Checking folders", len(ordered), len(ordered))

    complete = {f: r for f, r in rows.items() if r["unshared"] == 0 and r["shared"] > 0}
    for f, r in complete.items():
        if len(r["partners"]) == 1:
            other = r["partners"][0][0]
            o = complete.get(other)
            if o and len(o["partners"]) == 1 and o["partners"][0][0] == f and o["shared"] == r["shared"]:
                r["identical_to"] = other

    def covered(folder: str) -> bool:
        """Inside a folder already listed as a complete copy (trashing that covers it)."""
        return any(_under(folder, c) and folder != c for c in complete)

    complete_rows = sorted((r for f, r in complete.items() if not covered(f)),
                           key=lambda r: (-r["size"], r["folder"]))
    partial = {f: r for f, r in rows.items()
               if f not in complete and not covered(f) and r["shared"] >= PARTIAL_MIN_SHARED
               and r["shared"] >= PARTIAL_MIN_SHARE * (r["shared"] + r["unshared"])}

    def repeated(folder: str) -> bool:
        """A folder inside a listed partly shared folder with the very same counts
        (pack/pack/... chains): only the topmost is listed."""
        r = partial[folder]
        d = os.path.dirname(folder)
        while d in partial or d != os.path.dirname(d):
            o = partial.get(d)
            if o and (o["shared"], o["unshared"]) == (r["shared"], r["unshared"]):
                return True
            if d not in partial and not any(_under(d, x) for x in partial):
                break
            d = os.path.dirname(d)
        return False
    partial_rows = sorted((r for f, r in partial.items() if not repeated(f)),
                          key=lambda r: (-r["shared"], r["folder"]))
    return {"complete": complete_rows, "partial": partial_rows, "checked": len(rows),
            "problems": problems, "all_copies": {gi: sorted(ps) for gi, ps in members.items()}}


def check_selection(result: dict, chosen: Iterable[str]) -> dict:
    """{ticked folder: [its files that would lose their last copy]} for ticked folders
    that must not go together (an empty dict = the selection is safe)."""
    chosen = sorted(set(chosen))
    gone = lambda p: any(_under(p, c) for c in chosen)
    bad: dict[str, list] = {}
    for row in result["complete"]:
        if row["folder"] not in chosen:
            continue
        for f in row["files"]:
            if not any(not gone(q) for q in result["all_copies"].get(f["group"], ())):
                bad.setdefault(row["folder"], []).append(f["path"])
    return bad


def selected_files(result: dict, chosen: Iterable[str]) -> set:
    """Every file path in the ticked complete-copy folders (what goes to the Trash)."""
    chosen = set(chosen)
    return {f["path"] for r in result["complete"] if r["folder"] in chosen for f in r["files"]}


def remove_empty_dirs(folder: str) -> int:
    """After the files went to the Trash: remove the folders left EMPTY under (and
    including) `folder`, deepest first. Never deletes a file; returns folders removed."""
    removed = 0
    if not os.path.isdir(folder) or os.path.islink(folder):
        return 0
    for d, _subdirs, _files in sorted(os.walk(folder, topdown=False), key=lambda t: -t[0].count(os.sep)):
        try:
            os.rmdir(d)          # fails (and is skipped) unless the folder is empty
            removed += 1
        except OSError:
            pass
    return removed


# --- self-test ---------------------------------------------------------------

def _selftest() -> None:
    import shutil
    import tempfile
    import threading

    td = tempfile.mkdtemp()
    try:
        root = os.path.join(td, "lib")

        def put(rel, data: bytes):
            p = os.path.join(root, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as fh:
                fh.write(data)
            return p

        # A: the same pack twice; B: a pack wholly inside a bigger one; C: two packs
        # sharing a part; D: a merged files/ folder next to per-model folders;
        # E: a pack with an empty file; F: a pack whose copies are only inside itself.
        put("sort/Knight/a.stl", b"A1" * 50); put("sort/Knight/sub/b.stl", b"A2" * 50)
        put("sort/Knight copy/a.stl", b"A1" * 50); put("sort/Knight copy/sub/b.stl", b"A2" * 50)
        put("sort/Big/x.stl", b"B1" * 50); put("sort/Big/y.stl", b"B2" * 50); put("sort/Big/z.stl", b"B3" * 50)
        put("other/Small/x.stl", b"B1" * 50); put("other/Small/y.stl", b"B2" * 50)
        put("other/Unrelated/u.stl", b"U1" * 50)          # other/ itself is not a copy
        put("sort/Mono/part.stl", b"C1" * 50); put("sort/Mono/m1.stl", b"C2" * 50); put("sort/Mono/m2.stl", b"C3" * 50)
        put("sort/Temple/part.stl", b"C1" * 50); put("sort/Temple/t1.stl", b"C4" * 50)
        put("sort/Temple/m1.stl", b"C2" * 50)
        put("MAIN/files/club.stl", b"D1" * 50); put("MAIN/files/axe.stl", b"D2" * 50)
        put("MAIN/Ogre/club.stl", b"D1" * 50); put("MAIN/Ogre/ogre.stl", b"D3" * 50)
        put("MAIN/Axeman/axe.stl", b"D2" * 50)
        put("sort/Emptyish/e.stl", b"E1" * 50); put("sort/Emptyish/blank.txt", b"")
        put("sort/Emptyish2/e.stl", b"E1" * 50)
        put("sort/Self/s.stl", b"F1" * 50); put("sort/Self/inner/s.stl", b"F1" * 50)

        # verified groups, as the main window has them after Verify (same bytes = same group)
        by_data = defaultdict(list)
        for d, _s, fs in os.walk(root):
            for name in fs:
                p = os.path.join(d, name)
                if os.path.getsize(p):
                    by_data[open(p, "rb").read()].append(p)
        groups = [{"title": os.path.basename(ps[0]), "size": os.path.getsize(ps[0]),
                   "files": [{"name": os.path.basename(p), "folder": os.path.dirname(p),
                              "size": os.path.getsize(p), "mtime": os.path.getmtime(p)} for p in ps]}
                  for ps in by_data.values() if len(ps) > 1]

        res = find_folder_matches(groups, [root])
        comp = {os.path.relpath(r["folder"], root): r for r in res["complete"]}
        part = {os.path.relpath(r["folder"], root): r for r in res["partial"]}

        # A: both copies complete, each identical to the other
        assert comp["sort/Knight"]["identical_to"].endswith("Knight copy"), comp["sort/Knight"]
        assert comp["sort/Knight copy"]["identical_to"].endswith("sort/Knight")
        assert comp["sort/Knight"]["count"] == 2, "subfolders are counted"
        # B: the small pack is a complete copy (of Big); Big is not (z has no copy)
        assert "other/Small" in comp and comp["other/Small"]["partners"][0][0].endswith("sort/Big")
        assert "sort/Big" not in comp
        # C: Mono is complete (part in Temple, m1 in Temple); Temple has t1 only once: partly shared
        assert "sort/Mono" not in comp and "sort/Mono" in part, "Mono has m2 with no copy"
        assert "sort/Temple" in part and part["sort/Temple"]["unshared"] == 1
        # D: the merged files/ folder is complete (copies spread over two model folders);
        #    Ogre is not (ogre.stl is unique); Axeman is complete (axe also in files/)
        assert "MAIN/files" in comp and len(comp["MAIN/files"]["partners"]) == 2
        assert comp["MAIN/files"]["identical_to"] is None, "spread, not identical"
        assert "MAIN/Ogre" not in comp and "MAIN/Axeman" in comp
        # E: an empty file blocks (never verified); Emptyish2 is complete
        assert "sort/Emptyish" not in comp and "sort/Emptyish2" in comp
        # F: Self's file has copies only inside Self: Self must stay; Self/inner may go
        #    (its copy is in Self, just outside it)
        assert "sort/Self" not in comp and "sort/Self/inner" in comp
        # nothing outside a root, never the root itself
        assert all(_under(r["folder"], root) and r["folder"] != root for r in res["complete"])

        # selection: one of two identical packs is fine; both is refused
        k1, k2 = comp["sort/Knight"]["folder"], comp["sort/Knight copy"]["folder"]
        assert check_selection(res, [k1]) == {}
        bad = check_selection(res, [k1, k2])
        assert set(bad) == {k1, k2} and all(len(v) == 2 for v in bad.values()), bad
        # files/ and Axeman together would take the last copy of axe.stl
        fm, ax = comp["MAIN/files"]["folder"], comp["MAIN/Axeman"]["folder"]
        assert check_selection(res, [fm]) == {} and check_selection(res, [ax]) == {}
        assert check_selection(res, [fm, ax]), "both would remove every copy of axe.stl"
        assert selected_files(res, [k1]) == {os.path.join(k1, "a.stl"), os.path.join(k1, "sub", "b.stl")}

        # the real trash pipeline agrees: plan_trash refuses a whole group
        import cleanup
        _plan, problems = cleanup.plan_trash(groups, selected_files(res, [k1, k2]))
        assert problems, "plan_trash must refuse trashing both identical packs"
        plan, problems = cleanup.plan_trash(groups, selected_files(res, [k1]))
        assert not problems and len(plan) == 2

        # after the files go, empty folders are removed (never a file)
        for f in selected_files(res, [k1]):
            os.remove(f)
        assert remove_empty_dirs(k1) == 2 and not os.path.exists(k1)
        keep = os.path.join(root, "sort", "Big")
        assert remove_empty_dirs(keep) == 0 and os.path.isdir(keep), "files present: nothing removed"

        # an unreadable listing never yields "complete"
        def broken(folder):
            files, subdirs, probs = default_lister(folder)
            if folder.endswith("Emptyish2"):
                probs.append((folder, "permission denied"))
            return files, subdirs, probs
        res2 = find_folder_matches(groups, [root], lister=broken)
        assert not any(r["folder"].endswith("Emptyish2") for r in res2["complete"])

        # cancel stops early and returns a well-formed result
        flag = threading.Event(); flag.set()
        res3 = find_folder_matches(groups, [root], cancel_flag=flag)
        assert res3["complete"] == [] and res3["checked"] == 0

        # divergence helper
        assert _divergence("/a/b/c/x", "/a/b/d/e/x") == ("/a/b/c", "/a/b/d")
        assert _divergence("/a/x", "/a/b/x") == (None, "/a/b")
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("folder_dupes self-test OK")


if __name__ == "__main__":
    _selftest()
