"""SQLite cache of per-file audio results (tags + sound fingerprint).

Keyed by path and validated by size, modification time and the fingerprint
algorithm version, so a changed or replaced file is never served stale data.
Safe to delete at any time: it is rebuilt on the next search.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from typing import Iterable, Optional

import numpy as np


class AudioCache:
    def __init__(self, path: str) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS audio ("
                "path TEXT PRIMARY KEY, size INTEGER, mtime REAL, ver INTEGER, "
                "duration REAL, fmt TEXT, bitrate INTEGER, lossless INTEGER, "
                "artist TEXT, title TEXT, album TEXT, fp BLOB)"
            )
            self._db.commit()

    def get(self, path: str, size: int, mtime: float, ver: int) -> Optional[dict]:
        """{"info": {...}, "chroma": ndarray | None} or None when missing / stale.

        chroma is None for a file that could not be decoded (remembered, so it
        is not retried until the file changes).
        """
        with self._lock:
            row = self._db.execute(
                "SELECT size, mtime, ver, duration, fmt, bitrate, lossless, artist, title, album, fp "
                "FROM audio WHERE path = ?", (path,)
            ).fetchone()
        if row is None or row[0] != size or abs(row[1] - mtime) > 0.001 or row[2] != ver:
            return None
        blob = row[10]
        chroma = np.frombuffer(blob, dtype=np.uint8).reshape(-1, 12) if blob else None
        return {
            "info": {"duration": row[3], "format": row[4], "bitrate": row[5],
                     "lossless": bool(row[6]), "artist": row[7], "title": row[8], "album": row[9]},
            "chroma": chroma,
        }

    def put_many(self, rows: Iterable[tuple]) -> None:
        """rows: (path, size, mtime, ver, info dict, chroma ndarray | bytes | None)."""
        data = []
        for path, size, mtime, ver, info, chroma in rows:
            blob = b"" if chroma is None else (chroma if isinstance(chroma, bytes) else chroma.tobytes())
            data.append((path, size, mtime, ver, float(info.get("duration") or 0), info.get("format", ""),
                         int(info.get("bitrate") or 0), int(bool(info.get("lossless"))),
                         info.get("artist", ""), info.get("title", ""), info.get("album", ""), blob))
        with self._lock:
            self._db.executemany(
                "INSERT OR REPLACE INTO audio VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", data
            )
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()
