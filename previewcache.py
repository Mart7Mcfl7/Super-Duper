"""Disk cache of finished previews and thumbnails. Standard library only (the pictures are PNG bytes).

Drawing a big 3D model (or reading it over a network) costs a second or more; the same
picture is wanted again every time you click that file or restart the app. Entries are
checked against the file's size and modification time, so an edited file is drawn again,
and the oldest are dropped when the cache passes MAX_BYTES.

The "used" timestamp that picks the oldest entry is refreshed on every read, but the
refresh is NOT committed per read (an fsync per hit was write amplification on the read
path): it rides along uncommitted until the next put, every _COMMIT_EVERY hits, or close.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time

MAX_BYTES = 300 * 1024 * 1024
_TRIM_EVERY = 40   # check the total size every this many stores
_COMMIT_EVERY = 50  # cache hits between commits: "used" is a nicety, an fsync per read is not


class PreviewCache:
    def __init__(self, path: str, max_bytes: int = MAX_BYTES) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._lock = threading.Lock()
        self._max = max_bytes
        self._puts = 0
        self._dirty = 0   # uncommitted "used" refreshes waiting for their commit
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS pv (key TEXT PRIMARY KEY, size INTEGER, mtime REAL, "
                "ver INTEGER, info TEXT, png BLOB, bytes INTEGER, used REAL)")
            self._commit()

    def _commit(self) -> None:
        """Every commit goes through here so the self-test can count them."""
        self._dirty = 0
        self._db.commit()

    @staticmethod
    def _key(path: str, px: int, budget: int) -> str:
        return f"{path}\0{px}\0{budget}"

    def get(self, path: str, size: int, mtime: float, px: int, budget: int, ver: int):
        """(png bytes, info text) or None when absent or the file changed."""
        key = self._key(path, px, budget)
        with self._lock:
            row = self._db.execute("SELECT size, mtime, ver, info, png FROM pv WHERE key = ?", (key,)).fetchone()
            if row is None or row[0] != size or abs(row[1] - mtime) > 0.001 or row[2] != ver:
                return None
            # "used" drives the oldest-first eviction in _trim, so a hit refreshes it -
            # but WITHOUT an fsync per read (that was the write amplification on the
            # read path): the UPDATE rides along uncommitted until the next commit
            # (a put, every _COMMIT_EVERY hits, or close). _trim sees it anyway: an
            # uncommitted change is visible to the same connection.
            self._db.execute("UPDATE pv SET used = ? WHERE key = ?", (time.time(), key))
            self._dirty += 1
            if self._dirty >= _COMMIT_EVERY:
                self._commit()
        return bytes(row[4]), row[3] or ""

    def put(self, path: str, size: int, mtime: float, px: int, budget: int, ver: int,
            png: bytes, info: str) -> None:
        key = self._key(path, px, budget)
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO pv VALUES (?,?,?,?,?,?,?,?)",
                             (key, size, mtime, ver, info, png, len(png), time.time()))
            self._puts += 1
            if self._puts % _TRIM_EVERY == 0:
                self._trim()
            self._commit()

    def _trim(self) -> None:
        total = self._db.execute("SELECT COALESCE(SUM(bytes), 0) FROM pv").fetchone()[0]
        while total > self._max:
            rows = self._db.execute("SELECT key, bytes FROM pv ORDER BY used LIMIT 25").fetchall()
            if not rows:
                break
            self._db.executemany("DELETE FROM pv WHERE key = ?", [(k,) for k, _b in rows])
            total -= sum(b for _k, b in rows)

    def close(self) -> None:
        with self._lock:
            self._commit()   # a hit since the last commit still gets its "used" stamp on disk
            self._db.close()


if __name__ == "__main__":
    import shutil
    import tempfile

    td = tempfile.mkdtemp()
    try:
        c = PreviewCache(os.path.join(td, "c.sqlite"), max_bytes=10_000)
        assert c.get("/a", 1, 1.0, 72, 4000, 1) is None
        c.put("/a", 1, 1.0, 72, 4000, 1, b"png-bytes", "10 triangles")
        assert c.get("/a", 1, 1.0, 72, 4000, 1) == (b"png-bytes", "10 triangles")
        assert c.get("/a", 2, 1.0, 72, 4000, 1) is None, "a changed size is a miss"
        assert c.get("/a", 1, 9.0, 72, 4000, 1) is None, "a changed mtime is a miss"
        assert c.get("/a", 1, 1.0, 72, 4000, 2) is None, "a new renderer version is a miss"
        assert c.get("/a", 1, 1.0, 640, 4000, 1) is None, "another size is separate"
        for i in range(120):                                  # fill past the limit: the oldest go
            c.put(f"/f{i}", 1, 1.0, 72, 4000, 1, b"x" * 400, "")
        c.close()
        c = PreviewCache(os.path.join(td, "c.sqlite"), max_bytes=10_000)
        left = c._db.execute("SELECT COUNT(*), SUM(bytes) FROM pv").fetchone()
        assert left[1] <= 10_000 + 25 * 400, left
        assert c.get("/f119", 1, 1.0, 72, 4000, 1) is not None, "the newest entry survives"
        assert c.get("/a", 1, 1.0, 72, 4000, 1) is None, "the oldest was dropped"
        c.close()
        # the read path no longer fsyncs per hit: a burst of hits commits only every
        # _COMMIT_EVERY, and close() flushes whatever is left
        class CountingCache(PreviewCache):
            def __init__(self, *args, **kwargs):
                self.commits = 0   # before super(): __init__ commits the CREATE TABLE too
                super().__init__(*args, **kwargs)

            def _commit(self):
                self.commits += 1
                super()._commit()

        cc = CountingCache(os.path.join(td, "d.sqlite"))
        assert cc.commits == 1, "the CREATE TABLE commit counts too"
        cc.put("/h", 1, 1.0, 72, 4000, 1, b"x", "")
        assert cc.commits == 2, "a put commits"
        for _ in range(_COMMIT_EVERY - 1):
            assert cc.get("/h", 1, 1.0, 72, 4000, 1) is not None
        assert cc.commits == 2, "hits ride along uncommitted (no fsync per read)"
        cc.get("/h", 1, 1.0, 72, 4000, 1)   # the _COMMIT_EVERY-th hit commits
        assert cc.commits == 3
        cc.close()
        assert cc.commits == 4, "close flushes the pending 'used' stamps"
        # a hit still refreshes "used" for the oldest-first eviction, even uncommitted.
        # _trim drops whole 25-row batches, so the test needs > 25 entries: the oldest
        # used (/cold) and the batch's other victims go, the hit-refreshed /hot survives.
        ec = PreviewCache(os.path.join(td, "e.sqlite"), max_bytes=7_000)
        ec.put("/cold", 1, 1.0, 72, 4000, 1, b"c" * 300, "")
        ec.put("/hot", 1, 1.0, 72, 4000, 1, b"h" * 300, "")
        ec.put("/new", 1, 1.0, 72, 4000, 1, b"n" * 300, "")
        for i in range(24):
            ec.put(f"/f{i}", 1, 1.0, 72, 4000, 1, b"f" * 300, "")
        for _ in range(10):                   # fewer hits than _COMMIT_EVERY: still uncommitted
            assert ec.get("/hot", 1, 1.0, 72, 4000, 1) is not None
        ec._trim()                            # 8100 bytes over the 7000 limit: 25 oldest-used go
        assert ec.get("/cold", 1, 1.0, 72, 4000, 1) is None, "the least recently used is dropped first"
        assert ec.get("/hot", 1, 1.0, 72, 4000, 1) is not None, "refreshed hits keep an entry alive"
        assert ec.get("/f23", 1, 1.0, 72, 4000, 1) is not None, "the newest filler survives"
        assert ec.get("/new", 1, 1.0, 72, 4000, 1) is None, "but it went in the same 25-row batch"
        ec.close()
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("previewcache self-test OK")
