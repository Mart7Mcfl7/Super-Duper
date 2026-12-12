"""Find the same 3D model (STL) saved more than once, whatever happened to the file.

Byte-for-byte comparison cannot see a model that was re-exported, repaired, moved,
rotated or saved by another program. This compares the SHAPE instead.

Each model is reduced to a small fingerprint that does not change when the model is
moved or rotated: it is turned into a standard orientation (along its principal
axes) and drawn as a 96 x 96 x 96 "shell" of occupied cells, in a
version grown by one cell as well. Two models are alike when almost all of one's
shell lies within a cell of the other's, in the best of the 24 ways the standard
orientation can be turned, and the best mirrored match is tracked separately, so a
left part and its right-hand twin are recognised as mirror images, not as copies.

Matching is split from grouping: the search keeps every pair that is at least
`FLOOR` alike (with its scores), and `build_groups` turns those pairs into groups
for any strictness, size tolerance and mirror setting, instantly. That is what lets
the review window re-group live without scanning again.

Needs numpy (pip install -r requirements-images.txt); it is imported lazily.
"""

from __future__ import annotations

import itertools
import math
import os
import struct
import threading
import zlib
from typing import Callable, Iterable, Optional

import poolrun
from cache import SqliteCache
from grouping import cluster
from util import default_workers

VERSION = 2
GRID = 96                    # cells per side of the shell grid (about 1 % of the longest side)
SAMPLES = 150_000            # points drawn on the surface of each model
HIST_BINS = 48
MAX_FILE_BYTES = 200 * 1024 * 1024
FLOOR = 0.70                 # pairs below this are never kept
EXT_GATE = 0.10              # proportions (shorter side / longest side) may differ by this much
HIST_GATE = 0.14             # and the distance-histogram shapes by this much (L1 / 2)
MIRROR_MARGIN = 0.03         # the mirrored fit must beat the straight fit by this to count as a mirror
# Match levels: the share of the shell that must agree.
SENSITIVITY = {"Strict": 0.99, "Normal": 0.97, "Loose": 0.92}
DEFAULT_SENSITIVITY = "Normal"
SIZE_TOLERANCE = 0.02        # "same size" = longest side within 2 %
MODEL_EXTENSIONS = {"stl"}

TIER_ORDER = ("identical", "same", "scaled", "mirror")
TIER_TITLES = {
    "identical": "Identical geometry (same model, saved again)",
    "same": "Same shape and size (moved, rotated, re-exported or lightly edited)",
    "scaled": "Same shape, but not the same size",
    "mirror": "Mirror images (left/right pairs: different parts, NOT copies)",
}


def is_model_file(name: str) -> bool:
    return os.path.splitext(name)[1][1:].lower() in MODEL_EXTENSIONS


# --- fingerprint -------------------------------------------------------------

def _shell(points, centre, longest):
    """Boolean GRID^3 array of the cells that contain a surface point."""
    import numpy as np

    cell = np.clip(np.floor(((points - centre) / longest + 0.5) * GRID).astype(np.int64), 0, GRID - 1)
    grid = np.zeros((GRID, GRID, GRID), dtype=bool)
    grid[cell[:, 0], cell[:, 1], cell[:, 2]] = True
    return grid


def _grow(grid):
    """The shell grown by one cell in every direction (a 3 x 3 x 3 neighbourhood)."""
    out = grid.copy()
    for axis in range(3):
        a = out.copy()
        sl_hi, sl_lo = [slice(None)] * 3, [slice(None)] * 3
        sl_hi[axis], sl_lo[axis] = slice(1, None), slice(None, -1)
        out[tuple(sl_hi)] |= a[tuple(sl_lo)]
        out[tuple(sl_lo)] |= a[tuple(sl_hi)]
    return out


def fingerprint(path: str) -> dict:
    """Fingerprint of one STL file. Raises on a file that is not a readable model."""
    import numpy as np

    import meshpreview

    if os.path.getsize(path) > MAX_FILE_BYTES:
        raise ValueError("file too large to fingerprint")
    tris = meshpreview.load_stl(path)
    n = len(tris)
    area = np.empty(n, dtype=np.float64)
    volume = 0.0
    for start in range(0, n, 500_000):                      # chunked: big meshes stay in memory
        t = tris[start:start + 500_000].astype(np.float64)
        cross = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
        area[start:start + len(t)] = 0.5 * np.linalg.norm(cross, axis=1)
        volume += float(np.einsum("ij,ij->i", t[:, 0], np.cross(t[:, 1], t[:, 2])).sum() / 6.0)
    total = float(area.sum())
    if not total > 0:
        raise ValueError("model has no surface")
    flat = tris.reshape(-1, 3)
    lo, hi = flat.min(axis=0).astype(np.float64), flat.max(axis=0).astype(np.float64)
    rng = np.random.default_rng(1)
    pick = rng.choice(n, size=SAMPLES, p=area / total)
    u, v = rng.random(SAMPLES), rng.random(SAMPLES)
    fold = u + v > 1
    u[fold], v[fold] = 1 - u[fold], 1 - v[fold]
    t = tris[pick].astype(np.float64)
    pts = t[:, 0] + u[:, None] * (t[:, 1] - t[:, 0]) + v[:, None] * (t[:, 2] - t[:, 0])
    mean = pts.mean(axis=0)
    w, vec = np.linalg.eigh(np.cov((pts - mean).T))
    vec = vec[:, ::-1]                                       # strongest axis first
    if np.linalg.det(vec) < 0:
        vec[:, 2] = -vec[:, 2]                               # a proper rotation, so mirroring stays detectable
    q = (pts - mean) @ vec
    qlo, qhi = q.min(axis=0), q.max(axis=0)
    ext = qhi - qlo
    longest = float(ext.max())
    shell = _shell(q, (qlo + qhi) / 2.0, longest)
    d = np.linalg.norm(q[:40000] - q[40000:80000], axis=1) / longest
    hist = np.histogram(d, bins=HIST_BINS, range=(0.0, 1.75))[0].astype(np.float32)
    hist /= hist.sum()
    return {"tris": n, "area": total, "volume": volume, "lo": lo, "hi": hi,
            "ext": (ext / longest).astype(np.float64), "longest": longest, "hist": hist,
            "shell": zlib.compress(np.packbits(shell).tobytes(), 3),
            "grown": zlib.compress(np.packbits(_grow(shell)).tobytes(), 3)}


def compute_one(path: str) -> tuple:
    """(path, fingerprint dict or None, error). Worker-process entry."""
    try:
        return path, fingerprint(path), ""
    except Exception as exc:  # a broken file must not stop the search
        return path, None, str(exc) or type(exc).__name__


# --- cache -------------------------------------------------------------------

# One cached fingerprint, packed into a single blob:
#   tris/area/volume/longest  as struct ">idd" + ">d"        (28 bytes)
#   lo, hi, ext               float64 x 3 each               (3 x 24 bytes)
#   hist                      float32 x HIST_BINS            (48 x 4 bytes)
#   shell, grown              zlib bytes, each 4-byte length prefixed
_HEAD = 28 + 3 * 24 + HIST_BINS * 4     # the fixed part: 292 bytes


def _pack(fp: dict) -> bytes:
    head = (struct.pack(">idd", fp["tris"], fp["area"], fp["volume"])
            + struct.pack(">d", fp["longest"])
            + fp["lo"].tobytes() + fp["hi"].tobytes() + fp["ext"].tobytes()
            + fp["hist"].tobytes())
    return (head + struct.pack(">I", len(fp["shell"])) + fp["shell"]
            + struct.pack(">I", len(fp["grown"])) + fp["grown"])


def _valid(blob: bytes) -> bool:
    """True when get() can unpack the blob: the empty failure sentinel, or the
    fixed header plus both length-prefixed shell sections ending exactly at the
    blob's end (a truncated write is a miss, not a crash in _unpack)."""
    if not blob:
        return True
    if len(blob) < _HEAD + 8:
        return False
    pos = _HEAD
    for _ in range(2):
        (n,) = struct.unpack_from(">I", blob, pos)
        pos += 4 + n
    return pos == len(blob)


class ModelCache:
    """SQLite cache of fingerprints, validated by size, mtime and algorithm version.

    Thin adapter over cache.SqliteCache (shared with the audio, picture and
    video caches): see _pack/_valid above for the payload. An unreadable file
    is remembered as the empty sentinel, so it is not retried until it changes.
    """

    def __init__(self, path: str) -> None:
        self._cache = SqliteCache(path, valid=_valid)

    def get(self, path: str, size: int, mtime: float):
        """fingerprint dict | False (known unreadable) | None (unknown or stale)."""
        import numpy as np

        blob = self._cache.get(path, size, mtime, VERSION)
        if blob is None:
            return None
        if not blob:
            return False                             # the failure sentinel
        tris, area, volume = struct.unpack_from(">idd", blob, 0)
        (longest,) = struct.unpack_from(">d", blob, 20)
        f64 = lambda b: np.frombuffer(b, dtype=np.float64)
        sections = []
        pos = _HEAD
        for _ in range(2):                           # shell, then grown
            (n,) = struct.unpack_from(">I", blob, pos)
            sections.append(blob[pos + 4:pos + 4 + n])
            pos += 4 + n
        return {"tris": tris, "area": area, "volume": volume, "longest": longest,
                "lo": f64(blob[28:52]), "hi": f64(blob[52:76]), "ext": f64(blob[76:100]),
                "hist": np.frombuffer(blob[100:_HEAD], dtype=np.float32),
                "shell": sections[0], "grown": sections[1]}

    def put_many(self, rows) -> None:
        """rows: (path, size, mtime, fingerprint dict or None)."""
        self._cache.put_many(
            (p, s, m, VERSION, b"" if fp is None else _pack(fp))
            for p, s, m, fp in rows
        )

    def close(self) -> None:
        self._cache.close()

    def prune(self, live: Iterable[str]) -> int:
        """Delete rows whose path is no longer in `live` (see cache.SqliteCache.prune)."""
        return self._cache.prune(live)


# --- comparing two fingerprints ----------------------------------------------

_PERMS = []
for _p in itertools.permutations(range(3)):
    _sign = 1
    for _i in range(3):
        for _j in range(_i + 1, 3):
            if _p[_i] > _p[_j]:
                _sign = -_sign
    _PERMS.append((_p, _sign))
_FLIPS = [((fx, fy, fz), fx * fy * fz) for fx in (1, -1) for fy in (1, -1) for fz in (1, -1)]


def _unpack(blob: bytes):
    import numpy as np

    bits = np.unpackbits(np.frombuffer(zlib.decompress(blob), dtype=np.uint8))
    return bits[:GRID ** 3].reshape(GRID, GRID, GRID).astype(bool)


def shape_scores(a: dict, b: dict, a_grids=None):
    """(straight, mirrored): how much of the shell agrees (0-1) in the best proper turn of
    b onto a, and in the best mirrored one. (0, 0) when the proportions rule b out."""
    import numpy as np

    sa, da = a_grids if a_grids is not None else (_unpack(a["shell"]), _unpack(a["grown"]))
    sb, db = _unpack(b["shell"]), _unpack(b["grown"])
    na, nb = np.count_nonzero(sa), np.count_nonzero(sb)
    if not na or not nb:
        return 0.0, 0.0
    best = [0.0, 0.0]            # proper, mirrored
    for perm, psign in _PERMS:
        if np.abs(a["ext"] - b["ext"][list(perm)]).max() > EXT_GATE:
            continue
        sbp, dbp = sb.transpose(perm), db.transpose(perm)
        for (fx, fy, fz), fsign in _FLIPS:
            sl = (slice(None, None, fx), slice(None, None, fy), slice(None, None, fz))
            s = 0.5 * (np.count_nonzero(sa & dbp[sl]) / na + np.count_nonzero(sbp[sl] & da) / nb)
            k = 0 if psign * fsign > 0 else 1
            if s > best[k]:
                best[k] = s
    return best[0], best[1]


def same_geometry(a: dict, b: dict) -> bool:
    """True when two models are triangle-for-triangle the same, in the same place (a re-save)."""
    scale = max(float((a["hi"] - a["lo"]).max()), 1e-12)
    return (a["tris"] == b["tris"]
            and abs(a["area"] / b["area"] - 1.0) < 1e-4
            and float(abs(a["lo"] - b["lo"]).max()) < 1e-4 * scale
            and float(abs(a["hi"] - b["hi"]).max()) < 1e-4 * scale)


# --- the search --------------------------------------------------------------

def find_model_matches(
    entries,
    cache_path: Optional[str] = None,
    workers: Optional[int] = None,
    progress_cb: Optional[Callable[[str, int, int], None]] = None,
    cancel_flag: Optional[threading.Event] = None,
) -> dict:
    """Fingerprint every STL and keep every pair that is at least FLOOR alike.

    Returns {"files": [...], "edges": [(i, j, straight, mirrored, size_ratio, same_geometry)]}
    where i, j index "files" (dicts with path, name, folder, size, mtime, tris, dims, volume).
    A cancelled run and fewer than two models both give the empty result
    {"files": [], "edges": []} - the same shape as a finished run with nothing
    to show, so callers never have to special-case None.

    Cost, so nobody is surprised: fingerprinting runs in a worker pool, but the
    comparison phase is the expensive one - every surviving candidate pair pays
    shape_scores, up to 48 turns (6 axis permutations x 8 flips) over two 96^3
    boolean grids, measured at ~25-50 ms per pair. The proportion and
    histogram gates below must do the cutting: they reduce that 96^3 work to a
    small fraction of all n^2/2 pairs, which is what keeps a big library sane.
    """
    import numpy as np

    def report(phase, done, total):
        if progress_cb is not None:
            progress_cb(phase, done, total)

    def cancelled():
        return cancel_flag is not None and cancel_flag.is_set()

    files = [e for e in entries if is_model_file(e.name)]
    if len(files) < 2:
        return {"files": [], "edges": []}
    workers = default_workers(cap=4) if workers is None else workers  # big meshes are memory hungry
    by_path = {e.path: e for e in files}
    prints: dict[str, object] = {}
    cache = ModelCache(cache_path) if cache_path else None
    try:
        todo = []
        for e in files:
            row = cache.get(e.path, e.size, e.mtime) if cache else None
            if row is None:
                todo.append(e)
            else:
                prints[e.path] = row
        if cache:
            cache.prune(e.path for e in files)     # rows of deleted files go; one table pass

        def store(results):
            if cache:
                cache.put_many(
                    (p, by_path[p].size, by_path[p].mtime, fp) for p, fp, _err in results
                )

        def accept(result):
            path, fp, _err = result
            prints[path] = fp if fp is not None else False

        if poolrun.run(
            [e.path for e in todo], compute_one, accept, store,
            workers=workers, chunksize=1, pool_min=4,
            batch_size=25, report_every=2,
            phase="Reading 3D models", report=report, cancel_flag=cancel_flag,
        ):
            return {"files": [], "edges": []}
    finally:
        if cache:
            cache.close()

    usable = [e for e in files if prints.get(e.path)]
    fps = [prints[e.path] for e in usable]
    n = len(usable)
    out_files = []
    for e, fp in zip(usable, fps):
        out_files.append({"path": e.path, "name": e.name, "folder": os.path.dirname(e.path),
                          "size": e.size, "mtime": e.mtime, "tris": fp["tris"],
                          "dims": tuple(float(v) for v in (fp["hi"] - fp["lo"])),
                          "volume": float(fp["volume"])})
    if n < 2:
        return {"files": out_files, "edges": []}
    ext = np.sort(np.array([fp["ext"] for fp in fps]), axis=1)[:, ::-1]      # proportions, longest first
    hist = np.array([fp["hist"] for fp in fps], dtype=np.float32)
    edges = []
    for i in range(n - 1):
        if cancelled():
            return {"files": [], "edges": []}
        ok = (np.abs(ext[i + 1:] - ext[i]).max(axis=1) <= EXT_GATE) & \
             (0.5 * np.abs(hist[i + 1:] - hist[i]).sum(axis=1) <= HIST_GATE)
        cand: set[int] = {int(j) for j in np.nonzero(ok)[0] + i + 1}
        # a re-save is always kept, even if the proportion gates would say no.
        # Set membership (not a list scan of `cand`) keeps this rescue loop at
        # O(n) per i; the triangle-count test skips same_geometry for the rest.
        for j in range(i + 1, n):
            if j not in cand and fps[j]["tris"] == fps[i]["tris"] and same_geometry(fps[i], fps[j]):
                cand.add(j)
        same: dict[int, bool] = {j: same_geometry(fps[i], fps[j]) for j in cand}
        if cand:
            grids = (_unpack(fps[i]["shell"]), _unpack(fps[i]["grown"]))
            for j in sorted(cand):
                sp, sm = shape_scores(fps[i], fps[j], grids)
                if same[j] or max(sp, sm) >= FLOOR:
                    ratio = fps[i]["longest"] / fps[j]["longest"] if fps[j]["longest"] else 1.0
                    edges.append((i, j, float(sp), float(sm), float(ratio), bool(same[j])))
        if i % 25 == 0 or i == n - 2:
            report("Comparing 3D models", i + 1, n - 1)
    return {"files": out_files, "edges": edges}


# --- grouping (instant; used live by the review window) -----------------------

def classify(edge, min_alike: float, size_tolerance: float):
    """(tier, alike) for one pair, or (None, 0) when it does not qualify at these settings."""
    _i, _j, straight, mirrored, ratio, same = edge
    if same:
        return "identical", 1.0
    if mirrored >= min_alike and mirrored > straight + MIRROR_MARGIN:
        return "mirror", mirrored
    if straight >= min_alike:
        if ratio <= 0 or abs(math.log(ratio)) <= size_tolerance:
            return "same", straight
        return "scaled", straight
    return None, 0.0


def build_groups(result: dict, min_alike: float = SENSITIVITY[DEFAULT_SENSITIVITY],
                 size_tolerance: float = SIZE_TOLERANCE, allow_scaled: bool = False) -> list[dict]:
    """Turn the kept pairs into groups: {"title", "tier", "files", "score"}.

    Copies (identical, same shape and size, and - if allowed - different size) are
    grouped together, every pair in a group being a match; the group's tier is the
    weakest relationship inside it. A file belongs to at most ONE such group, so a
    trash plan can never be confused by overlapping groups. Mirror pairs are grouped
    separately (a file may appear there as well) and marked "tier": "mirror"; the
    review window does not offer them for trashing because they are different parts.
    """
    files, edges = result["files"], result["edges"]
    copy_edges, mirror_edges = [], []
    pair_alike: dict[tuple, float] = {}
    pair_tier: dict[tuple, str] = {}
    for edge in edges:
        tier, alike = classify(edge, min_alike, size_tolerance)
        if tier is None or (tier == "scaled" and not allow_scaled):
            continue
        (mirror_edges if tier == "mirror" else copy_edges).append((edge[0], edge[1], alike))
        for key in ((edge[0], edge[1]), (edge[1], edge[0])):
            pair_alike[key] = alike
            pair_tier[key] = tier
    groups = []

    def make(members, tier):
        fdicts = []
        for m in sorted(members, key=lambda k: files[k]["path"]):
            f = dict(files[m])
            others = [pair_alike[(m, o)] for o in members if o != m and (m, o) in pair_alike]
            f["alike"] = sum(others) / len(others) if others else 1.0
            fdicts.append(f)
        return {"title": fdicts[0]["name"], "tier": tier, "files": fdicts,
                "score": min(f["alike"] for f in fdicts)}

    def singleton(m: int):
        """The file dict for a 1-file group, with its REAL relationships.

        grouping.cluster emits a 1-file group when a matched file cannot join
        any clique (it is linked to a group's centre but not to every member).
        Dropping it would hide a matched file from the review window; showing
        it as 100 % alike (the empty-group fallback) would lie, so the alike
        score and the tier come from the edges the file actually has.
        """
        pairs = [(pair_tier[(m, o)], pair_alike[(m, o)])
                 for o in range(len(files)) if (m, o) in pair_tier]
        f = dict(files[m])
        f["alike"] = sum(a for _t, a in pairs) / len(pairs) if pairs else 1.0
        return f, pairs

    for members in cluster(len(files), copy_edges):
        if len(members) == 1:
            f, pairs = singleton(members[0])
            tiers = {t for t, _a in pairs}
            tier = "scaled" if "scaled" in tiers else "same" if "same" in tiers else "identical"
            groups.append({"title": f["name"], "tier": tier, "files": [f], "score": f["alike"]})
            continue
        tiers = {pair_tier[(a, b)] for a in members for b in members if a != b and (a, b) in pair_tier}
        tier = "scaled" if "scaled" in tiers else "same" if "same" in tiers else "identical"
        groups.append(make(members, tier))
    for members in cluster(len(files), mirror_edges):
        if len(members) == 1:
            f, _pairs = singleton(members[0])
            groups.append({"title": f["name"], "tier": "mirror", "files": [f], "score": f["alike"]})
            continue
        groups.append(make(members, "mirror"))
    order = {t: k for k, t in enumerate(TIER_ORDER)}
    groups.sort(key=lambda g: (order[g["tier"]],
                               -(sum(f["size"] for f in g["files"]) - max(f["size"] for f in g["files"]))))
    return groups


if __name__ == "__main__":
    import shutil
    import struct
    import sys
    import tempfile

    import numpy as np

    import scanner

    def box(lo, hi):
        x0, y0, z0 = lo
        x1, y1, z1 = hi
        v = np.array([[x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0],
                      [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1]], dtype=np.float64)
        f = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
             (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
        return np.array([[v[a], v[b], v[c]] for a, b, c in f])

    def part(seed=1, extra=None):
        """An asymmetric part: a plate with a tower, a rib and a foot (different on every side)."""
        parts = [box((0, 0, 0), (60, 30, 6)), box((5, 4, 6), (17, 14, 40)),
                 box((30, 20, 6), (58, 28, 16)), box((40, 2, 6), (52, 8, 24))]
        if extra:
            parts.append(box(*extra))
        return np.concatenate(parts).astype(np.float32)

    def rot(tris, ax, ay, az):
        cx, sx, cy, sy, cz, sz = (math.cos(ax), math.sin(ax), math.cos(ay), math.sin(ay),
                                  math.cos(az), math.sin(az))
        R = (np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]]) @ np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]])
             @ np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]]))
        return (tris @ R.T).astype(np.float32)

    def mirror(tris):
        m = tris.copy()
        m[..., 0] = -m[..., 0]
        return m[:, ::-1].copy()                                 # keep the winding outward

    def write_binary(path, tris):
        with open(path, "wb") as fh:
            fh.write(b"x".ljust(80, b" "))
            fh.write(struct.pack("<I", len(tris)))
            for t in tris:
                fh.write(struct.pack("<3f", 0, 0, 0))
                fh.write(struct.pack("<9f", *np.asarray(t, dtype=np.float32).reshape(-1)))
                fh.write(b"\0\0")

    def write_ascii(path, tris):
        with open(path, "w") as fh:
            fh.write("solid s\n")
            for t in tris:
                fh.write("facet normal 0 0 0\nouter loop\n")
                for v in t:
                    fh.write(f"vertex {v[0]:.7g} {v[1]:.7g} {v[2]:.7g}\n")
                fh.write("endloop\nendfacet\n")
            fh.write("endsolid s\n")

    td = tempfile.mkdtemp()
    try:
        base = part()
        write_binary(os.path.join(td, "a.stl"), base)
        order = np.random.default_rng(3).permutation(len(base))
        write_ascii(os.path.join(td, "a_resaved.stl"), base[order])          # ASCII, shuffled triangles
        write_binary(os.path.join(td, "a_moved.stl"), rot(base, 0.7, -0.4, 1.9) + np.float32([300, -80, 12]))
        write_binary(os.path.join(td, "a_big.stl"), base * np.float32(1.5))
        write_binary(os.path.join(td, "a_mirror.stl"), mirror(base))
        write_binary(os.path.join(td, "a_edit.stl"), part(extra=((20, 6, 6), (28, 26, 30))))
        other = np.concatenate([box((0, 0, 0), (12, 90, 5)), box((0, 0, 5), (12, 8, 45)),
                                box((0, 60, 5), (12, 90, 30))]).astype(np.float32)
        write_binary(os.path.join(td, "z_other.stl"), other)
        open(os.path.join(td, "broken.stl"), "wb").write(b"not a model" * 20)

        entries, _ = scanner.scan([td], [])
        cache_file = os.path.join(td, "cache", "models.sqlite")
        for workers in (0, 2):
            result = find_model_matches(entries, cache_path=cache_file, workers=workers)
            names = [f["name"] for f in result["files"]]
            assert "broken.stl" not in names, "an unreadable file is left out"
            groups = build_groups(result)
            tiers = {g["tier"]: sorted(f["name"] for f in g["files"]) for g in groups}
            # the re-saved copy is triangle-for-triangle the same; the moved + rotated one is the
            # same shape and size, so all three form one "same shape and size" group
            assert tiers["same"] == ["a.stl", "a_moved.stl", "a_resaved.stl"], (workers, tiers)
        every = {f["name"] for g in groups if g["tier"] != "mirror" for f in g["files"]}
        assert {"a.stl", "a_resaved.stl", "a_moved.stl"} <= every, every
        pair_only = build_groups({"files": result["files"], "edges": [
            e for e in result["edges"] if e[5]]})
        assert [sorted(f["name"] for f in g["files"]) for g in pair_only] == [["a.stl", "a_resaved.stl"]]
        assert pair_only[0]["tier"] == "identical", "a pure re-save is 'identical geometry'"
        # A stranded file - matched, but no clique partner survives - shows up as
        # a 1-file group with its REAL edge score (grouping.cluster emits it so
        # the file is never hidden), not dropped and not faked as 100 % alike.
        stranded = {"files": [{"path": f"/s/{n}", "name": n, "folder": "/s", "size": 10,
                               "mtime": 0.0, "tris": 10, "dims": (1.0, 1.0, 1.0), "volume": 1.0}
                              for n in ("a.stl", "b.stl", "c.stl", "d.stl")],
                    "edges": [(0, 1, 0.99, 0.0, 1.0, False), (0, 2, 0.99, 0.0, 1.0, False),
                              (1, 2, 0.99, 0.0, 1.0, False), (2, 3, 0.75, 0.0, 1.0, False)]}
        built = build_groups(stranded, min_alike=0.70)
        by_size = {len(g["files"]): g for g in built if g["tier"] != "mirror"}
        assert set(by_size) == {3, 1}, [(len(g["files"]), g["tier"]) for g in built]
        solo = by_size[1]
        assert solo["files"][0]["name"] == "d.stl", solo
        assert abs(solo["files"][0]["alike"] - 0.75) < 1e-9, solo
        assert abs(solo["score"] - 0.75) < 1e-9, solo
        assert by_size[3]["tier"] == "same" and by_size[3]["score"] >= 0.99, by_size[3]
        assert "z_other.stl" not in every and "a_mirror.stl" not in every, every
        # scaled copy: only with "allow different sizes"
        assert "a_big.stl" not in every
        scaled = build_groups(result, allow_scaled=True)
        assert any(g["tier"] == "scaled" and "a_big.stl" in [f["name"] for f in g["files"]]
                   for g in scaled), [(g["tier"], [f["name"] for f in g["files"]]) for g in scaled]
        # mirror image: listed as a mirror pair, never mixed into the copies
        mirrors = [sorted(f["name"] for f in g["files"]) for g in groups if g["tier"] == "mirror"]
        assert any("a_mirror.stl" in m for m in mirrors), (mirrors, tiers)
        # a big edit is not "the same" at Strict
        strict = build_groups(result, min_alike=SENSITIVITY["Strict"])
        assert "a_edit.stl" not in {f["name"] for g in strict if g["tier"] != "mirror" for f in g["files"]}
        # every file is in at most one trashable group
        seen = [f["path"] for g in groups if g["tier"] != "mirror" for f in g["files"]]
        assert len(seen) == len(set(seen)), "files must not overlap between groups"
        # cache: a second run reads no models at all
        calls = []
        find_model_matches(entries, cache_path=cache_file, workers=0,
                           progress_cb=lambda ph, d, t: calls.append((ph, t)))
        assert ("Reading 3D models", 0) in calls, calls
        ev = threading.Event()
        ev.set()
        # cancelled runs give the empty result (the same shape as a finished run
        # with nothing to show), never None
        assert find_model_matches(entries, workers=0, cancel_flag=ev) == {"files": [], "edges": []}
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("models self-test OK")
