"""One SQLite cache for every matcher (music, pictures, videos, 3D models).

Each matcher caches its expensive per-file result (fingerprint, look hash,
sampled-frame hashes, voxel shell) in a disposable SQLite file - safe to
delete at any time, rebuilt on the next search. They all needed the same
store, so the store lives here once instead of in four drifting copies:

  * the key is path + size + mtime + algorithm VERSION: a file that changed,
    or a change of algorithm, never serves stale data (mtime comparison keeps
    a 0.001 s slack, the same the four copies used);
  * values are plain blobs - each module packs its own payload;
  * the EMPTY blob is the failure sentinel: a file that could not be decoded
    is remembered, so it is not retried until the file changes;
  * `valid` is the caller's corruption check on a stored blob: a truncated or
    wrong-length blob counts as a MISS (recompute and overwrite), never a
    crash in the caller's decoder - AudioCache.get used to raise ValueError
    on a short chroma blob;
  * put_many writes one batch in a single transaction, so the matchers can
    flush their results mid-run (a cancelled search keeps what it computed);
  * prune() deletes rows whose files left the library, so the cache file does
    not grow without bound (it did: rows were only ever replaced).

Standard library only (sqlite3, threading); the matchers' numpy/av payloads
are packed by them, not here.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from typing import Callable, Iterable, Optional

# A pruned-away row set is deleted in chunks: SQLite's default limit on bound
# parameters per statement is 999, and a library can hold far more paths.
_PRUNE_CHUNK = 500


class SqliteCache:
    """(path, size, mtime, version) -> blob, in one SQLite file.

    get() returns None for a miss (unknown row, stale size/mtime, changed
    algorithm version, or a blob the caller's `valid` rejected) and the
    stored bytes otherwise - b"" meaning "tried and failed" (the caller's
    failure sentinel), which is a HIT, not a miss.
    """

    def __init__(self, path: str, valid: Optional[Callable[[bytes], bool]] = None) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._valid = valid
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS cache ("
                "path TEXT PRIMARY KEY, size INTEGER, mtime REAL, ver INTEGER, value BLOB)"
            )
            self._db.commit()

    def get(self, path: str, size: int, mtime: float, ver: int) -> Optional[bytes]:
        """The stored blob, or None when missing / stale / corrupted."""
        with self._lock:
            row = self._db.execute(
                "SELECT size, mtime, ver, value FROM cache WHERE path = ?", (path,)
            ).fetchone()
        if row is None or row[0] != size or abs(row[1] - mtime) > 0.001 or row[2] != ver:
            return None
        blob = bytes(row[3] or b"")
        if self._valid is not None and not self._valid(blob):
            return None                         # truncated write: recompute, do not crash
        return blob

    def put_many(self, rows: Iterable[tuple]) -> None:
        """rows: (path, size, mtime, ver, value bytes). One transaction per call,
        so a batch of results can be flushed mid-run and survives a cancel."""
        data = [(p, s, m, v, b if b is not None else b"") for p, s, m, v, b in rows]
        with self._lock:
            self._db.executemany(
                "INSERT OR REPLACE INTO cache VALUES (?,?,?,?,?)", data
            )
            self._db.commit()

    def prune(self, live: Iterable[str]) -> int:
        """Delete rows whose path is no longer in `live` (a file deleted, moved
        or renamed since the last run). Returns how many rows went.

        Call once per search with the full set of paths the search considers;
        cost is one pass over the table, cheap next to the matchers' own work.
        Rows for files that exist but were not scanned this time also go - the
        cache is disposable, so losing a row only means one recompute.
        """
        live_set = set(live)
        with self._lock:
            dead = [row[0] for row in self._db.execute("SELECT path FROM cache")
                    if row[0] not in live_set]
            removed = 0
            for start in range(0, len(dead), _PRUNE_CHUNK):
                chunk = dead[start:start + _PRUNE_CHUNK]
                placeholders = ",".join("?" * len(chunk))
                cur = self._db.execute(
                    f"DELETE FROM cache WHERE path IN ({placeholders})", chunk
                )
                removed += cur.rowcount if cur.rowcount > 0 else 0
            self._db.commit()
        return removed

    def close(self) -> None:
        with self._lock:
            self._db.close()


if __name__ == "__main__":
    import shutil
    import tempfile

    tmp = os.path.realpath(tempfile.mkdtemp())
    try:
        db_path = os.path.join(tmp, "sub", "dir", "test.sqlite")   # parent dirs are created
        cache = SqliteCache(db_path)
        assert cache.get("/a", 10, 100.0, 1) is None               # unknown row = miss

        cache.put_many([("/a", 10, 100.0, 1, b"hello"),
                        ("/b", 20, 200.0, 1, b""),                 # failure sentinel
                        ("/c", 30, 300.0, 1, b"xyz")])
        assert cache.get("/a", 10, 100.0, 1) == b"hello"
        assert cache.get("/b", 20, 200.0, 1) == b""                # sentinel is a HIT
        assert cache.get("/c", 30, 300.0, 1) == b"xyz"

        # staleness: size, mtime and version each invalidate a row
        assert cache.get("/a", 11, 100.0, 1) is None               # size changed
        assert cache.get("/a", 10, 100.5, 1) is None               # mtime changed
        assert cache.get("/a", 10, 100.0005, 1) == b"hello"        # within the slack
        assert cache.get("/a", 10, 100.0, 2) is None               # algorithm version

        # overwrite: a recompute replaces the row (INSERT OR REPLACE)
        cache.put_many([("/a", 10, 100.0, 1, b"NEW")])
        assert cache.get("/a", 10, 100.0, 1) == b"NEW"

        # corruption tolerance: a blob the caller rejects counts as a miss
        strict = SqliteCache(os.path.join(tmp, "strict.sqlite"),
                             valid=lambda blob: blob in (b"", b"ok"))
        strict.put_many([("/x", 1, 1.0, 1, b"trunc"), ("/y", 1, 1.0, 1, b"ok"),
                         ("/z", 1, 1.0, 1, b"")])
        assert strict.get("/x", 1, 1.0, 1) is None                 # wrong length -> miss
        assert strict.get("/y", 1, 1.0, 1) == b"ok"
        assert strict.get("/z", 1, 1.0, 1) == b""                  # sentinel still fine
        strict.close()

        # pruning: rows of files that left the library go, the rest stay
        assert cache.prune(["/a", "/c"]) == 1
        assert cache.get("/a", 10, 100.0, 1) == b"NEW"
        assert cache.get("/b", 20, 200.0, 1) is None               # pruned
        assert cache.get("/c", 30, 300.0, 1) == b"xyz"
        assert cache.prune([]) == 2
        assert cache.get("/a", 10, 100.0, 1) is None and cache.get("/c", 30, 300.0, 1) is None
        cache.close()

        # the file is disposable but persistent across opens
        again = SqliteCache(db_path)
        again.put_many([("/q", 1, 1.0, 9, b"persists")])
        again.close()
        third = SqliteCache(db_path)
        assert third.get("/q", 1, 1.0, 9) == b"persists"
        third.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("cache OK")
