"""Disk cache of finished previews and thumbnails. Standard library only (the pictures are PNG bytes).

Drawing a big 3D model (or reading it over a network) costs a second or more; the same
picture is wanted again every time you click that file or restart the app. Entries are
checked against the file's size and modification time, so an edited file is drawn again,
and the oldest are dropped when the cache passes MAX_BYTES.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time

MAX_BYTES = 300 * 1024 * 1024
_TRIM_EVERY = 40   # check the total size every this many stores


class PreviewCache:
    def __init__(self, path: str, max_bytes: int = MAX_BYTES) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._lock = threading.Lock()
        self._max = max_bytes
        self._puts = 0
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS pv (key TEXT PRIMARY KEY, size INTEGER, mtime REAL, "
                "ver INTEGER, info TEXT, png BLOB, bytes INTEGER, used REAL)")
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
            self._db.execute("UPDATE pv SET used = ? WHERE key = ?", (time.time(), key))
            self._db.commit()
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
            self._db.commit()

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
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("previewcache self-test OK")
