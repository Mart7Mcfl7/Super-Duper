"""Look inside .zip, .rar and .7z archives for files you already have.

Standard library + blake3. No Qt imports.

What it finds (find_archive_matches):
  * extracted - an archive whose every file is also on disk as a loose file
                ("this zip is already unpacked in Tau/Parts");
  * same      - archives holding exactly the same files (names inside may
                differ), even when the archive files themselves differ;
  * inside    - an archive whose files are all inside one BIGGER archive;
  * partial   - two archives sharing many files. Shown for information
                only: nothing there can be selected.

How it decides, and why it is safe to trash on it:
  1. Each archive's table of contents is read: names, sizes and the CRC32
     checksum every zip/rar/7z stores per file. Nothing is unpacked, so this
     is quick even on a network share.
  2. Size + CRC32 picks the CANDIDATES. CRC32 is only 32 bits, so it is a
     strong hint, never proof.
  3. Every candidate is then checked byte for byte: each file inside the
     archive is unpacked IN MEMORY (never to disk) and hashed with BLAKE3,
     and so is every loose file it is compared with. Only matches that pass
     this check are returned for trashing. Partial overlaps are the one
     exception: they are hints only and never selectable.

Reading archives:
  * .zip uses Python's own zipfile (no extra tools) for the common
    compression types; anything else goes to 7-Zip if there is one.
  * .rar and .7z need the 7-Zip program, run as a SEPARATE program (never
    linked into this GPL app). The portable app bundles the official 7-Zip
    build and sets SUPERDUPER_7ZIP; otherwise 7zz / 7zzs / 7z / 7za on PATH is
    used. Distro builds of 7-Zip often have RAR removed: find_7zip() checks
    what the found program can actually read.
  * Password-protected archives and archives split into parts are listed as
    "cannot check" and are never offered for trashing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

import blake3

ARCHIVE_KINDS = {".zip": "zip", ".rar": "rar", ".7z": "7z"}
ENV_TOOL = "SUPERDUPER_7ZIP"
ZIP_METHODS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}
PARTIAL_MIN_SIZE = 4096      # files smaller than this never count towards a partial overlap
PARTIAL_MIN_SHARED = 3       # ...and a pair must share at least this many of them
PARTIAL_MIN_FRACTION = 0.5   # ...making up at least half of the smaller archive
PARTIAL_MAX_PAIRS = 300
CACHE_VERSION = 1
FLUSH_EVERY = 200            # cache rows written per batch
_CHUNK = 1 << 20
_WORKERS = 4


class ArchiveError(Exception):
    """An archive could not be read or checked."""


# --- the 7-Zip program ------------------------------------------------------

@dataclass
class Tool:
    path: str
    formats: frozenset   # lower-case format names from "7zz i": "zip", "rar", "rar5", "7z", ...

    def reads(self, kind: str) -> bool:
        return kind in self.formats


_tool_lock = threading.Lock()
_tool_cache: dict = {}


def _formats(path: str) -> frozenset | None:
    try:
        out = subprocess.run([path, "i"], capture_output=True, text=True, timeout=20,
                             stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    names = set()
    in_formats = False
    for line in out.splitlines():
        if line.strip() == "Formats:":
            in_formats = True
            continue
        if in_formats:
            if not line.strip():
                break
            parts = line.split()
            # "   C...F..........c.a.m+..  zip      zip z01 ..." -> flags, name, exts
            if len(parts) >= 2:
                names.add(parts[1].lower())
    return frozenset(names) if names else None


def find_7zip(refresh: bool = False) -> Tool | None:
    """The best 7-Zip program available: one that reads RAR if any does."""
    with _tool_lock:
        if "tool" in _tool_cache and not refresh:
            return _tool_cache["tool"]
        candidates = []
        env = os.environ.get(ENV_TOOL)
        if env:
            candidates.append(env)
        for name in ("7zz", "7zzs", "7z", "7za"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
        best = None
        seen = set()
        for path in candidates:
            real = os.path.realpath(path)
            if real in seen or not os.access(real, os.X_OK):
                continue
            seen.add(real)
            formats = _formats(path)
            if not formats:
                continue
            tool = Tool(path, formats)
            if best is None or (tool.reads("rar") and not best.reads("rar")):
                best = tool
            if best.reads("rar") and best.reads("7z"):
                break
        _tool_cache["tool"] = best
        return best


def support_note(tool: Tool | None) -> str:
    """One line for the user about which archive types can be checked."""
    if tool is None:
        return ("Only .zip files can be checked: .rar and .7z need the 7-Zip program "
                "(the portable app includes it; otherwise install 7-Zip).")
    missing = [k for k in ("rar", "7z") if not tool.reads(k)]
    if missing:
        return (f"The 7-Zip found ({tool.path}) cannot read "
                + " or ".join("." + k for k in missing)
                + " files (some Linux distributions remove RAR support); those are skipped.")
    return ""


# --- reading archives ---------------------------------------------------------

@dataclass
class Entry:
    name: str           # path inside the archive
    size: int
    crc: int | None     # CRC32 from the table of contents (None = not stored)


@dataclass
class Listing:
    path: str
    kind: str
    size: int = 0
    mtime: float = 0.0
    entries: list = field(default_factory=list)
    problem: str = ""   # non-empty = cannot be checked (password, split, no tool, damaged)
    via_7zip: bool = False

    def data_entries(self):
        """The entries that hold data (empty files carry nothing to lose)."""
        return [e for e in self.entries if e.size > 0]


def kind_of(path: str) -> str | None:
    return ARCHIVE_KINDS.get(os.path.splitext(path)[1].lower())


def _list_zip(path: str, listing: Listing) -> bool:
    """Fill listing from Python's zipfile; False = hand it to 7-Zip instead."""
    try:
        with zipfile.ZipFile(path) as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, OSError, ValueError) as exc:
        listing.problem = f"cannot be read ({exc})"
        return True
    if any(i.flag_bits & 0x1 for i in infos):
        listing.problem = "password protected"
        return True
    if any(i.compress_type not in ZIP_METHODS for i in infos):
        return False
    listing.entries = [Entry(i.filename, i.file_size, i.CRC) for i in infos]
    return True


def _run_list(tool: Tool, path: str) -> str:
    try:
        proc = subprocess.run(
            [tool.path, "l", "-slt", "-ba", "-p-", "-sccUTF-8", "--", path],
            capture_output=True, timeout=600, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ArchiveError(f"7-Zip could not be run ({exc})") from exc
    text = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    if proc.returncode != 0:
        low = (err + text).lower()
        if "password" in low or "encrypted" in low:
            raise ArchiveError("password protected")
        msg = next((ln.strip() for ln in err.splitlines() if ln.strip()), "unknown error")
        raise ArchiveError(f"cannot be read ({msg})")
    return text


def _parse_slt(text: str):
    """Blocks of "Key = value" lines from 7-Zip's technical listing."""
    block: dict = {}
    for line in text.splitlines() + [""]:
        if not line.strip():
            if block:
                yield block
                block = {}
            continue
        key, sep, value = line.partition(" = ")
        if sep:
            block[key.strip()] = value
        elif line.endswith(" ="):
            block[line[:-2].strip()] = ""


def _list_7zip(tool: Tool, path: str, listing: Listing) -> None:
    listing.via_7zip = True
    try:
        text = _run_list(tool, path)
    except ArchiveError as exc:
        listing.problem = str(exc)
        return
    entries = []
    for block in _parse_slt(text):
        if "Path" not in block:
            continue
        if block.get("Folder") == "+" or "D" in block.get("Attributes", "").split(" ")[0][:1]:
            continue
        if block.get("Encrypted") == "+":
            listing.problem = "password protected"
            return
        if block.get("Split Before") == "+" or block.get("Split After") == "+":
            listing.problem = "split into several parts"
            return
        try:
            size = int(block.get("Size") or 0)
        except ValueError:
            listing.problem = "cannot be read (odd listing)"
            return
        crc_text = (block.get("CRC") or "").strip()
        try:
            crc = int(crc_text, 16) if crc_text else None
        except ValueError:
            crc = None
        entries.append(Entry(block["Path"], size, crc))
    listing.entries = entries


def list_archive(path: str, tool: Tool | None = None, size: int | None = None,
                 mtime: float | None = None) -> Listing:
    """Read an archive's table of contents (nothing is unpacked)."""
    kind = kind_of(path) or ""
    listing = Listing(path, kind)
    try:
        st = os.stat(path)
        listing.size, listing.mtime = st.st_size, st.st_mtime
    except OSError as exc:
        listing.problem = f"cannot be read ({exc.strerror or exc})"
        return listing
    if size is not None and (size != listing.size or (mtime is not None and abs(mtime - listing.mtime) > 0.001)):
        listing.problem = "changed since the scan"
        return listing
    if kind == "zip" and _list_zip(path, listing):
        return listing
    if tool is None or not tool.reads(kind):
        listing.problem = f"needs a 7-Zip that reads .{kind} files"
        return listing
    _list_7zip(tool, path, listing)
    return listing


def hash_entries(listing: Listing, tool: Tool | None = None, cancel_flag=None) -> list:
    """BLAKE3 hex of every entry (same order as listing.entries), unpacked in memory.

    Each entry's CRC32 is checked against the table of contents as it goes,
    which also proves that 7-Zip's output was split at the right places.
    Raises ArchiveError if anything does not add up.
    """
    if listing.problem:
        raise ArchiveError(listing.problem)
    if not listing.via_7zip:
        return _hash_zip(listing, cancel_flag)
    if tool is None or not tool.reads(listing.kind):
        raise ArchiveError(f"needs a 7-Zip that reads .{listing.kind} files")
    return _hash_7zip(listing, tool, cancel_flag)


def _cancelled(cancel_flag) -> bool:
    return cancel_flag is not None and cancel_flag.is_set()


def _hash_zip(listing: Listing, cancel_flag) -> list:
    out = []
    try:
        with zipfile.ZipFile(listing.path) as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            if [(i.filename, i.file_size) for i in infos] != [(e.name, e.size) for e in listing.entries]:
                raise ArchiveError("changed since it was listed")
            for info in infos:
                if _cancelled(cancel_flag):
                    raise ArchiveError("cancelled")
                h = blake3.blake3()
                crc = 0
                n = 0
                with zf.open(info) as fh:      # zipfile itself raises on a bad CRC at the end
                    for chunk in iter(lambda: fh.read(_CHUNK), b""):
                        h.update(chunk)
                        crc = zlib.crc32(chunk, crc)
                        n += len(chunk)
                if n != info.file_size or crc != info.CRC:
                    raise ArchiveError(f"{info.filename}: contents do not match the listing")
                out.append(h.hexdigest())
    except (zipfile.BadZipFile, OSError, EOFError, ValueError, RuntimeError, zlib.error) as exc:
        raise ArchiveError(f"cannot be unpacked ({exc})") from exc
    return out


def _hash_7zip(listing: Listing, tool: Tool, cancel_flag) -> list:
    """Unpack every file to stdout in one pass and cut the stream by the listed sizes."""
    cmd = [tool.path, "e", "-so", "-ba", "-bd", "-p-", "-sccUTF-8", "--", listing.path]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL)
    except OSError as exc:
        raise ArchiveError(f"7-Zip could not be run ({exc})") from exc
    err_box: list = []
    reader = threading.Thread(target=lambda: err_box.append(proc.stderr.read()), daemon=True)
    reader.start()
    out = []
    try:
        for entry in listing.entries:
            h = blake3.blake3()
            crc = 0
            left = entry.size
            while left:
                if _cancelled(cancel_flag):
                    raise ArchiveError("cancelled")
                chunk = proc.stdout.read(min(_CHUNK, left))
                if not chunk:
                    raise ArchiveError(f"{entry.name}: the archive ended early")
                h.update(chunk)
                crc = zlib.crc32(chunk, crc)
                left -= len(chunk)
            if entry.crc is not None and crc != entry.crc:
                raise ArchiveError(f"{entry.name}: contents do not match the listing")
            out.append(h.hexdigest())
        if proc.stdout.read(1):
            raise ArchiveError("the archive holds more data than its listing")
        proc.stdout.close()
        if proc.wait(timeout=60) != 0:
            raise ArchiveError("7-Zip reported an error while unpacking")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        reader.join(timeout=5)
    return out


def file_hashes(path: str, cancel_flag=None) -> tuple[str, int]:
    """(BLAKE3 hex, CRC32) of a loose file, in one read."""
    h = blake3.blake3()
    crc = 0
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            if _cancelled(cancel_flag):
                raise ArchiveError("cancelled")
            h.update(chunk)
            crc = zlib.crc32(chunk, crc)
    return h.hexdigest(), crc


# --- cache --------------------------------------------------------------------

class _Cache:
    """Listings, entry hashes and loose-file hashes, keyed by path + size + mtime."""

    def __init__(self, path: str | None):
        self._db = None
        if path:
            from cache import SqliteCache
            try:
                self._db = SqliteCache(path)
            except Exception:
                self._db = None
        self._pending: list = []
        self._lock = threading.Lock()

    def get(self, key: str, size: int, mtime: float):
        if self._db is None:
            return None
        blob = self._db.get(key, size, mtime, CACHE_VERSION)
        if not blob:
            return None
        try:
            return json.loads(blob.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    def put(self, key: str, size: int, mtime: float, value) -> None:
        if self._db is None:
            return
        row = (key, size, mtime, CACHE_VERSION, json.dumps(value).encode("utf-8"))
        with self._lock:
            self._pending.append(row)
            full = len(self._pending) >= FLUSH_EVERY
        if full:              # outside the lock: flush() takes it itself
            self.flush()

    def flush(self) -> None:
        if self._db is None:
            return
        with self._lock:
            rows, self._pending = self._pending, []
        if rows:
            self._db.put_many(rows)

    def close(self) -> None:
        self.flush()
        if self._db is not None:
            self._db.close()


def _cached_listing(cache: _Cache, entry, tool) -> Listing:
    hit = cache.get("list:" + entry.path, entry.size, entry.mtime)
    if hit is not None:
        listing = Listing(entry.path, hit["kind"], entry.size, entry.mtime,
                          [Entry(*e) for e in hit["entries"]], hit["problem"], hit["via_7zip"])
        # "needs 7-Zip" depends on THIS machine's tool, not the file: never cache it
        if not listing.problem.startswith("needs"):
            return listing
    listing = list_archive(entry.path, tool, entry.size, entry.mtime)
    transient = listing.problem.startswith(("needs", "changed", "cannot be read ([Errno"))
    if not transient:
        cache.put("list:" + entry.path, entry.size, entry.mtime, {
            "kind": listing.kind, "problem": listing.problem, "via_7zip": listing.via_7zip,
            "entries": [[e.name, e.size, e.crc] for e in listing.entries]})
    return listing


def _cached_entry_hashes(cache: _Cache, listing: Listing, tool, cancel_flag) -> list:
    hit = cache.get("hash:" + listing.path, listing.size, listing.mtime)
    if isinstance(hit, list) and len(hit) == len(listing.entries):
        return hit
    hashes = hash_entries(listing, tool, cancel_flag)
    cache.put("hash:" + listing.path, listing.size, listing.mtime, hashes)
    return hashes


def _cached_file_hashes(cache: _Cache, rec: dict, cancel_flag):
    path = os.path.join(rec["folder"], rec["name"])
    hit = cache.get("file:" + path, rec["size"], rec["mtime"])
    if isinstance(hit, list) and len(hit) == 2:
        return hit[0], hit[1]
    digest, crc = file_hashes(path, cancel_flag)
    cache.put("file:" + path, rec["size"], rec["mtime"], [digest, crc])
    return digest, crc


# --- matching -----------------------------------------------------------------

def _rec(entry) -> dict:
    """Display shape of a scanned file (what the trash code expects)."""
    return {"name": entry.name, "size": entry.size,
            "folder": os.path.dirname(entry.path), "mtime": entry.mtime}


def _rec_path(rec: dict) -> str:
    return os.path.join(rec["folder"], rec["name"])


def _parallel(fn, items, phase, progress_cb, cancel_flag):
    """Run fn over items on a few threads (I/O bound), reporting progress."""
    results = [None] * len(items)
    total = len(items)
    if progress_cb:
        progress_cb(phase, 0, total)
    if not items:
        return results
    done = 0
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        futures = {pool.submit(fn, item): i for i, item in enumerate(items)}
        for fut in as_completed(futures):
            i = futures[fut]
            try:
                results[i] = fut.result()
            except Exception as exc:     # one bad file must not end the search
                results[i] = exc
            done += 1
            if progress_cb:
                progress_cb(phase, done, total)
            if _cancelled(cancel_flag):
                for f in futures:
                    f.cancel()
                break
    return results


def find_archive_matches(entries, cache_path=None, progress_cb=None, cancel_flag=None,
                         tool=None):
    """Compare the archives among the scanned entries with each other and with loose files.

    entries are scanner.FileEntry objects. Returns None if cancelled, else a
    dict:
      "archives":  number of archives found,
      "checked":   number whose contents could be read,
      "problems":  [(path, reason)] archives that cannot be checked,
      "note":      a line about missing 7-Zip support ("" if none),
      "extracted": [{"archive": rec, "covers": [rec, ...], "files": n}],
      "same":      [[rec, rec, ...]]  (archives with identical contents),
      "inside":    [{"archive": rec, "container": rec, "files": n}],
      "partial":   [{"a": rec, "b": rec, "shared": n, "shared_bytes": n,
                     "files_a": n, "files_b": n}]  (hints, never trashable),
      "failed":    [(path, reason)] candidates whose byte-for-byte check failed.
    rec is the display shape {"name", "size", "folder", "mtime"}. Everything
    in extracted/same/inside passed the byte-for-byte check.
    """
    if tool is None:
        tool = find_7zip()
    elif tool is False:          # explicitly none (used by the self-test)
        tool = None
    cache = _Cache(cache_path)
    try:
        return _find(entries, cache, progress_cb, cancel_flag, tool)
    finally:
        cache.close()


def _find(entries, cache, progress_cb, cancel_flag, tool):
    archive_entries = [e for e in entries if kind_of(e.name)]
    loose_entries = [e for e in entries if not kind_of(e.name) and e.size > 0]
    result = {"archives": len(archive_entries), "checked": 0, "problems": [],
              "note": support_note(tool), "extracted": [], "same": [], "inside": [],
              "partial": [], "failed": []}

    # 1. tables of contents
    listings = _parallel(lambda e: _cached_listing(cache, e, tool), archive_entries,
                         "Reading archive contents", progress_cb, cancel_flag)
    if _cancelled(cancel_flag):
        return None
    usable = {}       # path -> (rec, Listing)
    for entry, listing in zip(archive_entries, listings):
        if isinstance(listing, Exception):
            result["problems"].append((entry.path, f"cannot be read ({listing})"))
            continue
        if listing.problem:
            result["problems"].append((entry.path, listing.problem))
            continue
        data = listing.data_entries()
        if not data:
            continue
        if any(e.crc is None for e in data):
            result["problems"].append((entry.path, "has no checksums to compare"))
            continue
        usable[entry.path] = (_rec(entry), listing)
    result["checked"] = len(usable)
    cache.flush()

    keys_of = {p: sorted((e.size, e.crc) for e in lst.data_entries())
               for p, (_, lst) in usable.items()}

    # 2. loose files that could match something inside an archive (same size)
    wanted_sizes = {k[0] for keys in keys_of.values() for k in keys}
    loose = [_rec(e) for e in loose_entries if e.size in wanted_sizes]
    hashed = _parallel(lambda r: _cached_file_hashes(cache, r, cancel_flag), loose,
                       "Reading matching loose files", progress_cb, cancel_flag)
    if _cancelled(cancel_flag):
        return None
    cache.flush()
    loose_by_key: dict = {}      # (size, crc) -> [(rec, blake)]
    for rec, h in zip(loose, hashed):
        if isinstance(h, Exception) or h is None:
            continue
        loose_by_key.setdefault((rec["size"], h[1]), []).append((rec, h[0]))

    # 3. candidates by size + CRC32
    extracted_cand = [p for p, keys in keys_of.items()
                      if all(k in loose_by_key for k in keys)]
    by_content: dict = {}
    for p, keys in keys_of.items():
        by_content.setdefault(tuple(keys), []).append(p)
    same_cand = [ps for ps in by_content.values() if len(ps) >= 2]
    holders: dict = {}           # key -> archives holding it
    for p, keys in keys_of.items():
        for k in set(keys):
            holders.setdefault(k, set()).add(p)
    inside_cand = []
    for p, keys in keys_of.items():
        key_set = set(keys)
        rarest = min(key_set, key=lambda k: len(holders[k]))
        for q in holders[rarest]:
            if q == p:
                continue
            q_set = set(keys_of[q])
            if key_set < q_set:
                inside_cand.append((p, q))

    # 4. byte-for-byte: unpack the candidates in memory
    to_hash = sorted({p for p in extracted_cand} | {p for ps in same_cand for p in ps}
                     | {p for pair in inside_cand for p in pair})
    entry_hashes = _parallel(
        lambda p: _cached_entry_hashes(cache, usable[p][1], tool, cancel_flag),
        to_hash, "Checking archive contents byte for byte", progress_cb, cancel_flag)
    if _cancelled(cancel_flag):
        return None
    cache.flush()
    blakes = {}                  # path -> {index: blake} for the data entries
    for p, hashes in zip(to_hash, entry_hashes):
        if isinstance(hashes, Exception) or hashes is None:
            result["failed"].append((p, str(hashes)))
            continue
        lst = usable[p][1]
        blakes[p] = [(e.size, e.crc, hashes[i]) for i, e in enumerate(lst.entries) if e.size > 0]

    for p in extracted_cand:
        if p not in blakes:
            continue
        covers = []
        ok = True
        for size, crc, digest in blakes[p]:
            match = next((rec for rec, b in loose_by_key.get((size, crc), []) if b == digest), None)
            if match is None:
                ok = False
                break
            covers.append(match)
        if ok:
            uniq = {_rec_path(r): r for r in covers}
            result["extracted"].append({"archive": usable[p][0], "covers": list(uniq.values()),
                                        "files": len(blakes[p])})

    for ps in same_cand:
        verified: dict = {}
        for p in ps:
            if p in blakes:
                verified.setdefault(tuple(sorted(b for _, _, b in blakes[p])), []).append(p)
        for group in verified.values():
            if len(group) >= 2:
                result["same"].append([usable[p][0] for p in sorted(group)])

    best_container: dict = {}    # one container per archive: the smallest that holds it all
    for p, q in inside_cand:
        if p not in blakes or q not in blakes:
            continue
        a = {b for _, _, b in blakes[p]}
        b_set = {b for _, _, b in blakes[q]}
        if a < b_set:
            rank = (usable[q][1].size, q)
            if p not in best_container or rank < best_container[p][0]:
                best_container[p] = (rank, q)
    for p in sorted(best_container):
        q = best_container[p][1]
        result["inside"].append({"archive": usable[p][0], "container": usable[q][0],
                                 "files": len(blakes[p])})

    # 5. partial overlaps (hints only, by size + CRC32)
    big = {p: [k for k in keys if k[0] >= PARTIAL_MIN_SIZE] for p, keys in keys_of.items()}
    pair_shared: dict = {}
    big_holders: dict = {}
    for p, keys in big.items():
        for k in set(keys):
            big_holders.setdefault(k, []).append(p)
    for k, ps in big_holders.items():
        if len(ps) < 2 or len(ps) > 50:      # a file in 50+ packs says little about any pair
            continue
        ps = sorted(ps)
        for i in range(len(ps)):
            for j in range(i + 1, len(ps)):
                s = pair_shared.setdefault((ps[i], ps[j]), [0, 0])
                s[0] += 1
                s[1] += k[0]
    covered_pairs = {tuple(sorted((_rec_path(x["archive"]), _rec_path(x["container"]))))
                     for x in result["inside"]}
    for group in result["same"]:
        paths = sorted(_rec_path(r) for r in group)
        covered_pairs.update((paths[i], paths[j]) for i in range(len(paths))
                             for j in range(i + 1, len(paths)))
    partial = []
    for (p, q), (n, nbytes) in pair_shared.items():
        if (p, q) in covered_pairs or n < PARTIAL_MIN_SHARED:
            continue
        smaller = min(len(set(big[p])), len(set(big[q])))
        if smaller and n / smaller >= PARTIAL_MIN_FRACTION:
            partial.append({"a": usable[p][0], "b": usable[q][0], "shared": n,
                            "shared_bytes": nbytes, "files_a": len(set(big[p])),
                            "files_b": len(set(big[q]))})
    partial.sort(key=lambda x: -x["shared_bytes"])
    result["partial"] = partial[:PARTIAL_MAX_PAIRS]
    if progress_cb:
        progress_cb("Done", 1, 1)
    return result


def trash_groups(result: dict) -> list:
    """Groups for the trash code: each has the archive(s) to choose from and the
    files that prove nothing is lost. Group "kind" is extracted / same / inside.

    Every archive appears as a choice in ONE group only, so ticking the
    suggestions can never select every copy of anything:
      * an archive that is already unpacked is shown there only (identical
        archives are then all unpacked too, so their "same" group is dropped);
      * an "inside" group lists the bigger archive AND its identical copies
        as the files that stay, so one of them is always kept.
    """
    groups = []
    extracted = set()
    for x in result.get("extracted", []):
        extracted.add(_rec_path(x["archive"]))
        groups.append({"kind": "extracted", "title": x["archive"]["name"],
                       "size": x["archive"]["size"],
                       "files": [x["archive"]] + list(x["covers"]),
                       "choose": [_rec_path(x["archive"])]})
    copies_of = {}
    for group in result.get("same", []):
        for rec in group:
            copies_of[_rec_path(rec)] = group
        if any(_rec_path(r) in extracted for r in group):
            continue
        groups.append({"kind": "same", "title": group[0]["name"], "size": group[0]["size"],
                       "files": list(group), "choose": [_rec_path(r) for r in group]})
    for x in result.get("inside", []):
        if _rec_path(x["archive"]) in extracted:
            continue
        container = x["container"]
        kept = copies_of.get(_rec_path(container), [container])
        kept = [container] + [r for r in kept if _rec_path(r) != _rec_path(container)]
        groups.append({"kind": "inside", "title": x["archive"]["name"],
                       "size": x["archive"]["size"],
                       "files": [x["archive"]] + kept, "choose": [_rec_path(x["archive"])]})
    return groups


def stale_files(groups, selected) -> list:
    """Files a trash plan relies on that changed since the search.

    For an archive to go, EVERY file that proves its contents exist elsewhere
    (all of a group's unselected files, not just one) must still be there,
    unchanged. Returns [path] of the files that are gone or changed.
    """
    stale = []
    for group in groups:
        files = group.get("files") or []
        if not any(_rec_path(f) in selected for f in files):
            continue
        for f in files:
            p = _rec_path(f)
            if p in selected:
                continue
            try:
                st = os.lstat(p)
            except OSError:
                stale.append(p)
                continue
            if st.st_size != f["size"] or abs(st.st_mtime - f["mtime"]) > 0.001:
                stale.append(p)
    return stale


if __name__ == "__main__":
    import sys
    import tempfile
    import time

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from scanner import scan

    tool = find_7zip()
    print("7-Zip:", tool.path if tool else "none",
          "| reads:", ",".join(sorted(k for k in ("zip", "rar", "7z") if tool and tool.reads(k))))

    with tempfile.TemporaryDirectory() as td:
        td = os.path.realpath(td)

        def write(rel, data):
            p = os.path.join(td, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as fh:
                fh.write(data)
            return p

        def make_zip(rel, files, method=zipfile.ZIP_DEFLATED):
            p = os.path.join(td, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with zipfile.ZipFile(p, "w", method) as zf:
                for name, data in files.items():
                    zf.writestr(name, data)
            return p

        A = os.urandom(70000)
        B = os.urandom(50000)
        C = os.urandom(9000)
        D = os.urandom(8000)
        E = os.urandom(12000)
        F = os.urandom(6000)
        lic = b"licence text"
        # pack.zip is fully extracted in Tau/Parts (loose names differ)
        pack = make_zip("Tau/_to sort/pack.zip", {"x/a.stl": A, "x/b.stl": B, "LICENSE.txt": lic,
                                                  "empty.txt": b"", "dir/": b""})
        write("Tau/Parts/body.stl", A)
        write("Tau/Parts/legs.stl", B)
        write("Orks/LICENSE.txt", lic)
        # same.zip has the same contents as pack.zip but is a different file
        same = make_zip("Tau/copy/pack-renamed.zip", {"b.stl": B, "a.stl": A, "L.txt": lic},
                        zipfile.ZIP_STORED)
        # small.zip sits inside big.zip (and big has more)
        small = make_zip("Orks/small.zip", {"c.stl": C})
        big = make_zip("Orks/big.zip", {"c.stl": C, "d.stl": D, "notes.txt": b"n" * 5000})
        # partial overlap: p1 and p2 share 3 of 4 big files
        p1 = make_zip("Mixed/p1.zip", {"c": C, "d": D, "e": E, "f": F})
        p2 = make_zip("Mixed/p2.zip", {"c": C, "d": D, "e": E, "g": os.urandom(7000)})
        # a same-size, same-CRC impostor can't be built on purpose; instead a loose
        # file with the right size but different bytes must NOT count as extracted
        nearly = make_zip("Fake/nearly.zip", {"z.stl": b"Z" * 20000})
        write("Fake/z.stl", b"Y" * 20000)
        # password-protected zip: listed as cannot check (flag bit set by hand)
        locked = make_zip("Locked/locked.zip", {"s.stl": A})
        with zipfile.ZipFile(locked) as zf:
            assert zf.infolist()[0].flag_bits & 1 == 0
        raw = bytearray(open(locked, "rb").read())
        for sig in (b"PK\x03\x04", b"PK\x01\x02"):
            i = raw.find(sig)
            off = 6 if sig == b"PK\x03\x04" else 8
            raw[i + off] |= 1
        open(locked, "wb").write(bytes(raw))
        broken = write("Bad/broken.zip", b"PK\x03\x04 not really a zip")

        lst = list_archive(pack)
        assert not lst.problem and [e.name for e in lst.entries] == ["x/a.stl", "x/b.stl", "LICENSE.txt", "empty.txt"], lst
        assert hash_entries(lst)[0] == blake3.blake3(A).hexdigest()
        assert list_archive(locked).problem == "password protected"
        assert list_archive(broken).problem.startswith("cannot be read")
        assert list_archive(pack, size=1).problem == "changed since the scan"

        entries, _ = scan([td], set())
        cache_path = os.path.join(td, "cache", "archives.sqlite")
        phases = []
        t0 = time.time()
        res = find_archive_matches(entries, cache_path, progress_cb=lambda ph, d, t: phases.append(ph))
        assert res is not None
        name = lambda r: os.path.relpath(_rec_path(r), td)
        ext = {name(x["archive"]): sorted(name(c) for c in x["covers"]) for x in res["extracted"]}
        assert ext == {"Tau/_to sort/pack.zip": ["Orks/LICENSE.txt", "Tau/Parts/body.stl", "Tau/Parts/legs.stl"],
                       "Tau/copy/pack-renamed.zip": ["Orks/LICENSE.txt", "Tau/Parts/body.stl", "Tau/Parts/legs.stl"]}, ext
        assert [sorted(name(r) for r in g) for g in res["same"]] == [
            ["Tau/_to sort/pack.zip", "Tau/copy/pack-renamed.zip"]], res["same"]
        assert [(name(x["archive"]), name(x["container"])) for x in res["inside"]] == [
            ("Orks/small.zip", "Orks/big.zip")], res["inside"]
        part = [(name(x["a"]), name(x["b"]), x["shared"]) for x in res["partial"]]
        assert ("Mixed/p1.zip", "Mixed/p2.zip", 3) in part, part
        assert ("Orks/small.zip", "Orks/big.zip") not in [(a, b) for a, b, _ in part]
        probs = {os.path.relpath(p, td): why for p, why in res["problems"]}
        assert probs.get("Locked/locked.zip") == "password protected" and "Bad/broken.zip" in probs, probs
        assert "Fake/nearly.zip" not in ext, "a same-size loose file with other bytes is not a copy"
        assert "Checking archive contents byte for byte" in phases and res["failed"] == []

        # trash groups + the stale check
        groups = trash_groups(res)
        # pack.zip and its identical copy are both unpacked: shown there only
        assert sorted(g["kind"] for g in groups) == ["extracted", "extracted", "inside"], groups
        chosen = [p_ for g in groups for p_ in g["choose"]]
        assert len(chosen) == len(set(chosen)), "an archive may be a choice in one group only"
        fake = {"extracted": [], "same": [[{"name": "b1.zip", "folder": "/x", "size": 5, "mtime": 1},
                                           {"name": "b2.zip", "folder": "/y", "size": 5, "mtime": 1}]],
                "inside": [{"archive": {"name": "s.zip", "folder": "/x", "size": 2, "mtime": 1},
                            "container": {"name": "b2.zip", "folder": "/y", "size": 5, "mtime": 1},
                            "files": 1}]}
        fg = trash_groups(fake)
        assert [g["kind"] for g in fg] == ["same", "inside"]
        assert [r["name"] for r in fg[1]["files"]] == ["s.zip", "b2.zip", "b1.zip"], \
            "an inside group keeps every copy of the bigger archive"
        g = next(g for g in groups if g["kind"] == "extracted" and g["title"] == "pack.zip")
        sel = {pack}
        assert stale_files([g], sel) == []
        os.utime(os.path.join(td, "Tau/Parts/legs.stl"), (1, 1))
        assert stale_files([g], sel) == [os.path.join(td, "Tau/Parts/legs.stl")]

        # second run is served from the cache and gives the same answer
        entries, _ = scan([td], set())
        res2 = find_archive_matches(entries, cache_path)
        assert len(res2["same"]) == 1 and len(res2["inside"]) == 1
        assert {name(x["archive"]) for x in res2["extracted"]} == set(ext), "legs.stl touched, same bytes"

        # more results than one cache batch, from several threads at once (this
        # used to deadlock: put() called flush() while holding the lock)
        many = _Cache(os.path.join(td, "cache", "many.sqlite"))
        done_box = []
        def fill(base):
            for i in range(FLUSH_EVERY + 7):
                many.put(f"file:/x/{base}-{i}", i, 1.0, ["h", i])
            done_box.append(base)
        threads = [threading.Thread(target=fill, args=(b,), daemon=True) for b in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert len(done_box) == 4, "cache puts deadlocked"
        many.flush()
        assert many.get("file:/x/3-205", 205, 1.0) == ["h", 205]
        many.close()

        # cancelled
        stop = threading.Event()
        stop.set()
        assert find_archive_matches(entries, None, cancel_flag=stop) is None

        # 7-Zip path: a .7z with the same files as pack.zip, if a 7-Zip can make one
        if tool and tool.reads("7z"):
            src = os.path.join(td, "src7")
            os.makedirs(src)
            for nm, data in (("a.stl", A), ("b.stl", B), ("LICENSE.txt", lic)):
                open(os.path.join(src, nm), "wb").write(data)
            seven = os.path.join(td, "Seven", "pack.7z")
            os.makedirs(os.path.dirname(seven))
            subprocess.run([tool.path, "a", "-bd", "-ms=on", seven, os.path.join(src, "*")],
                           check=True, capture_output=True, stdin=subprocess.DEVNULL)
            shutil.rmtree(src)
            l7 = list_archive(seven, tool)
            assert l7.via_7zip and not l7.problem and len(l7.entries) == 3, l7
            assert sorted(hash_entries(l7, tool)) == sorted(blake3.blake3(x).hexdigest() for x in (A, B, lic))
            # a damaged .7z must fail the byte check, never pass it
            bad7 = os.path.join(td, "Seven", "bad.7z")
            raw = bytearray(open(seven, "rb").read())
            raw[len(raw) // 3] ^= 0xFF
            open(bad7, "wb").write(bytes(raw))
            lb = list_archive(bad7, tool)
            if not lb.problem:
                try:
                    hash_entries(lb, tool)
                    raise AssertionError("a damaged .7z passed the byte check")
                except ArchiveError:
                    pass
            entries, _ = scan([td], set())
            res3 = find_archive_matches(entries, None, tool=tool)
            same_names = [sorted(name(r) for r in g) for g in res3["same"]]
            assert ["Seven/pack.7z", "Tau/_to sort/pack.zip", "Tau/copy/pack-renamed.zip"] in same_names, same_names
            print("7z checks OK")
        else:
            print("7z checks skipped (no 7-Zip that makes .7z files)")
        # no 7-Zip at all: rar/7z are listed as needing it, zips still work
        assert list_archive(os.path.join(td, "missing.rar")).problem.startswith("cannot be read")
        fake_rar = write("y.rar", b"Rar!")
        assert list_archive(fake_rar, None).problem == "needs a 7-Zip that reads .rar files"
        entries, _ = scan([td], set())
        res4 = find_archive_matches(entries, None, tool=False)
        assert len(res4["same"]) == 1 and "Only .zip" in res4["note"]
        assert any(p_.endswith("y.rar") and why.startswith("needs") for p_, why in res4["problems"])
        assert "Only .zip" in support_note(None)
    print("archives self-test OK")
