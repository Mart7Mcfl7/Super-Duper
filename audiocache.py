"""SQLite cache of per-file audio results (tags + sound fingerprint).

Keyed by path and validated by size, modification time and the fingerprint
algorithm version, so a changed or replaced file is never served stale data.
Safe to delete at any time: it is rebuilt on the next search.

This is a THIN ADAPTER over cache.SqliteCache: the storage, the freshness
rule, the failure sentinel, the corruption handling and the batching live
there (shared with the picture, video and model caches). Only the audio
payload - one file's tag info plus its chroma frames - is packed and unpacked
here: a 4-byte length, the info as JSON and the chroma as raw uint8 bytes.
A blob whose chroma section is not a whole number of 12-note frames counts as
a MISS and is recomputed (the old copy of this code raised ValueError on a
truncated blob). numpy is imported lazily, inside the methods.
"""

from __future__ import annotations

import json
import struct
from typing import Iterable, Optional

from cache import SqliteCache

# The tag fields a cached row carries, with the defaults read_info() uses for
# a file it cannot read. Sorted keys keep the JSON byte-identical for the same
# content, so a re-store of unchanged data is easy to spot in the file.
_INFO_DEFAULTS = {
    "duration": 0.0, "format": "", "bitrate": 0, "lossless": False,
    "artist": "", "title": "", "album": "",
}


def _pack(info: dict, chroma) -> bytes:
    """info dict + chroma (ndarray, bytes or None) -> one cache blob."""
    head = json.dumps(
        {k: type(default)(info.get(k) if info.get(k) is not None else default)
         for k, default in _INFO_DEFAULTS.items()},
        sort_keys=True,
    ).encode("utf-8")
    if chroma is None:
        body = b""
    elif isinstance(chroma, bytes):
        body = chroma
    else:
        body = chroma.tobytes()
    return struct.pack(">I", len(head)) + head + body


def _valid(blob: bytes) -> bool:
    """True when get() can unpack the blob: a truncated head or a chroma
    section that is not a whole number of 12-byte frames is corrupt, and a
    corrupt blob is a miss (recompute), not a crash. The empty blob is the
    failure sentinel and stays valid."""
    if not blob:
        return True
    try:
        head_len = struct.unpack(">I", blob[:4])[0]
    except struct.error:
        return False
    if 4 + head_len > len(blob):
        return False
    return (len(blob) - 4 - head_len) % 12 == 0


class AudioCache:
    def __init__(self, path: str) -> None:
        self._cache = SqliteCache(path, valid=_valid)

    def get(self, path: str, size: int, mtime: float, ver: int) -> Optional[dict]:
        """{"info": {...}, "chroma": ndarray | None} or None when missing / stale.

        chroma is None for a file that could not be decoded (remembered, so it
        is not retried until the file changes).
        """
        blob = self._cache.get(path, size, mtime, ver)
        if blob is None:
            return None
        if not blob:                                   # sentinel, stored by nobody: still fine
            return {"info": dict(_INFO_DEFAULTS), "chroma": None}
        head_len = struct.unpack(">I", blob[:4])[0]
        try:
            info = json.loads(blob[4:4 + head_len])
        except json.JSONDecodeError:                   # bit-rot in the JSON: recompute
            return None
        body = blob[4 + head_len:]
        import numpy as np

        chroma = np.frombuffer(body, dtype=np.uint8).reshape(-1, 12) if body else None
        return {"info": info, "chroma": chroma}

    def put_many(self, rows: Iterable[tuple]) -> None:
        """rows: (path, size, mtime, ver, info dict, chroma ndarray | bytes | None)."""
        self._cache.put_many(
            (path, size, mtime, ver, _pack(info, chroma))
            for path, size, mtime, ver, info, chroma in rows
        )

    def close(self) -> None:
        self._cache.close()

    def prune(self, live: Iterable[str]) -> int:
        """Delete rows whose path is no longer in `live` (see cache.SqliteCache.prune)."""
        return self._cache.prune(live)


if __name__ == "__main__":
    import os
    import shutil
    import sqlite3
    import tempfile

    import numpy as np

    tmp = os.path.realpath(tempfile.mkdtemp())
    try:
        path = os.path.join(tmp, "cache", "audio.sqlite")   # parent dirs are created
        cache = AudioCache(path)
        info = {"duration": 123.5, "format": "MP3", "bitrate": 192, "lossless": False,
                "artist": "The Band", "title": "Our Tune", "album": "Album"}
        chroma = np.arange(40 * 12, dtype=np.uint8).reshape(40, 12)
        cache.put_many([("/a.mp3", 1000, 100.0, 1, info, chroma)])

        row = cache.get("/a.mp3", 1000, 100.0, 1)
        assert row is not None
        assert row["info"] == info, row["info"]
        assert row["chroma"] is not None and np.array_equal(row["chroma"], chroma)

        # failure sentinel: undecodable file keeps its info, chroma None, and is a HIT
        cache.put_many([("/bad.mp3", 5, 5.0, 1, info, None)])
        row = cache.get("/bad.mp3", 5, 5.0, 1)
        assert row is not None and row["chroma"] is None and row["info"]["title"] == "Our Tune"

        # bytes chroma is accepted like an ndarray
        cache.put_many([("/b.mp3", 10, 10.0, 1, info, chroma.tobytes())])
        row = cache.get("/b.mp3", 10, 10.0, 1)
        assert row is not None and np.array_equal(row["chroma"], chroma)

        # staleness: size, mtime and algorithm version each invalidate
        assert cache.get("/a.mp3", 1001, 100.0, 1) is None
        assert cache.get("/a.mp3", 1000, 101.0, 1) is None
        assert cache.get("/a.mp3", 1000, 100.0, 2) is None

        # corruption tolerance: a truncated blob (killed process, full disk) is a
        # miss, not a ValueError from np.frombuffer(...).reshape(-1, 12)
        cache.close()
        db = sqlite3.connect(path)
        blob = db.execute("SELECT value FROM cache WHERE path = '/a.mp3'").fetchone()[0]
        db.execute("UPDATE cache SET value = ? WHERE path = '/a.mp3'", (blob[: len(blob) - 7],))
        db.commit()
        db.close()
        cache = AudioCache(path)
        assert cache.get("/a.mp3", 1000, 100.0, 1) is None        # short chroma: miss
        # a corrupt head length is a miss too
        db = sqlite3.connect(path)
        db.execute("UPDATE cache SET value = ? WHERE path = '/a.mp3'", (b"\xff\xff",))
        db.commit()
        db.close()
        assert cache.get("/a.mp3", 1000, 100.0, 1) is None
        cache.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("audiocache OK")
