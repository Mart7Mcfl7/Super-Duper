"""Find the same video saved more than once (whole-file copies).

Not byte-for-byte: re-encodes, resized, recompressed or watermarked copies are
matched by how they LOOK. A "fingerprint" is a few frames sampled at fixed
fractions of the duration, each reduced to a 64-bit difference hash (the same
idea as the similar-pictures search). Only a handful of frames per file are
decoded, never the whole video, so a scan is cheap; results are cached.

Finding a short clip INSIDE a longer video is out of scope on purpose: copies
are compared position by position, so a copy with a different start will not match.

Needs the optional packages av (PyAV, bundles FFmpeg) and numpy
(pip install -r requirements-video.txt). They are imported lazily.
"""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import threading
from concurrent.futures import ProcessPoolExecutor
from typing import Callable, Optional

VERSION = 1
SAMPLES = 8                  # frames sampled per video
HASH_BITS = 64               # bits per sampled frame
# Maximum MEAN number of differing bits (of 64) over the sampled frames.
# Measured: resized / recompressed / watermarked copies land at ~4-8, unrelated videos at 28+.
SENSITIVITY = {"Strict": 6, "Normal": 10, "Loose": 14}
DEFAULT_SENSITIVITY = "Normal"
DURATION_ABS = 1.0           # copies may differ in length by this many seconds...
DURATION_REL = 0.02          # ...or this fraction of the length, whichever is bigger
ASPECT_TOLERANCE = 0.10      # shapes (width/height as displayed) may differ by 10 %
FLAT_RANGE = 12              # a frame whose brightness range is below this has no detail
MIN_INFORMATIVE = 4          # frames with detail (in both videos) needed to compare them
MAX_DECODE_STEPS = 150       # frames decoded after a seek while looking for the target time

VIDEO_EXTENSIONS = {
    "mp4", "m4v", "mov", "mkv", "webm", "avi", "wmv", "flv", "mpg", "mpeg", "m2ts", "mts",
    "ts", "3gp", "3g2", "ogv", "vob", "divx",
}


def is_video(name: str) -> bool:
    return os.path.splitext(name)[1][1:].lower() in VIDEO_EXTENSIONS


def default_workers() -> int:
    return min(max((os.cpu_count() or 2) // 2, 2), 12)


# --- fingerprinting ----------------------------------------------------------

def frame_hash(gray64, rotation: int = 0):
    """(8 bytes of hash, informative) for a 64x64 grey frame (numpy uint8 array).

    The frame is turned upright first (phones store video sideways plus a note),
    so a copy that was saved already upright still matches. 8 rows of 9 block
    averages are compared left to right: bit = brighter than the right neighbour.
    """
    import numpy as np

    g = np.rot90(gray64, k=int(round(rotation / 90.0)) % 4) if rotation else gray64
    blocks = g[:, :63].reshape(8, 8, 9, 7).mean(axis=(1, 3))
    informative = float(blocks.max() - blocks.min()) >= FLAT_RANGE
    bits = (blocks[:, :-1] > blocks[:, 1:]).flatten()
    return np.packbits(bits).tobytes(), informative


def fingerprint(path: str):
    """(hashes 8*8 bytes, mask, duration s, display width, display height).

    mask bit i is set when sampled frame i was decoded and has detail. Raises on a
    file that is not a readable video.
    """
    import av

    container = av.open(path)
    try:
        if not container.streams.video:
            raise ValueError("no video stream")
        stream = container.streams.video[0]
        duration = (container.duration or 0) / 1_000_000.0
        if duration <= 0 and stream.duration and stream.time_base:
            duration = float(stream.duration * stream.time_base)
        if duration <= 0:
            raise ValueError("unknown duration")
        hashes = bytearray(SAMPLES * 8)
        mask = 0
        width = height = 0
        for i in range(SAMPLES):
            target = duration * (i + 0.5) / SAMPLES
            container.seek(int(target * 1_000_000), backward=True, stream=None)
            got = None
            for step, frame in enumerate(container.decode(stream)):
                got = frame
                if frame.time is None or frame.time >= target - 0.05 or step >= MAX_DECODE_STEPS:
                    break
            if got is None:
                continue
            rotation = int(getattr(got, "rotation", 0) or 0)
            if not width:
                width, height = got.width, got.height
                if int(round(rotation / 90.0)) % 2:
                    width, height = height, width  # shown on its side
            grey = got.reformat(width=64, height=64, format="gray").to_ndarray()
            h, informative = frame_hash(grey, rotation)
            hashes[i * 8:(i + 1) * 8] = h
            if informative:
                mask |= 1 << i
        return bytes(hashes), mask, duration, width, height
    finally:
        container.close()


def compute_one(path: str) -> tuple:
    """(path, hashes, mask, duration, width, height, error). Worker-process entry."""
    try:
        hashes, mask, duration, width, height = fingerprint(path)
    except Exception as exc:  # a corrupt file must not stop the search
        return path, b"", 0, 0.0, 0, 0, str(exc) or type(exc).__name__
    return path, hashes, mask, duration, width, height, ""


# --- cache -------------------------------------------------------------------

class VideoCache:
    """SQLite cache of fingerprints, validated by size, mtime and algorithm version."""

    def __init__(self, path: str) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS vid (path TEXT PRIMARY KEY, size INTEGER, "
                "mtime REAL, ver INTEGER, mask INTEGER, dur REAL, w INTEGER, h INTEGER, hash BLOB)"
            )
            self._db.commit()

    def get(self, path: str, size: int, mtime: float):
        """(hashes, mask, duration, w, h) | (b"", 0, 0.0, 0, 0) for an unreadable file | None."""
        with self._lock:
            row = self._db.execute(
                "SELECT size, mtime, ver, mask, dur, w, h, hash FROM vid WHERE path = ?", (path,)
            ).fetchone()
        if row is None or row[0] != size or abs(row[1] - mtime) > 0.001 or row[2] != VERSION:
            return None
        return bytes(row[7] or b""), row[3], row[4], row[5], row[6]

    def put_many(self, rows) -> None:
        """rows: (path, size, mtime, hashes, mask, duration, w, h)."""
        data = [(p, s, m, VERSION, mask, dur, w, h, hb) for p, s, m, hb, mask, dur, w, h in rows]
        with self._lock:
            self._db.executemany("INSERT OR REPLACE INTO vid VALUES (?,?,?,?,?,?,?,?,?)", data)
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()


# --- matching ----------------------------------------------------------------

def _popcount(a):
    import numpy as np

    if hasattr(np, "bitwise_count"):
        return np.bitwise_count(a).astype(np.int16)
    table = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)
    return table[a.view(np.uint8).reshape(a.shape + (8,))].sum(axis=-1).astype(np.int16)


def find_matches(items: list, max_bits: float, cancel_flag=None, progress_cb=None) -> list:
    """items: dicts with "hashes" (64 bytes), "mask", "duration" and "ratio".

    Returns edges (i, j, mean differing bits) for every pair that is close in
    length and shape and whose sampled frames agree. Videos are sorted by length so
    each one is only compared with the few whose length is close to its own.
    """
    import numpy as np

    n = len(items)
    if n < 2:
        return []
    order = sorted(range(n), key=lambda k: items[k]["duration"])
    words = np.frombuffer(b"".join(items[k]["hashes"] for k in order),
                          dtype="<u8").reshape(n, SAMPLES)
    mask = np.array([items[k]["mask"] for k in order], dtype=np.int64)
    dur = np.array([items[k]["duration"] for k in order], dtype=np.float64)
    ratio = np.array([items[k]["ratio"] for k in order], dtype=np.float64)
    bit_index = np.arange(SAMPLES, dtype=np.int64)
    edges = []
    for a in range(n - 1):
        if cancel_flag is not None and cancel_flag.is_set():
            return []
        window = max(DURATION_ABS, DURATION_REL * dur[a])
        hi = int(np.searchsorted(dur, dur[a] + window, side="right"))
        if hi > a + 1:
            idx = np.arange(a + 1, hi)
            ok = np.abs(ratio[idx] / ratio[a] - 1.0) <= ASPECT_TOLERANCE
            idx = idx[ok]
            if idx.size:
                both = (mask[idx] & mask[a])[:, None] >> bit_index[None, :] & 1   # frames with detail in both
                count = both.sum(axis=1)
                bits = _popcount(words[idx] ^ words[a])
                mean = (bits * both).sum(axis=1) / np.maximum(count, 1)
                good = (count >= MIN_INFORMATIVE) & (mean <= max_bits)
                for j, m in zip(idx[good], mean[good]):
                    edges.append((order[a], order[int(j)], float(m)))
        if progress_cb is not None and (a % 500 == 0 or a == n - 2):
            progress_cb(a + 1, n - 1)
    return edges


def cluster(n: int, edges: list) -> list[list[int]]:
    """Groups where EVERY PAIR is a match (linking A~B and B~C alone could chain A to a C
    that looks nothing like it). `edges` only holds pairs already within the threshold."""
    adjacent: dict[int, set] = {}
    for i, j, _d in edges:
        adjacent.setdefault(i, set()).add(j)
        adjacent.setdefault(j, set()).add(i)
    parent = {k: k for k in adjacent}

    def root(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, j, _d in edges:
        a, b = root(i), root(j)
        if a != b:
            parent[a] = b
    comps: dict[int, list[int]] = {}
    for k in adjacent:
        comps.setdefault(root(k), []).append(k)
    out = []
    for members in comps.values():
        rest = sorted(members)
        while len(rest) >= 2:
            near = {m: [o for o in rest if o in adjacent[m]] for m in rest}
            centre = max(rest, key=lambda m: (len(near[m]), -m))
            if not near[centre]:
                break
            group = [centre]
            for o in sorted(near[centre]):
                if all(o in adjacent[m] for m in group):
                    group.append(o)
            group.sort()
            out.append(group)
            rest = [m for m in rest if m not in group]
    return out


def _keep_key(f: dict) -> tuple:
    return (f["width"] * f["height"], f["size"], -len(f["path"]))


def suggest_keeper(files: list) -> int:
    """Index of the copy to keep: most pixels, then biggest file, then shortest path."""
    return max(range(len(files)), key=lambda k: _keep_key(files[k]))


def _distance(a: bytes, b: bytes, ma: int, mb: int) -> float:
    both = [i for i in range(SAMPLES) if (ma >> i) & 1 and (mb >> i) & 1]
    if not both:
        return float(HASH_BITS)
    return sum(bin(int.from_bytes(a[i * 8:(i + 1) * 8], "big")
                   ^ int.from_bytes(b[i * 8:(i + 1) * 8], "big")).count("1") for i in both) / len(both)


def find_video_duplicates(
    entries,
    cache_path: Optional[str] = None,
    workers: Optional[int] = None,
    max_bits: float = SENSITIVITY[DEFAULT_SENSITIVITY],
    progress_cb: Optional[Callable[[str, int, int], None]] = None,
    cancel_flag: Optional[threading.Event] = None,
) -> list[dict]:
    """Groups of the same video: {"title", "files", "keeper", "score"}.

    entries are scanner.FileEntry objects (non-videos are ignored). Each file dict has
    path, name, folder, size, mtime, width, height, duration and "bits" (mean differing
    bits of 64 from the suggested keeper). Returns [] if cancelled.
    """
    def report(phase, done, total):
        if progress_cb is not None:
            progress_cb(phase, done, total)

    def cancelled():
        return cancel_flag is not None and cancel_flag.is_set()

    files = [e for e in entries if is_video(e.name)]
    if len(files) < 2:
        return []
    workers = default_workers() if workers is None else workers
    by_path = {e.path: e for e in files}
    info: dict[str, tuple] = {}
    cache = VideoCache(cache_path) if cache_path else None
    try:
        todo = []
        for e in files:
            row = cache.get(e.path, e.size, e.mtime) if cache else None
            if row is None:
                todo.append(e)
            else:
                info[e.path] = row
        total = len(todo)
        report("Sampling video frames", 0, total)
        batch, done = [], 0

        def store(rows):
            if cache and rows:
                cache.put_many(rows)

        def accept(result):
            nonlocal done
            path, hashes, mask, duration, width, height, _err = result
            info[path] = (hashes, mask, duration, width, height)
            e = by_path[path]
            batch.append((path, e.size, e.mtime, hashes, mask, duration, width, height))
            done += 1
            if done % 5 == 0 or done == total:
                report("Sampling video frames", done, total)
            if len(batch) >= 50:
                store(batch[:])
                batch.clear()

        if workers and total > 8:
            ctx = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(workers, mp_context=ctx) as pool:
                for result in pool.map(compute_one, [e.path for e in todo], chunksize=2):
                    accept(result)
                    if cancelled():
                        pool.shutdown(wait=True, cancel_futures=True)
                        break
        else:
            for e in todo:
                accept(compute_one(e.path))
                if cancelled():
                    break
        store(batch)
        if cancelled():
            return []
    finally:
        if cache:
            cache.close()

    usable = [e for e in files
              if info.get(e.path) and info[e.path][0]
              and bin(info[e.path][1]).count("1") >= MIN_INFORMATIVE
              and info[e.path][3] > 0 and info[e.path][4] > 0]
    items = [{"hashes": info[e.path][0], "mask": info[e.path][1], "duration": info[e.path][2],
              "ratio": info[e.path][3] / info[e.path][4]} for e in usable]
    edges = find_matches(items, max_bits, cancel_flag,
                         lambda d, t: report("Comparing videos", d, t))
    if cancelled():
        return []

    groups = []
    for members in cluster(len(items), edges):
        fdicts = []
        for i in sorted(members, key=lambda k: usable[k].path):
            e = usable[i]
            hashes, _mask, duration, w, h = info[e.path]
            fdicts.append({"path": e.path, "name": e.name, "folder": os.path.dirname(e.path),
                           "size": e.size, "mtime": e.mtime, "width": w, "height": h,
                           "duration": duration, "_i": i})
        keeper = suggest_keeper(fdicts)
        ki = fdicts[keeper]["_i"]
        worst = 0.0
        for f in fdicts:
            i = f.pop("_i")
            f["bits"] = 0.0 if i == ki else _distance(
                items[i]["hashes"], items[ki]["hashes"], items[i]["mask"], items[ki]["mask"])
            worst = max(worst, f["bits"])
        groups.append({"title": fdicts[keeper]["name"], "files": fdicts, "keeper": keeper,
                       "score": 1.0 - worst / HASH_BITS})
    groups.sort(key=lambda g: -(sum(f["size"] for f in g["files"]) - max(f["size"] for f in g["files"])))
    return groups


if __name__ == "__main__":
    import shutil
    import sys
    import tempfile
    from fractions import Fraction

    import av
    import numpy as np

    import scanner

    def clip(path, seed, w=160, h=120, fps=12, secs=6, crf=None, bitrate=None,
             watermark=False, flat=False, size=None):
        """A deterministic busy clip: coloured blocks that move, different per seed."""
        rnd = np.random.default_rng(seed)
        base_w, base_h = 160, 120
        rects = [(int(rnd.integers(0, base_w - 40)), int(rnd.integers(0, base_h - 40)),
                  int(rnd.integers(20, 70)), int(rnd.integers(20, 70)),
                  rnd.integers(0, 256, 3), rnd.integers(-3, 4, 2)) for _ in range(9)]
        bg = rnd.integers(0, 256, 3)
        container = av.open(path, "w")
        codec = "libx264" if "libx264" in av.codecs_available else "mpeg4"
        stream = container.add_stream(codec, rate=fps)
        stream.width, stream.height, stream.pix_fmt = w, h, "yuv420p"
        if bitrate:
            stream.bit_rate = bitrate
        elif crf and codec == "libx264":
            stream.options = {"crf": str(crf)}
        for n in range(fps * secs):
            img = np.empty((base_h, base_w, 3), dtype=np.uint8)
            img[:] = 128 if flat else bg
            if not flat:
                for k, (x, y, rw, rh, col, vel) in enumerate(rects):
                    x2 = (x + vel[0] * n) % (base_w - rw if base_w > rw else 1)
                    y2 = (y + vel[1] * n) % (base_h - rh if base_h > rh else 1)
                    img[int(y2):int(y2) + rh, int(x2):int(x2) + rw] = col
            if watermark:
                img[-20:-4, -50:-4] = 255
            frame = av.VideoFrame.from_ndarray(img, format="rgb24").reformat(
                width=w, height=h, format="yuv420p")
            frame.pts, frame.time_base = n, Fraction(1, fps)
            for pkt in stream.encode(frame):
                container.mux(pkt)
        for pkt in stream.encode():
            container.mux(pkt)
        container.close()

    td = tempfile.mkdtemp()
    try:
        clip(os.path.join(td, "a.mp4"), seed=1)
        clip(os.path.join(td, "a_small.mp4"), seed=1, w=120, h=90, crf=30)
        clip(os.path.join(td, "a_lowbit.mp4"), seed=1, bitrate=40_000)
        clip(os.path.join(td, "a_wm.mp4"), seed=1, watermark=True)
        clip(os.path.join(td, "b.mp4"), seed=2)
        clip(os.path.join(td, "c_long.mp4"), seed=1, secs=14)      # same scene, very different length
        clip(os.path.join(td, "black.mp4"), seed=3, flat=True)
        clip(os.path.join(td, "black2.mp4"), seed=4, flat=True)
        open(os.path.join(td, "broken.mp4"), "wb").write(b"not a video")

        entries, _ = scanner.scan([td], [])
        cache_file = os.path.join(td, "cache", "videos.sqlite")
        for workers in (0, 2):
            groups = find_video_duplicates(entries, cache_path=cache_file, workers=workers)
            names = [sorted(f["name"] for f in g["files"]) for g in groups]
            assert names == [["a.mp4", "a_lowbit.mp4", "a_small.mp4", "a_wm.mp4"]], (workers, names)
            g = groups[0]
            assert g["files"][g["keeper"]]["name"] in ("a.mp4", "a_wm.mp4", "a_lowbit.mp4"), "keeper = most pixels"
            assert all(f["bits"] <= SENSITIVITY["Normal"] for f in g["files"])
        # cache: a second run needs no sampling at all
        calls = []
        find_video_duplicates(entries, cache_path=cache_file, workers=0,
                              progress_cb=lambda ph, d, t: calls.append((ph, t)))
        assert ("Sampling video frames", 0) in calls, calls
        # unrelated clips, flat (black) clips, a different-length clip and a broken file never join
        for sens in SENSITIVITY.values():
            flat_in = [f["name"] for g in find_video_duplicates(entries, workers=0, max_bits=sens)
                       for f in g["files"]]
            for stray in ("b.mp4", "c_long.mp4", "black.mp4", "black2.mp4", "broken.mp4"):
                assert stray not in flat_in, (sens, stray, flat_in)
        # clustering: A~B and B~C link up, but C is not a match for A, so it must not join A's group
        groups_idx = cluster(4, [(0, 1, 3.0), (1, 2, 3.0), (2, 3, 3.0)])
        assert not any({0, 2} <= set(g) for g in groups_idx), groups_idx
        # sideways storage: a frame stored rotated hashes like the upright one once turned back
        rnd = np.random.default_rng(5)
        upright = (rnd.random((64, 64)) * 255).astype(np.uint8)
        sideways = np.rot90(upright, k=1)                       # stored turned 90 degrees
        assert frame_hash(sideways, rotation=-90)[0] == frame_hash(upright, 0)[0], "rotation"
        # cancel
        ev = threading.Event()
        ev.set()
        assert find_video_duplicates(entries, workers=0, cancel_flag=ev) == []
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("videos self-test OK")
