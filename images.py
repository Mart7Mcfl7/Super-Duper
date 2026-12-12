"""Find near-duplicate pictures: the same photo resized, re-saved, recompressed
or with small edits, which a byte-for-byte comparison cannot see.

Each image is reduced to a 128-bit "look" hash (two difference hashes, one for
horizontal and one for vertical brightness changes, from a 9x8 / 8x9 greyscale
thumbnail). Two pictures are near-duplicates when few of those bits differ and
their shapes (aspect ratios) agree. The hashing uses Qt's image decoders, so no
Pillow or system tools are needed; the comparison needs numpy (optional extra).

Limits: it matches the same picture, not "similar subjects"; rotated or heavily
cropped copies are not matched; flat / near-blank pictures are skipped because
their hash carries no information.
"""

from __future__ import annotations

import os
import struct
import threading
from typing import Callable, Iterable, Optional

import poolrun
from cache import SqliteCache
from grouping import cluster
from util import default_workers, popcount

VERSION = 2
HASH_BITS = 128
# Maximum number of differing bits (of 128) for each sensitivity.
SENSITIVITY = {"Strict": 6, "Normal": 12, "Loose": 20}
DEFAULT_SENSITIVITY = "Normal"
ASPECT_TOLERANCE = 0.10      # shapes may differ by 10 % (width/height ratio)
COLOUR_TOLERANCE = 40        # mean difference (0-255) of the 2x2 average colours
FLAT_RANGE = 12              # grey range below this = no usable detail
THUMB = 64                   # decode size (Qt can scale JPEGs while decoding)
HASH_BYTES = HASH_BITS // 8 + 12   # 16 look-bit bytes + 12 colour bytes


# --- hashing -----------------------------------------------------------------

def _grey_rows(img, w: int, h: int):
    from PySide6.QtCore import Qt

    small = img.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return [[small.pixel(x, y) & 0xFF for x in range(w)] for y in range(h)]


def hash_image(path: str):
    """(hash+colour bytes (28), width, height, flat) or None when Qt cannot decode it.

    width/height are the picture's real size after applying the EXIF rotation.
    Runs in worker processes: needs no QApplication.
    """
    from PySide6.QtCore import QSize, Qt
    from PySide6.QtGui import QImage, QImageIOHandler, QImageReader

    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if not reader.canRead():
        return None
    width, height = size.width(), size.height()
    # A quarter turn shows the picture on its side, so the DISPLAYED width and
    # height swap. Listed by NAME, not by a bit test: reader.size() is the RAW
    # size and transformation() says how the shown orientation relates to it.
    # The old `transformation() & Rotate90` only looked right because of this
    # Qt's numeric values (exactly the four quarter-turn members carry bit 4);
    # a `Rotate90 | Rotate270` mask would also catch Mirror, Flip and
    # Rotate180, none of which swap the dimensions.
    T = QImageIOHandler.Transformation
    sideways = (T.TransformationRotate90, T.TransformationRotate270,
                T.TransformationMirrorAndRotate90, T.TransformationFlipAndRotate90)
    if size.isValid() and reader.transformation() in sideways:
        width, height = height, width  # EXIF says the picture is shown turned on its side
    reader.setScaledSize(QSize(THUMB, THUMB))
    img = reader.read()
    if img.isNull():
        return None
    if width <= 0 or height <= 0:
        width, height = img.width(), img.height()
    img_rgb = img.convertToFormat(QImage.Format_RGB32)
    img = img.convertToFormat(QImage.Format_Grayscale8)

    horiz = _grey_rows(img, 9, 8)
    vert = _grey_rows(img, 8, 9)
    tiny = img_rgb.scaled(2, 2, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    colour = bytes(v for y in range(2) for x in range(2) for v in (
        tiny.pixelColor(x, y).red(), tiny.pixelColor(x, y).green(), tiny.pixelColor(x, y).blue()))
    flat = (max(max(r) for r in horiz) - min(min(r) for r in horiz)) < FLAT_RANGE
    bits = 0
    for row in horiz:
        for x in range(8):
            bits = (bits << 1) | (1 if row[x] > row[x + 1] else 0)
    for y in range(8):
        for x in range(8):
            bits = (bits << 1) | (1 if vert[y][x] > vert[y + 1][x] else 0)
    return bits.to_bytes(16, "big") + colour, width, height, flat  # 16 hash bytes + 12 colour bytes


def compute_one(path: str) -> tuple:
    """(path, hash bytes or b"", width, height, flat, error). Worker-process entry."""
    try:
        result = hash_image(path)
    except Exception as exc:  # a corrupt file must not stop the search
        return path, b"", 0, 0, False, str(exc) or type(exc).__name__
    if result is None:
        return path, b"", 0, 0, False, "cannot be decoded"
    h, w, ht, flat = result
    return path, h, w, ht, flat, ""


# --- cache -------------------------------------------------------------------

class ImageCache:
    """SQLite cache of image hashes, validated by size, mtime and algorithm version.

    Thin adapter over cache.SqliteCache (the storage, freshness rule, failure
    sentinel, corruption handling and batching are shared with the audio,
    video and model caches): one blob per file = a 9-byte header (width,
    height, flat flag) + 28 hash bytes. An empty hash section is the failure
    sentinel (a file Qt cannot decode, remembered so it is not retried until
    the file changes); a blob that is neither of those lengths is a truncated
    write and counts as a miss.
    """

    _HEAD = 9                            # struct.pack(">iiB", w, h, flat)

    def __init__(self, path: str) -> None:
        self._cache = SqliteCache(path, valid=self._valid)

    @staticmethod
    def _valid(blob: bytes) -> bool:
        return len(blob) in (0, ImageCache._HEAD, ImageCache._HEAD + HASH_BYTES)

    def get(self, path: str, size: int, mtime: float):
        """(hash, w, h, flat) | (b"", 0, 0, False) for an undecodable file | None if unknown/stale."""
        blob = self._cache.get(path, size, mtime, VERSION)
        if blob is None:
            return None
        if len(blob) != self._HEAD + HASH_BYTES:
            return b"", 0, 0, False                    # the failure sentinel
        w, h, flat = struct.unpack(">iiB", blob[:self._HEAD])
        return blob[self._HEAD:], w, h, bool(flat)

    def put_many(self, rows) -> None:
        """rows: (path, size, mtime, hash bytes, w, h, flat)."""
        self._cache.put_many(
            (p, s, m, VERSION, struct.pack(">iiB", w, h, int(bool(flat))) + hb)
            for p, s, m, hb, w, h, flat in rows
        )

    def close(self) -> None:
        self._cache.close()

    def prune(self, live: Iterable[str]) -> int:
        """Delete rows whose path is no longer in `live` (see cache.SqliteCache.prune)."""
        return self._cache.prune(live)


# --- matching ----------------------------------------------------------------

def find_matches(items: list, max_bits: int, cancel_flag=None, progress_cb=None) -> list:
    """items: dicts with "hash" (28 bytes: 16 look bits + 12 colour bytes) and "ratio" (width/height).

    Returns edges (i, j, differing_bits) for every pair within max_bits whose
    shapes agree. Vectorised with numpy: one row against all later rows.
    """
    import numpy as np

    n = len(items)
    if n < 2:
        return []
    words = np.frombuffer(b"".join(i["hash"][:16] for i in items), dtype=">u8").reshape(n, 2).astype(np.uint64)
    colour = np.frombuffer(b"".join(i["hash"][16:28] for i in items), dtype=np.uint8).reshape(n, 12).astype(np.int16)
    ratio = np.array([i["ratio"] for i in items], dtype=np.float64)
    edges = []
    for i in range(n - 1):
        if cancel_flag is not None and cancel_flag.is_set():
            return []
        x = words[i + 1:] ^ words[i]
        dist = popcount(x[:, 0]) + popcount(x[:, 1])
        idx = np.nonzero(dist <= max_bits)[0]
        if idx.size:
            j = idx + i + 1
            ok = np.abs(ratio[j] / ratio[i] - 1.0) <= ASPECT_TOLERANCE
            ok &= np.abs(colour[j] - colour[i]).mean(axis=1) <= COLOUR_TOLERANCE
            for jj, d in zip(j[ok], dist[idx][ok]):
                edges.append((i, int(jj), int(d)))
        if progress_cb is not None and (i % 500 == 0 or i == n - 2):
            progress_cb(i + 1, n - 1)
    return edges


_LOSSLESS = {".png", ".bmp", ".tif", ".tiff"}


def _keep_key(f: dict) -> tuple:
    lossless = os.path.splitext(f["name"])[1].lower() in _LOSSLESS
    return (f["width"] * f["height"], lossless, f["size"], -len(f["path"]))


def suggest_keeper(files: list) -> int:
    """Index of the copy to keep: most pixels, then lossless, then biggest file, then shortest path."""
    return max(range(len(files)), key=lambda k: _keep_key(files[k]))


def find_image_duplicates(
    entries,
    cache_path: Optional[str] = None,
    workers: Optional[int] = None,
    max_bits: int = SENSITIVITY[DEFAULT_SENSITIVITY],
    progress_cb: Optional[Callable[[str, int, int], None]] = None,
    cancel_flag: Optional[threading.Event] = None,
) -> list[dict]:
    """Groups of near-duplicate pictures: {"title", "files", "keeper", "score"}.

    entries are scanner.FileEntry objects (non-images are ignored). Each file dict
    has path, name, folder, size, mtime, width, height and "bits" (how many of the
    128 hash bits differ from the suggested keeper). Returns [] if cancelled.
    """
    import thumbs

    def report(phase, done, total):
        if progress_cb is not None:
            progress_cb(phase, done, total)

    def cancelled():
        return cancel_flag is not None and cancel_flag.is_set()

    files = [e for e in entries if thumbs.is_image(e.name)]
    if len(files) < 2:
        return []
    workers = default_workers() if workers is None else workers
    by_path = {e.path: e for e in files}
    info: dict[str, tuple] = {}
    cache = ImageCache(cache_path) if cache_path else None
    try:
        todo = []
        for e in files:
            row = cache.get(e.path, e.size, e.mtime) if cache else None
            if row is None:
                todo.append(e)
            else:
                info[e.path] = row
        if cache:
            cache.prune(e.path for e in files)     # rows of deleted files go; one table pass

        def store(results):
            if cache:
                cache.put_many(
                    (p, by_path[p].size, by_path[p].mtime, hb, w, h, flat)
                    for p, hb, w, h, flat, _err in results
                )

        def accept(result):
            path, hb, w, h, flat, _err = result
            info[path] = (hb, w, h, flat)

        if poolrun.run(
            [e.path for e in todo], compute_one, accept, store,
            workers=workers, chunksize=8, pool_min=16,
            batch_size=200, report_every=25,
            phase="Hashing pictures", report=report, cancel_flag=cancel_flag,
        ):
            return []
    finally:
        if cache:
            cache.close()

    usable = [e for e in files
              if info.get(e.path) and info[e.path][0] and not info[e.path][3]
              and info[e.path][1] > 0 and info[e.path][2] > 0]
    items = [{"hash": info[e.path][0], "ratio": info[e.path][1] / info[e.path][2]} for e in usable]
    edges = find_matches(items, max_bits, cancel_flag,
                         lambda d, t: report("Comparing pictures", d, t))
    if cancelled():
        return []

    # Every pair inside a group must itself be an edge (Hamming bits, aspect
    # AND colour): grouping.cluster chains the links into cliques, so a file
    # far from a group's centre is left out (min_size=2: no one-file groups).
    comps = cluster(len(items), edges, min_size=2)   # a one-file "group" has nothing to compare

    groups = []
    for members in comps:
        fdicts = []
        for i in sorted(members, key=lambda k: usable[k].path):
            e = usable[i]
            _hb, w, h, _flat = info[e.path]
            fdicts.append({"path": e.path, "name": e.name, "folder": os.path.dirname(e.path),
                           "size": e.size, "mtime": e.mtime, "width": w, "height": h,
                           "hash": info[e.path][0][:16]})
        keeper = suggest_keeper(fdicts)
        kh = int.from_bytes(fdicts[keeper]["hash"], "big")
        worst = 0
        for f in fdicts:
            f["bits"] = bin(int.from_bytes(f.pop("hash"), "big") ^ kh).count("1")
            worst = max(worst, f["bits"])
        groups.append({"title": fdicts[keeper]["name"], "files": fdicts, "keeper": keeper,
                       "score": 1.0 - worst / HASH_BITS})
    groups.sort(key=lambda g: -(sum(f["size"] for f in g["files"]) - max(f["size"] for f in g["files"])))
    return groups


if __name__ == "__main__":
    import shutil
    import struct
    import sys
    import tempfile

    import numpy as np  # noqa: F401  (this self-test needs the optional numpy)
    from PySide6.QtCore import QSize, Qt
    from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter

    app = QGuiApplication.instance() or QGuiApplication(sys.argv)
    import scanner

    def picture(seed: int, w=400, h=300) -> QImage:
        """A deterministic busy picture (blocks of distinct brightness) per seed."""
        import random

        rnd = random.Random(seed)
        img = QImage(w, h, QImage.Format_RGB32)
        p = QPainter(img)
        p.fillRect(0, 0, w, h, QColor(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)))
        for _ in range(40):
            p.fillRect(rnd.randrange(w), rnd.randrange(h), rnd.randrange(30, 160), rnd.randrange(30, 160),
                       QColor(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)))
        p.end()
        return img

    td = tempfile.mkdtemp()
    try:
        a, b = picture(1), picture(2)
        a.save(os.path.join(td, "a.png"))
        a.scaled(200, 150, Qt.IgnoreAspectRatio, Qt.SmoothTransformation).save(os.path.join(td, "a_small.jpg"), "JPG", 60)
        a.save(os.path.join(td, "a_q30.jpg"), "JPG", 30)
        b.save(os.path.join(td, "b.png"))
        picture(3).save(os.path.join(td, "c.png"))
        blank = QImage(300, 300, QImage.Format_RGB32)
        blank.fill(QColor(120, 120, 120))
        blank.save(os.path.join(td, "blank1.png"))
        blank.save(os.path.join(td, "blank2.png"))
        open(os.path.join(td, "broken.jpg"), "wb").write(b"not a jpeg")

        entries, _ = scanner.scan([td], [])
        cache_file = os.path.join(td, "cache", "images.sqlite")
        for workers in (0, 2):
            groups = find_image_duplicates(entries, cache_path=cache_file, workers=workers)
            names = [sorted(f["name"] for f in g["files"]) for g in groups]
            assert names == [["a.png", "a_q30.jpg", "a_small.jpg"]], (workers, names)
            g = groups[0]
            assert g["files"][g["keeper"]]["name"] == "a.png", "keeper = most pixels"
            assert all(f["bits"] <= SENSITIVITY["Normal"] for f in g["files"])
        # cache: a second run needs no hashing at all
        calls = []
        find_image_duplicates(entries, cache_path=cache_file, workers=0,
                              progress_cb=lambda ph, d, t: calls.append((ph, t)))
        assert ("Hashing pictures", 0) in calls, calls
        # Strict still groups the resize + recompress; unrelated pictures never join
        strict = find_image_duplicates(entries, workers=0, max_bits=SENSITIVITY["Strict"])
        assert all("b.png" not in [f["name"] for f in g["files"]] for g in strict)
        loose = find_image_duplicates(entries, workers=0, max_bits=SENSITIVITY["Loose"])
        assert all(not ({"b.png", "c.png"} & {f["name"] for f in g["files"]}) for g in loose)
        flat_in = [f["name"] for g in loose for f in g["files"]]
        assert "blank1.png" not in flat_in and "broken.jpg" not in flat_in
        # clustering: A~B and B~C link up, but C is far from A, so C must not join A's
        # group - and every linked file must land in SOME group (no silent drops)
        base = 0
        near_a = base ^ 0b1111            # 4 bits from A
        near_b = near_a ^ (0b1111 << 8)   # 4 bits from B, 8 from A
        far_c = near_b ^ (0b1111 << 16)   # 4 bits from B, 12 from A
        hs = [v.to_bytes(16, "big") + bytes(12) for v in (base, near_a, near_b, far_c)]
        groups_idx = cluster(4, [(0, 1, 4), (1, 2, 4), (2, 3, 4)])
        assert groups_idx == [[0, 1], [2, 3]], groups_idx
        assert all(bin(int.from_bytes(hs[a][:16], "big") ^ int.from_bytes(hs[b][:16], "big")).count("1") <= 8
                   for g in groups_idx for a in g for b in g), groups_idx
        assert not any({0, 3} <= set(g) for g in groups_idx), groups_idx
        # the pictures search never shows a one-file group: stranded nodes are dropped
        star = cluster(5, [(1, 2, 1), (1, 3, 1), (1, 4, 1)], min_size=2)
        assert star == [[1, 2]], star
        for sens in SENSITIVITY.values():
            assert all(len(g["files"]) >= 2 for g in find_image_duplicates(entries, workers=0, max_bits=sens))
        # EXIF orientation: the reported size is the DISPLAYED one. Orientations
        # 6 / 8 (a quarter turn) swap width and height; 2 / 3 (mirror / 180) do
        # not. QImage cannot write EXIF, so the JPEG gets a hand-built APP1
        # segment with a one-entry TIFF IFD (tag 274 = orientation).
        src = os.path.join(td, "exif_src.jpg")
        picture(42).save(src, "JPEG")
        jpeg = open(src, "rb").read()
        app0_len = struct.unpack(">H", jpeg[4:6])[0]
        cut = 2 + 2 + app0_len                           # end of the JFIF APP0 segment

        def oriented(name, orientation):
            tiff = struct.pack("<2sHI", b"II", 42, 8) + struct.pack("<H", 1)
            tiff += struct.pack("<HHII", 274, 3, 1, orientation) + struct.pack("<I", 0)
            body = b"Exif\0\0" + tiff
            seg = b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body
            path = os.path.join(td, name)
            open(path, "wb").write(jpeg[:cut] + seg + jpeg[cut:])
            return path

        h_plain = hash_image(src)
        assert (h_plain[1], h_plain[2]) == (400, 300), h_plain[1:3]
        for orientation, dims in ((6, (300, 400)), (8, (300, 400)),
                                  (3, (400, 300)), (2, (400, 300))):
            res = hash_image(oriented(f"exif_{orientation}.jpg", orientation))
            assert res is not None and (res[1], res[2]) == dims, (orientation, res[1:3])
        # a quarter turn really turns the picture: the hash changes
        assert hash_image(oriented("exif_6b.jpg", 6))[0] != h_plain[0]
        # colour: same structure but very different average colour is not a match
        red, green = picture(7), picture(7)
        pr = QPainter(red); pr.fillRect(0, 0, 400, 300, QColor(255, 0, 0, 90)); pr.end()
        pg = QPainter(green); pg.fillRect(0, 0, 400, 300, QColor(0, 160, 0, 200)); pg.end()
        d2 = os.path.join(td, "col"); os.makedirs(d2)
        red.save(os.path.join(d2, "r.png")); green.save(os.path.join(d2, "g.png"))
        ce, _ = scanner.scan([d2], [])
        assert find_image_duplicates(ce, workers=0, max_bits=SENSITIVITY["Loose"]) == [], "different colours must not match"
        # cancel
        ev = threading.Event()
        ev.set()
        assert find_image_duplicates(entries, workers=0, cancel_flag=ev) == []
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("images self-test OK")
