"""Usage tracing for the duplicate file finder.

Standard library only. No Qt imports.

For a list of files, collect EVIDENCE that something depends on them:

  strength "hard"  - open in a running program, a symlink points at it, owned
                     by a system package, tracked by git, flatpak/snap data
  strength "fuzzy" - its name is mentioned in a nearby text file (HTML, JSON,
                     scripts, configs...), or it sits untracked in a git work tree
  strength "info"  - good to know, but not a reason to keep it (hard links)

No evidence does NOT prove a file is unused: references inside binaries,
databases or archives, names built at run time and other users' processes are
invisible here. Evidence can only add reasons to keep a file.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import threading
from typing import Callable, Optional
from urllib.parse import unquote

from scanner import PROJECT_MARKERS

# Text-like files whose contents are searched for file names.
TEXT_EXTS = {
    ".html", ".htm", ".xhtml", ".css", ".scss", ".less", ".js", ".mjs", ".cjs",
    ".jsx", ".ts", ".tsx", ".json", ".xml", ".svg", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".md", ".rst", ".txt", ".py", ".sh", ".bash",
    ".qml", ".ui", ".desktop", ".cmake", ".in", ".c", ".h", ".cpp", ".hpp",
    ".cc", ".rs", ".go", ".java", ".kt", ".php", ".rb", ".pl", ".lua", ".csv",
    ".plist", ".service", ".rc", ".qrc", ".pro", ".mk", ".gradle",
}
TEXT_NAMES = {"Makefile", "CMakeLists.txt", "Dockerfile", "Jenkinsfile"}

# Names too common to trust a bare mention ("index.html" appears everywhere).
# For these, and for very short names, only a path-like mention counts.
GENERIC_NAMES = {
    "index.html", "index.htm", "index.js", "index.css", "readme.md",
    "readme.txt", "readme", "license", "license.txt", "license.md",
    "main.py", "main.js", "__init__.py", "setup.py", "config.json",
    "settings.json", "package.json", "manifest.json", "favicon.ico",
    "icon.png", "logo.png", "test.txt", "notes.txt", "data.json", "data.csv",
    "output.txt", "untitled.txt", "style.css", "script.js", "app.js",
}

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".cache"}
SYSTEM_PREFIXES = ("/usr/", "/bin/", "/sbin/", "/lib/", "/lib32/", "/lib64/",
                   "/etc/", "/opt/", "/var/", "/snap/")

MAX_INDEX_FILES = 4000
MAX_INDEX_FILE_SIZE = 1_000_000
MAX_INDEX_BYTES = 32 * 1024 * 1024
MAX_LEVELS_UP = 3
WALK_CAP = 400_000
MAX_SOURCES = 3

_STRICT = re.compile(rb"[^\s\"'()<>=,;|\[\]{}`]+")
_LOOSE = re.compile(rb"[^\"'()<>=,;|\[\]{}`/\r\n]+")
# A loose (space-containing) segment only counts as a file name when it ends
# in an extension-like tail. Without this, every sentence fragment with
# spaces ("bare a.txt here") was indexed as a name: false-positive-prone.
# The cost: a spaced file name WITHOUT an extension ("Project Plan") is no
# longer found by the loose pass — acceptable, the strict pass still covers
# slash-free single tokens.
_EXT_TAIL = re.compile(rb"\.[A-Za-z0-9]{1,8}$")

# --- per-process caches ----------------------------------------------------
# trace_files builds a fresh TraceContext per click, so the expensive walks
# (symlink/hard-link search over the whole root, the text-file name index)
# used to run again for EVERY trace. They are cached per process, keyed by
# the inputs the result depends on, plus a cheap mtime/size stamp of the
# walked folders so a changed folder invalidates its entry. The stamp only
# sees DIRECT children of the folders (a deep edit does not change their
# mtime), so a cached walk is a short-lived snapshot, not a live index.
# Worst case under two concurrent traces: both walk once and one result
# wins; values are fully built before they enter the cache.
_LINK_CACHE: dict[tuple, tuple] = {}
_INDEX_CACHE: dict[tuple, tuple] = {}
_CACHE_MAX = 64  # entries per cache; a session traces few folders


def _cache_put(cache: dict, key, value) -> None:
    """Store a cache entry, clearing the cache when it overflows (_CACHE_MAX)."""
    if len(cache) >= _CACHE_MAX:
        cache.clear()
    cache[key] = value


def _ev(kind: str, strength: str, detail: str, source: Optional[str] = None) -> dict:
    return {"kind": kind, "strength": strength, "detail": detail, "source": source}


def _under(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def is_generic(name: str) -> bool:
    """True for names where a bare mention is not trustworthy evidence."""
    stem = os.path.splitext(name)[0]
    return name.lower() in GENERIC_NAMES or len(stem) < 6


class _Index:
    """Names mentioned inside the text files below one folder."""

    def __init__(self) -> None:
        self.plain: dict[str, list[str]] = {}      # any mention
        self.pathlike: dict[str, list[str]] = {}   # mentioned with a '/' in front
        self.files = 0
        self.truncated = False

    @staticmethod
    def _add(table: dict, key: str, source: str) -> None:
        sources = table.setdefault(key, [])
        if len(sources) < MAX_SOURCES and source not in sources:
            sources.append(source)

    def add_text(self, data: bytes, source: str) -> None:
        for m in _STRICT.finditer(data):
            token = m.group()
            base = token.rsplit(b"/", 1)[-1].rstrip(b".:!?")
            if not 3 <= len(base) <= 255:
                continue
            names = {base.decode("utf-8", "ignore")}
            if b"%" in base:
                names.add(unquote(base.decode("utf-8", "ignore")))
            for key in names:
                self._add(self.plain, key, source)
                if b"/" in token:
                    self._add(self.pathlike, key, source)
        for m in _LOOSE.finditer(data):  # names that contain spaces
            seg = m.group().strip().rstrip(b".:!?")
            if b" " in seg and 3 <= len(seg) <= 255 and _EXT_TAIL.search(seg):
                self._add(self.plain, seg.decode("utf-8", "ignore"), source)


class TraceContext:
    """Shared, lazily built lookups used while tracing many files."""

    def __init__(self, roots=(), cancel_flag: Optional[threading.Event] = None,
                 extra_link_roots=None) -> None:
        self.roots = [os.path.realpath(r) for r in roots if r]
        self.cancel_flag = cancel_flag
        self.notes: list[str] = []
        self._home = os.path.realpath(os.path.expanduser("~"))
        if extra_link_roots is None:
            extra_link_roots = [
                os.path.join(self._home, p)
                for p in (".config", ".local/share", ".local/bin", "Desktop")
            ]
        self._extra_link_roots = [
            r for r in extra_link_roots
            if os.path.isdir(r) and not any(_under(os.path.realpath(r), x) for x in self.roots)
        ]
        self._open: Optional[dict] = None
        self._mapped: dict[str, set] = {}
        self._indexes: dict[str, _Index] = {}
        self._git: dict[str, Optional[set]] = {}
        self._git_dir_cache: dict[str, Optional[str]] = {}
        self._markers: dict[str, bool] = {}

    def cancelled(self) -> bool:
        return self.cancel_flag is not None and self.cancel_flag.is_set()

    # --- open files -------------------------------------------------------

    @staticmethod
    def _proc_name(pid: str) -> str:
        try:
            with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as f:
                return f.read().strip() or "?"
        except OSError:
            return "?"

    def _open_map(self) -> dict:
        if self._open is not None:
            return self._open
        opened: dict = {}
        unreadable = 0
        try:
            pids = [p for p in os.listdir("/proc") if p.isdigit()]
        except OSError:
            pids = []
            self.notes.append("open-file check unavailable (no /proc)")
        for pid in pids:
            if self.cancelled():
                break
            fd_dir = f"/proc/{pid}/fd"
            try:
                fds = os.listdir(fd_dir)
            except OSError:
                unreadable += 1
                continue
            for fd in fds:
                try:
                    st = os.stat(f"{fd_dir}/{fd}")
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    opened.setdefault((st.st_dev, st.st_ino), set()).add(pid)
            try:
                with open(f"/proc/{pid}/maps", "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        parts = line.split(None, 5)
                        if len(parts) == 6 and parts[5].startswith("/"):
                            self._mapped.setdefault(parts[5].strip(), set()).add(pid)
            except OSError:
                pass
        if unreadable:
            self.notes.append(
                f"{unreadable} processes could not be inspected (other users): the "
                "open-file check only covers your own programs"
            )
        self._open = opened
        return opened

    # --- symlinks and hard links -----------------------------------------

    @staticmethod
    def _folder_stamps(folders) -> tuple:
        """Cheap validity stamp for a cached walk: (path, mtime_ns, size) per
        folder. Catches changes to a folder's DIRECT children only; deeper
        edits are invisible until the stamp is re-checked (documented
        staleness window of the per-process caches)."""
        stamps = []
        for folder in folders:
            try:
                st = os.stat(folder)
                stamps.append((folder, st.st_mtime_ns, st.st_size))
            except OSError:
                stamps.append((folder, None, None))
        return tuple(stamps)

    def _link_maps(self) -> tuple:
        """(symlinks, hardlinks) found under the scan roots.

        Expensive: two stats per entry over the ENTIRE scan root (up to
        WALK_CAP entries), so the result is cached per process keyed by the
        walked folders plus an mtime/size stamp. Only COMPLETE walks are
        cached (a cancelled trace must not poison the cache); the truncation
        note travels with the cached result and is re-added per context.
        """
        walk_roots = tuple(self.roots) + tuple(self._extra_link_roots)
        stamp = self._folder_stamps(walk_roots)
        hit = _LINK_CACHE.get(walk_roots)
        if hit is not None and hit[0] == stamp:
            symlinks, hardlinks, note = hit[1]
            if note:
                self.notes.append(note)
            return symlinks, hardlinks

        symlinks: dict[str, list[str]] = {}
        hardlinks: dict[tuple, list[str]] = {}
        note: Optional[str] = None
        count = 0
        stack = list(self.roots) + list(self._extra_link_roots)
        while stack and not self.cancelled():
            current = stack.pop()
            try:
                it = os.scandir(current)
            except OSError:
                continue
            with it:
                for entry in it:
                    count += 1
                    if count > WALK_CAP:
                        note = (
                            f"symlink search stopped after {WALK_CAP} entries (incomplete)"
                        )
                        self.notes.append(note)
                        stack.clear()
                        break
                    try:
                        if entry.is_symlink():
                            real = os.path.realpath(entry.path)
                            # A link to "/" (Wine's z: drive), /home or your home
                            # folder is a parent of everything: not evidence.
                            if os.path.isdir(real) and self._too_broad(real):
                                continue
                            symlinks.setdefault(real, []).append(entry.path)
                        elif entry.is_dir(follow_symlinks=False):
                            # Hidden folders (Steam/Wine prefixes, caches...) are
                            # not walked; the useful ones are in _extra_link_roots.
                            if entry.name not in SKIP_DIRS and not entry.name.startswith("."):
                                stack.append(entry.path)
                        else:
                            st = entry.stat(follow_symlinks=False)
                            if st.st_nlink > 1 and stat.S_ISREG(st.st_mode):
                                hardlinks.setdefault((st.st_dev, st.st_ino), []).append(entry.path)
                    except OSError:
                        continue
        if self.cancelled():
            return symlinks, hardlinks  # partial walk: usable now, never cached
        _cache_put(_LINK_CACHE, walk_roots, (stamp, (symlinks, hardlinks, note)))
        return symlinks, hardlinks

    # --- packages ----------------------------------------------------------

    def package_owners(self, paths) -> dict[str, str]:
        """Return {real path: "pkg1, pkg2"} for system paths owned by a dpkg package."""
        wanted = sorted({
            os.path.realpath(p) for p in paths
            if os.path.realpath(p).startswith(SYSTEM_PREFIXES)
        })
        owners: dict[str, str] = {}
        for i in range(0, len(wanted), 200):
            if self.cancelled():
                break
            chunk = wanted[i:i + 200]
            try:
                out = subprocess.run(
                    ["dpkg", "-S", "--"] + chunk,
                    capture_output=True, text=True, timeout=30,
                ).stdout
            except (OSError, subprocess.SubprocessError):
                self.notes.append("package ownership check unavailable (no dpkg)")
                break
            for line in out.splitlines():
                names, sep, path = line.rpartition(": ")
                if sep and path.strip():
                    owners[os.path.realpath(path.strip())] = names.strip()
        return owners

    # --- git ---------------------------------------------------------------

    def _has_marker(self, folder: str) -> bool:
        if folder not in self._markers:
            self._markers[folder] = any(
                os.path.lexists(os.path.join(folder, m)) for m in PROJECT_MARKERS
            )
        return self._markers[folder]

    def _repo_for(self, folder: str) -> Optional[str]:
        if folder in self._git_dir_cache:
            return self._git_dir_cache[folder]
        d, found = folder, None
        while True:
            if os.path.lexists(os.path.join(d, ".git")):
                found = d
                break
            up = os.path.dirname(d)
            if up == d:
                break
            d = up
        self._git_dir_cache[folder] = found
        return found

    def _tracked(self, repo: str) -> Optional[set]:
        if repo not in self._git:
            try:
                out = subprocess.run(
                    ["git", "-C", repo, "ls-files", "-z"],
                    capture_output=True, timeout=30,
                ).stdout
                self._git[repo] = {
                    p.decode("utf-8", "surrogateescape") for p in out.split(b"\0") if p
                }
            except (OSError, subprocess.SubprocessError):
                self._git[repo] = None
        return self._git[repo]

    # --- name references ----------------------------------------------------

    def _too_broad(self, folder: str) -> bool:
        return (
            folder == self._home
            or os.path.dirname(folder) == folder
            or folder in ("/home", "/usr", "/opt", "/var", "/mnt", "/media", "/etc")
        )

    def _search_top(self, real: str) -> str:
        folder = os.path.dirname(real)
        root = None
        for r in self.roots:
            if _under(real, r) and (root is None or len(r) > len(root)):
                root = r
        top = folder
        for _ in range(MAX_LEVELS_UP):
            if top == root or self._has_marker(top):
                break
            up = os.path.dirname(top)
            if self._too_broad(up) or (root is not None and not _under(up, root)):
                break
            top = up
        return top

    def _index_for(self, top: str) -> _Index:
        """Names mentioned inside the text files below `top`.

        Expensive: walks the folder and reads up to MAX_INDEX_BYTES through
        two regex passes, so completed indexes are cached per process keyed
        by (top, shallow) plus an mtime/size stamp of `top`. A cancelled
        (partial) index is reused inside this context only, never cached.
        """
        if top in self._indexes:
            return self._indexes[top]
        shallow = self._too_broad(top)  # e.g. the home folder: own files only
        key = (top, shallow)
        stamp = self._folder_stamps((top,))
        hit = _INDEX_CACHE.get(key)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        index = _Index()
        total = 0
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames[:] = [] if shallow else [d for d in dirnames if d not in SKIP_DIRS]
            for name in filenames:
                if self.cancelled():
                    break
                if os.path.splitext(name)[1].lower() not in TEXT_EXTS and name not in TEXT_NAMES:
                    continue
                if index.files >= MAX_INDEX_FILES or total >= MAX_INDEX_BYTES:
                    index.truncated = True
                    break
                full = os.path.join(dirpath, name)
                try:
                    if os.path.islink(full) or os.path.getsize(full) > MAX_INDEX_FILE_SIZE:
                        continue
                    with open(full, "rb") as f:
                        data = f.read()
                except OSError:
                    continue
                if b"\0" in data[:4096]:
                    continue
                index.files += 1
                total += len(data)
                index.add_text(data, full)
            else:
                continue
            break
        self._indexes[top] = index
        if not self.cancelled():
            _cache_put(_INDEX_CACHE, key, (stamp, index))
        return index

    # --- the trace itself ---------------------------------------------------

    def trace(self, path: str, owners: Optional[dict] = None) -> list[dict]:
        """Return the list of evidence dicts for one file (empty = none found)."""
        evidence: list[dict] = []
        try:
            real = os.path.realpath(path)
            st = os.stat(path)
        except OSError:
            return [_ev("missing", "info", "file no longer exists")]

        # Open in a running program.
        for pid in sorted(self._open_map().get((st.st_dev, st.st_ino), ())):
            evidence.append(_ev("open", "hard", f"open in {self._proc_name(pid)} (pid {pid})"))
        for mapped in (path, real):
            for pid in sorted(self._mapped.get(mapped, ())):
                evidence.append(_ev("open", "hard", f"in use by {self._proc_name(pid)} (pid {pid}), memory-mapped"))

        # Symlinks pointing at it (or at a folder above it).
        symlinks, hardlinks = self._link_maps()
        probe, seen_link = real, False
        while True:
            for link in symlinks.get(probe, ())[:3]:
                what = "this file" if probe == real else f"its folder {probe}"
                evidence.append(_ev("symlink", "hard", f"symlink {link} points to {what}", link))
                seen_link = True
            up = os.path.dirname(probe)
            if up == probe or seen_link:
                break
            probe = up

        # Hard links (informational: another name keeps the data alive).
        if st.st_nlink > 1:
            others = [p for p in hardlinks.get((st.st_dev, st.st_ino), []) if p != path]
            if others:
                evidence.append(_ev("hardlink", "info", f"also reachable as {others[0]}"
                                    + (f" (+{len(others) - 1} more)" if len(others) > 1 else ""), others[0]))
            else:
                evidence.append(_ev("hardlink", "info", f"has {st.st_nlink} hard links (others outside the scanned folders)"))

        # System package / flatpak / snap.
        if owners is not None and real in owners:
            evidence.append(_ev("package", "hard", f"installed by package {owners[real]}"))
        if "/.var/app/" in real:
            evidence.append(_ev("flatpak", "hard", "Flatpak application data"))
        if real.startswith("/snap/") or real.startswith(os.path.join(self._home, "snap") + os.sep):
            evidence.append(_ev("snap", "hard", "Snap application data"))

        # Git.
        repo = self._repo_for(os.path.dirname(real))
        if repo:
            tracked = self._tracked(repo)
            rel = os.path.relpath(real, repo).replace(os.sep, "/")
            if tracked is not None and rel in tracked:
                evidence.append(_ev("git", "hard", f"tracked by git ({repo})"))
            else:
                evidence.append(_ev("git", "fuzzy", f"inside git work tree {repo} (not tracked)"))

        # Mentioned by name in nearby text files.
        name = os.path.basename(real)
        orig_name = os.path.basename(path)
        index = self._index_for(self._search_top(real))
        for candidate in {name, orig_name}:
            table = index.pathlike if is_generic(candidate) else index.plain
            sources = [s for s in table.get(candidate, ()) if os.path.realpath(s) != real]
            if sources:
                evidence.append(_ev(
                    "reference", "fuzzy",
                    f"name mentioned in {sources[0]}"
                    + (f" (+{len(sources) - 1} more)" if len(sources) > 1 else ""),
                    sources[0],
                ))
                break
        if index.truncated and not any(e["kind"] == "reference" for e in evidence):
            self.notes.append("name search was cut short in a large folder (incomplete)")
        return evidence


def trace_files(
    paths,
    roots=(),
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_flag: Optional[threading.Event] = None,
    extra_link_roots=None,
) -> tuple[dict, list]:
    """Trace every path. Returns ({path: [evidence...]}, notes).

    progress_cb(done, total, path) is called after each file. On cancel the
    result holds the files traced so far.

    Every call builds a fresh TraceContext, but the two expensive walks
    (symlink/hard-link search, name index) are cached per process, keyed by
    the walked folders plus an mtime/size stamp (_LINK_CACHE / _INDEX_CACHE),
    so repeated traces of the same folders reuse them.
    """
    paths = list(dict.fromkeys(paths))
    ctx = TraceContext(roots, cancel_flag, extra_link_roots)
    owners = ctx.package_owners(paths)
    results: dict = {}
    total = len(paths)
    for i, path in enumerate(paths, start=1):
        if ctx.cancelled():
            break
        results[path] = ctx.trace(path, owners)
        if progress_cb is not None:
            progress_cb(i, total, path)
    return results, sorted(set(ctx.notes))


def summarize(evidence: list[dict]) -> str:
    """One-line summary of a file's evidence for a table cell."""
    if not evidence:
        return "no evidence found"
    return "; ".join(e["detail"] for e in evidence if e["strength"] != "info") or \
        "; ".join(e["detail"] for e in evidence)


def strongest(evidence: list[dict]) -> str:
    """'hard', 'fuzzy', 'info' or 'none' for a file's evidence list."""
    for level in ("hard", "fuzzy", "info"):
        if any(e["strength"] == level for e in evidence):
            return level
    return "none"


def safe_entries(results: dict, roots=(), protect_folders: bool = True) -> tuple[set, set]:
    """Turn trace results into safe-list additions: (files, folders).

    Hard evidence protects the file itself. Fuzzy evidence protects the
    file's whole folder (protect_folders) because identical-looking siblings
    are almost always needed by the same program, or just the file otherwise.
    A folder that is a scan root, or above one, is never added whole (that
    would protect everything): the file is protected instead.
    """
    root_set = [os.path.realpath(r) for r in roots if r]
    files: set = set()
    folders: set = set()
    for path, evidence in results.items():
        for e in evidence:
            if e["strength"] == "hard":
                files.add(path)
            elif e["strength"] == "fuzzy":
                folder = os.path.dirname(path)
                too_wide = any(
                    _under(r, os.path.realpath(folder)) for r in root_set
                )
                if protect_folders and not too_wide:
                    folders.add(folder)
                else:
                    files.add(path)
    return files, folders


if __name__ == "__main__":
    import shutil
    import tempfile

    tmp = os.path.realpath(tempfile.mkdtemp())
    try:
        def write(rel, data=b"x"):
            full = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(data)
            return full

        app = os.path.join(tmp, "app")
        icon = write("app/static/wall_extrusion_multiplier.png")
        generic = write("app/static/a.txt")
        generic2 = write("app/static/other/notes.txt")
        orphan = write("app/static/never_mentioned_file.png")
        spaced = write("app/static/my holiday photo.jpg")
        write("app/index.html",
              b'<img src="static/wall_extrusion_multiplier.png"> '
              b"<img src='static/my holiday photo.jpg'> bare a.txt here "
              b"and ./static/other/notes.txt there")
        open(os.path.join(app, "package.json"), "w").close()

        real_link_target = write("data/target.bin")
        os.symlink(real_link_target, os.path.join(tmp, "data", "alias"))
        os.symlink("/", os.path.join(tmp, "data", "z_drive"))  # Wine-style link to "/"
        os.symlink(os.path.expanduser("~"), os.path.join(tmp, "data", "home_link"))
        hard_a = write("hl/one.bin", b"hardlinked")
        os.link(hard_a, os.path.join(tmp, "hl", "two.bin"))
        plain = write("plain/just_a_photo_unreferenced.jpg")

        opened = write("open/in_use_by_this_process.dat")
        keep_open = open(opened, "rb")

        events = []
        paths = [icon, generic, generic2, orphan, spaced, real_link_target,
                 hard_a, plain, opened]
        res, notes = trace_files(paths, roots=[tmp], extra_link_roots=[],
                                 progress_cb=lambda d, t, p: events.append((d, t)))
        kinds = lambda p: {(e["kind"], e["strength"]) for e in res[p]}

        assert ("reference", "fuzzy") in kinds(icon), res[icon]
        assert res[icon][0]["source"].endswith("index.html")
        assert ("reference", "fuzzy") in kinds(spaced), "names with spaces must match"
        assert ("reference", "fuzzy") not in kinds(generic), "bare mention of a generic name must not count"
        assert ("reference", "fuzzy") in kinds(generic2), "path-like mention of a generic name counts"
        assert ("reference", "fuzzy") not in kinds(orphan), res[orphan]
        assert ("symlink", "hard") in kinds(real_link_target), res[real_link_target]
        assert ("hardlink", "info") in kinds(hard_a), res[hard_a]
        assert res[plain] == [], res[plain]
        assert ("open", "hard") in kinds(opened), res[opened]
        assert events[-1] == (len(paths), len(paths)), events[-1]
        keep_open.close()
        res2, _ = trace_files([opened], roots=[tmp], extra_link_roots=[])
        assert ("open", "hard") not in {(e["kind"], e["strength"]) for e in res2[opened]}, "closed file must not be 'open'"

        # strongest / summarize
        assert strongest(res[icon]) == "fuzzy" and strongest(res[plain]) == "none"
        assert strongest(res[real_link_target]) == "hard"
        assert summarize(res[plain]) == "no evidence found"

        # --- per-process caches: repeated traces reuse the expensive walks ---
        ctx1 = TraceContext(roots=[tmp], extra_link_roots=[])
        links1 = ctx1._link_maps()
        assert len(_LINK_CACHE) == 1, list(_LINK_CACHE)
        ctx2 = TraceContext(roots=[tmp], extra_link_roots=[])
        links2 = ctx2._link_maps()
        assert links2[0] is links1[0] and links2[1] is links1[1], "the walk must be reused"
        # the name index is cached the same way (across TraceContexts)
        top = ctx2._search_top(real_link_target)
        idx1 = ctx2._index_for(top)
        ctx3 = TraceContext(roots=[tmp], extra_link_roots=[])
        assert ctx3._index_for(top) is idx1, "the index must be reused"
        # stamp invalidation: changing a DIRECT child of the root re-walks it
        write("cache_probe.txt")
        links3 = ctx2._link_maps()
        assert links3[0] is not links1[0], "a changed folder must invalidate the cached walk"

        # safe_entries: hard -> file, fuzzy -> folder (or file when too wide)
        files, folders = safe_entries(res, roots=[tmp])
        assert real_link_target in files
        assert os.path.dirname(icon) in folders and icon not in files
        assert plain not in files and os.path.dirname(plain) not in folders
        files2, folders2 = safe_entries(res, roots=[tmp], protect_folders=False)
        assert icon in files2 and not folders2
        # a fuzzy hit directly in a scan root must not protect the whole root
        files3, folders3 = safe_entries(res, roots=[os.path.dirname(icon)])
        assert icon in files3 and os.path.dirname(icon) not in folders3

        # cancellation returns partial results without raising
        flag = threading.Event()
        flag.set()
        part, _ = trace_files(paths, roots=[tmp], cancel_flag=flag, extra_link_roots=[])
        assert part == {}, part

        # git: tracked files are hard evidence; untracked files in a work tree are fuzzy
        if subprocess.run(["git", "--version"], capture_output=True).returncode == 0:
            repo = os.path.join(tmp, "repo")
            tracked_file = write("repo/tracked_resource_file.png")
            untracked_file = write("repo/untracked_build_output.png")
            subprocess.run(["git", "-C", repo, "init", "-q"], check=True)
            subprocess.run(["git", "-C", repo, "add", "tracked_resource_file.png"], check=True)
            g, _ = trace_files([tracked_file, untracked_file], roots=[tmp], extra_link_roots=[])
            assert ("git", "hard") in {(e["kind"], e["strength"]) for e in g[tracked_file]}, g[tracked_file]
            assert ("git", "fuzzy") in {(e["kind"], e["strength"]) for e in g[untracked_file]}, g[untracked_file]

        # packages: a system binary is owned by a dpkg package (skipped without dpkg)
        if subprocess.run(["which", "dpkg"], capture_output=True).returncode == 0:
            pk, _ = trace_files(["/bin/ls"], roots=[], extra_link_roots=[])
            assert ("package", "hard") in {(e["kind"], e["strength"]) for e in pk["/bin/ls"]}, pk
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("TRACING SELFTEST OK")
