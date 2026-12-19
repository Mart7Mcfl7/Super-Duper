"""Folder rules: act on every folder with a given NAME, wherever it is.

Standard library only. No Qt imports.

Keep folders protect one exact path. A folder rule instead names a folder
(for example "_to sort") and applies to every folder of that name inside the
scanned folders, so a collection with one "_to sort" folder per category needs
one rule, not one keep folder per category.

Two kinds of rule:
  * KEEP: files inside a matching folder are protected, exactly like files in
    a keep folder (never trashed; Select... keeps them).
  * SPARE ("Prefer to remove"): when a duplicate group has copies both inside
    and outside matching folders, Select... keeps a copy from OUTSIDE. Nothing
    is ever trashed by the rule itself: it only changes which copy Select...
    ticks, and the usual review + confirmation still follow. If every copy is
    inside a matching folder the rule has no effect (one copy is always kept).

Matching is forgiving about spelling and strict about whole names:
  * case, spaces, "_" and "-" are ignored, so "to_sort", "To Sort" and
    "_to sort" are the same name;
  * the WHOLE folder name must match ("new" does not match "Newcrons"); use
    "*" for any run of characters and "?" for one character ("to sort*").
  * Only folders from a scan root downwards are looked at (the scan root's own
    name counts), so a rule can't match a folder ABOVE what you scanned.
"""

from __future__ import annotations

import os
import re

KEEP = "keep"
SPARE = "spare"
MODES = (KEEP, SPARE)
MODE_LABELS = {KEEP: "Keep", SPARE: "Prefer to remove"}

_IGNORED = re.compile(r"[\s_\-]+")


def normalise(name):
    """Fold a folder name or pattern: no case, no spaces, "_" or "-"."""
    return _IGNORED.sub("", name).casefold()


def check_pattern(pattern):
    """Return None if pattern is usable, else a short reason it is not."""
    folded = normalise(pattern)
    if not folded:
        return "Type a folder name."
    if "/" in pattern or "\\" in pattern:
        return "Type one folder name, not a path (use Add Keep Folder... for a path)."
    if not folded.strip("*?"):
        return "That would match every folder. Add some letters of the name."
    return None


def _compile(pattern):
    parts = []
    for ch in normalise(pattern):
        if ch == "*":
            parts.append(".*")
        elif ch == "?":
            parts.append(".")
        else:
            parts.append(re.escape(ch))
    return re.compile("".join(parts) + r"\Z", re.DOTALL)


def encode(rules):
    """[(mode, pattern)] -> list of strings, for QSettings."""
    return [f"{mode}\t{pattern}" for mode, pattern in rules]


def decode(values):
    """Inverse of encode; silently drops entries that are not valid rules."""
    if isinstance(values, str):
        values = [values]
    rules = []
    for value in values or []:
        mode, sep, pattern = str(value).partition("\t")
        if sep and mode in MODES and check_pattern(pattern) is None:
            rules.append((mode, pattern))
    return rules


def _norm_path(path):
    return os.path.normcase(os.path.realpath(path))


class FolderRules:
    """A set of folder rules, evaluated against the folders of a scan.

    rules is a list of (mode, pattern); roots are the scan roots. match(path,
    mode) returns the first pattern of that mode matched by a folder holding
    path, or None. Results are cached per folder.
    """

    def __init__(self, rules=(), roots=()):
        self.rules = [(mode, pattern, _compile(pattern)) for mode, pattern in rules
                      if mode in MODES and check_pattern(pattern) is None]
        self.roots = sorted({_norm_path(r) for r in roots if r}, key=len, reverse=True)
        self._cache = {}

    def __bool__(self):
        return bool(self.rules)

    def has(self, mode):
        return any(m == mode for m, _, _ in self.rules)

    def _names(self, folder):
        """Folder names from the deepest scan root down to folder."""
        real = _norm_path(folder)
        for root in self.roots:
            if real == root or real.startswith(root.rstrip(os.sep) + os.sep):
                rest = real[len(root):].strip(os.sep)
                names = [os.path.basename(root)] if os.path.basename(root) else []
                return names + ([n for n in rest.split(os.sep) if n] if rest else [])
        return [n for n in real.split(os.sep) if n]

    def match_dir(self, folder, mode):
        key = (folder, mode)
        try:
            return self._cache[key]
        except KeyError:
            pass
        found = None
        if self.has(mode):
            names = [normalise(n) for n in self._names(folder)]
            for m, pattern, rx in self.rules:
                if m == mode and any(rx.match(n) for n in names):
                    found = pattern
                    break
        self._cache[key] = found
        return found

    def match(self, path, mode):
        return self.match_dir(os.path.dirname(os.path.abspath(path)), mode)

    def is_spare(self, path):
        """True if path is a "Prefer to remove" copy (and not kept by a rule)."""
        return bool(self.match(path, SPARE)) and not self.match(path, KEEP)

    def count_groups(self, groups):
        """{(mode, pattern): number of groups the rule makes a difference to}.

        A Keep rule counts groups with a copy inside a matching folder. A
        "Prefer to remove" rule counts only groups with copies both inside
        AND outside matching folders: when every copy is inside, it has no
        effect, so those groups are not counted.
        """
        counts = {(m, p): 0 for m, p, _ in self.rules}
        for group in groups:
            inside = set()
            outside = set()
            for f in group.get("files") or []:
                names = [normalise(n) for n in self._names_cached(f["folder"])]
                for m, p, rx in self.rules:
                    if any(rx.match(n) for n in names):
                        inside.add((m, p))
                    else:
                        outside.add((m, p))
            for key in inside:
                if key[0] == KEEP or key in outside:
                    counts[key] += 1
        return counts

    def _names_cached(self, folder):
        key = (folder, None)
        try:
            return self._cache[key]
        except KeyError:
            names = self._names(folder)
            self._cache[key] = names
            return names


if __name__ == "__main__":
    import tempfile

    assert normalise("_To Sort") == normalise("to_sort") == normalise("to-sort") == "tosort"
    assert check_pattern("") and check_pattern("  _ ") and check_pattern("*")
    assert check_pattern("a/b") and check_pattern("**?")
    assert check_pattern("_to sort") is None and check_pattern("to sort*") is None

    assert decode(encode([(SPARE, "_to sort"), (KEEP, "Painted")])) == [
        (SPARE, "_to sort"), (KEEP, "Painted")]
    assert decode(["bogus\tx", "keep\t", "spare", "keep\t*", "keep\tok"]) == [(KEEP, "ok")]
    assert decode("spare\tnew") == [(SPARE, "new")]
    assert decode(None) == []

    with tempfile.TemporaryDirectory() as td:
        td = os.path.realpath(td)
        root = os.path.join(td, "STL Library")
        rules = FolderRules([(SPARE, "to_sort"), (KEEP, "Painted"), (SPARE, "new*")],
                            roots=[root])
        f = lambda *p: os.path.join(root, *p, "x.stl")
        # forgiving spelling, whole names only
        assert rules.match(f("Tau", "_to sort"), SPARE) == "to_sort"
        assert rules.match(f("Tau", "TO-SORT", "deep", "deeper"), SPARE) == "to_sort"
        assert rules.match(f("Tau", "_to sorted"), SPARE) is None
        assert rules.match(f("Tau", "Parts"), SPARE) is None
        assert rules.match(f("Necrons"), SPARE) is None, "'new*' must not match Necrons"
        assert rules.match(f("New Stuff"), SPARE) == "new*"
        assert rules.match(f("Tau", "painted"), KEEP) == "Painted"
        assert rules.match(f("Tau", "painted"), SPARE) is None
        # folders above the scan root never count; the root itself does
        above = FolderRules([(KEEP, "tmp*")], roots=[root])
        assert os.path.basename(td).startswith("tmp"), "test assumes tempfile's tmpXXXX name"
        assert above.match(f("Tau"), KEEP) is None, "a folder above the scan root matched"
        assert FolderRules([(KEEP, "tmp*")]).match(f("Tau"), KEEP) == "tmp*", "no roots: whole path"
        sorted_root = os.path.join(td, "_to sort")
        own = FolderRules([(SPARE, "to sort")], roots=[sorted_root])
        assert own.match(os.path.join(sorted_root, "a.stl"), SPARE) == "to sort"
        above2 = FolderRules([(SPARE, "to sort")], roots=[os.path.join(sorted_root, "inner")])
        assert above2.match(os.path.join(sorted_root, "inner", "a.stl"), SPARE) is None
        # a copy matched by both kinds is kept, not spare
        both = FolderRules([(SPARE, "_to sort"), (KEEP, "Painted")], roots=[root])
        assert not both.is_spare(f("_to sort", "Painted"))
        assert both.is_spare(f("_to sort"))
        # counts per rule
        groups = [
            {"files": [{"folder": os.path.join(root, "Tau", "_to sort"), "name": "a"},
                       {"folder": os.path.join(root, "Tau", "Parts"), "name": "a"}]},
            {"files": [{"folder": os.path.join(root, "Orks", "To Sort"), "name": "b"},
                       {"folder": os.path.join(root, "Orks", "To Sort", "x"), "name": "b"}]},
            {"files": [{"folder": os.path.join(root, "Orks"), "name": "c"},
                       {"folder": os.path.join(root, "Tau"), "name": "c"}]},
        ]
        counts = rules.count_groups(groups)
        # group 2 has every copy in a to-sort folder: the rule decides nothing there
        assert counts[(SPARE, "to_sort")] == 1 and counts[(KEEP, "Painted")] == 0, counts
        groups[2]["files"][0]["folder"] = os.path.join(root, "Orks", "Painted")
        assert rules.count_groups(groups)[(KEEP, "Painted")] == 1
        assert not FolderRules() and FolderRules([(KEEP, "a")])
    print("folder_rules self-test OK")
