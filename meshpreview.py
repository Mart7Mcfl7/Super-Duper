"""Thumbnails of 3D-print models (STL), drawn by the app itself. Needs numpy; PySide6 draws.

Why our own renderer: it works anywhere the app runs, with only the pip packages
the app already uses. The system viewer F3D (BSD licence) is nicer and reads more
formats, but it is a separate install, so it is NOT required.

Adding another way to make previews later (F3D, VTK, ...) is one small function:

    def my_backend(path: str, size: int, budget: int):
        '''Return (QImage, info text) or None when this backend cannot do the file.'''
    register_backend(my_backend, first=True)   # first=True = try it before the built-in one

Backends are tried in order; the first that returns a picture wins, and the built-in
renderer is always the last resort. Adding a file format is one entry in LOADERS.

How the built-in renderer works: the triangles are read with numpy (binary or ASCII
STL), very large meshes are thinned by snapping vertices to a coarse grid (so a
1-million-triangle scan still draws in well under a second), then the triangles are
drawn far-to-near with flat shading from a fixed three-quarter view. The picture is
for recognising a model, not for measuring it.
"""

from __future__ import annotations

import os
import re
from typing import Callable, Optional

MAX_FILE_BYTES = 400 * 1024 * 1024
THUMB_BUDGET = 4_000        # triangles drawn for a small list thumbnail
PREVIEW_BUDGET = 30_000     # triangles drawn for the large preview
PREVIEW_PX = 480            # side of the large preview picture (the panel scales it to fit)
RENDER_VERSION = 2          # bump when the drawing changes, so cached pictures are redrawn
BACKGROUND = (52, 58, 68)
MODEL_COLOUR = (150, 190, 235)

_numpy_ok: Optional[bool] = None


def numpy_available() -> bool:
    global _numpy_ok
    if _numpy_ok is None:
        try:
            import numpy  # noqa: F401
            _numpy_ok = True
        except Exception:
            _numpy_ok = False
    return _numpy_ok


# --- loading -----------------------------------------------------------------

_VERTEX = re.compile(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", re.IGNORECASE)


def load_stl(path: str):
    """All triangles of an STL file as a float32 array of shape (n, 3, 3).

    Reads binary and ASCII STL. Raises ValueError for anything else.
    """
    import numpy as np

    size = os.path.getsize(path)
    if size > MAX_FILE_BYTES:
        raise ValueError("file too large to preview")
    with open(path, "rb") as fh:
        data = fh.read()
    if len(data) >= 84:
        count = int.from_bytes(data[80:84], "little")
        if 84 + 50 * count == len(data) and count > 0:           # the size matches: binary
            rec = np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")])
            return np.frombuffer(data, dtype=rec, count=count, offset=84)["v"].astype(np.float32)
    if data[:5].lower() == b"solid" or b"facet" in data[:2000].lower():
        verts = _VERTEX.findall(data)
        if verts and len(verts) % 3 == 0:
            return np.array(verts, dtype=np.float64).astype(np.float32).reshape(-1, 3, 3)
    raise ValueError("not an STL file")


LOADERS: dict[str, Callable] = {"stl": load_stl}


def is_model(path: str) -> bool:
    """True for a file type this module can draw (and numpy is installed)."""
    return os.path.splitext(path)[1][1:].lower() in LOADERS and numpy_available()


# --- geometry ----------------------------------------------------------------

def mesh_info(tris) -> dict:
    """{"triangles": n, "size": (dx, dy, dz)} - the bounding box in the model's own units."""
    import numpy as np

    flat = tris.reshape(-1, 3)
    lo, hi = flat.min(axis=0), flat.max(axis=0)
    return {"triangles": int(len(tris)), "size": tuple(float(v) for v in (hi - lo))}


def describe(info: dict) -> str:
    dx, dy, dz = info["size"]
    return f"{info['triangles']:,} triangles, {dx:.1f} x {dy:.1f} x {dz:.1f}"


def simplify(tris, budget: int):
    """Thin a big mesh to about `budget` triangles by snapping vertices to a grid.

    Vertices in the same grid cell merge (to their average), triangles that collapse
    are dropped and duplicates removed. The outline and surface stay recognisable,
    which is all a thumbnail needs. Meshes already within the budget are returned as is.

    Bound: the grid shrinks up to 8 times (x0.8, floor of 4 cells) until the result
    fits; a pathological mesh that STILL does not converge is stride-sampled down, so
    the result is always within `budget` triangles - callers may trust it.

    Corrupt corners: a damaged STL can carry NaN/inf vertices. Triangles with a bad
    corner are dropped first - they would otherwise poison the grid snap (a NaN cast
    to int64 is garbage) and the bounding box (np.ptp of NaN is NaN).
    """
    import numpy as np

    arr = np.asarray(tris)
    finite = np.isfinite(arr.reshape(-1, 3)).all(axis=1).reshape(len(arr), 3)  # per corner
    if not finite.all():
        arr = arr[finite.all(axis=1)]   # drop triangles with a NaN/inf corner
        if not len(arr):
            return arr                  # every triangle was corrupt: nothing to draw
    n = len(arr)
    if n <= budget:
        return arr
    flat = arr.reshape(-1, 3).astype(np.float64)
    lo = flat.min(axis=0)
    extent = max(float((flat.max(axis=0) - lo).max()), 1e-9)
    grid = max(8, int((budget / 6.0) ** 0.5))
    best = arr
    for _ in range(8):
        cell = np.minimum(((flat - lo) / extent * grid).astype(np.int64), grid - 1)
        key = (cell[:, 0] * grid + cell[:, 1]) * grid + cell[:, 2]
        uniq, inv = np.unique(key, return_inverse=True)
        counts = np.bincount(inv).astype(np.float64)
        centre = np.stack([np.bincount(inv, weights=flat[:, k]) / counts for k in range(3)], axis=1)
        idx = inv.reshape(-1, 3)
        keep = (idx[:, 0] != idx[:, 1]) & (idx[:, 1] != idx[:, 2]) & (idx[:, 0] != idx[:, 2])
        idx = np.unique(np.sort(idx[keep], axis=1), axis=0) if keep.any() else idx[:0]
        best = centre[idx].astype(np.float32) if len(idx) else best
        if 0 < len(idx) <= budget:
            return best
        grid = max(4, int(grid * 0.8))
    if len(best) > budget:  # did not converge: keep every nth triangle so the bound holds
        best = best[:: -(-len(best) // budget)]
    return best


def _camera():
    """Right, up and forward vectors for the fixed view (from the front-right, above; z is up)."""
    import numpy as np

    d = np.array([1.0, -1.3, 0.9])
    forward = -d / np.linalg.norm(d)
    right = np.cross(forward, [0.0, 0.0, 1.0])
    right /= np.linalg.norm(right)
    up = np.cross(right, forward)
    return right, up, forward


SUPERSAMPLE = 2   # drawn at twice the size and scaled down, for smooth edges
_CLASSES = (4, 8, 16, 32, 64, 128)   # triangle bounding-box sizes handled in vectorised batches
_BATCH = 1_500_000                   # pixels examined per batch (bounds the memory used)


def _rasterize(px, py, z, side: int):
    """Nearest triangle for every pixel of a side x side picture (a z-buffer).

    Returns an int32 array of triangle numbers, -1 where nothing is drawn. Because the
    nearest surface is decided per PIXEL, a long thin triangle on a far wall can never
    paint over a nearer one (which sorting whole triangles far-to-near gets wrong).
    px, py are screen coordinates (n, 3), z the depth of each corner (n, 3), smaller = nearer.
    """
    import numpy as np

    n = len(px)
    zbuf = np.full(side * side, np.inf, dtype=np.float64)
    owner = np.full(side * side, -1, dtype=np.int32)
    x0 = np.maximum(np.ceil(px.min(axis=1) - 0.5), 0).astype(np.int64)
    x1 = np.minimum(np.floor(px.max(axis=1) - 0.5), side - 1).astype(np.int64)
    y0 = np.maximum(np.ceil(py.min(axis=1) - 0.5), 0).astype(np.int64)
    y1 = np.minimum(np.floor(py.max(axis=1) - 0.5), side - 1).astype(np.int64)
    w, h = x1 - x0 + 1, y1 - y0 + 1
    span = np.maximum(w, h)
    d = ((py[:, 1] - py[:, 2]) * (px[:, 0] - px[:, 2]) + (px[:, 2] - px[:, 1]) * (py[:, 0] - py[:, 2]))
    usable = (w > 0) & (h > 0) & (np.abs(d) > 1e-12)
    low = 0
    for k, limit in enumerate(_CLASSES + (1 << 30,)):
        tri = np.nonzero(usable & (span > low) & (span <= limit))[0]
        low = limit
        if not len(tri):
            continue
        cell = min(limit, int(span[tri].max()))        # the batch grid for this size class
        per = max(1, _BATCH // (cell * cell))
        for lo in range(0, len(tri), per):
            t = tri[lo:lo + per]
            m = len(t)
            gx = x0[t][:, None, None] + np.arange(cell)[None, None, :]
            gy = y0[t][:, None, None] + np.arange(cell)[None, :, None]
            cx, cy = gx + 0.5, gy + 0.5
            ax, ay = px[t, 0][:, None, None], py[t, 0][:, None, None]
            bx, by = px[t, 1][:, None, None], py[t, 1][:, None, None]
            qx, qy = px[t, 2][:, None, None], py[t, 2][:, None, None]
            dd = d[t][:, None, None]
            l0 = ((by - qy) * (cx - qx) + (qx - bx) * (cy - qy)) / dd
            l1 = ((qy - ay) * (cx - qx) + (ax - qx) * (cy - qy)) / dd
            l2 = 1.0 - l0 - l1
            eps = -1e-9
            inside = ((l0 >= eps) & (l1 >= eps) & (l2 >= eps)
                      & (gx <= x1[t][:, None, None]) & (gy <= y1[t][:, None, None]))
            if not inside.any():
                continue
            depth = (l0 * z[t, 0][:, None, None] + l1 * z[t, 1][:, None, None]
                     + l2 * z[t, 2][:, None, None])
            tid = np.broadcast_to(t[:, None, None], (m, cell, cell))
            pix = (gy * side + gx)[inside]
            dep, who = depth[inside], tid[inside]
            order = np.lexsort((dep, pix))                  # nearest first within each pixel
            pix, dep, who = pix[order], dep[order], who[order]
            first = np.ones(len(pix), dtype=bool)
            first[1:] = pix[1:] != pix[:-1]
            pix, dep, who = pix[first], dep[first], who[first]
            better = dep < zbuf[pix]
            zbuf[pix[better]] = dep[better]
            owner[pix[better]] = who[better]
    return owner.reshape(side, side)


def render(tris, size: int, budget: int, timings: Optional[dict] = None):
    """Draw the triangles into a square QImage of `size` pixels. `timings`, if given, is
    filled with the milliseconds spent thinning ("simplify_ms") and drawing ("draw_ms")."""
    import time

    import numpy as np
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage

    t0 = time.perf_counter()
    side = size * SUPERSAMPLE
    tris = simplify(tris, budget).astype(np.float64)
    t1 = time.perf_counter()
    background = np.array(BACKGROUND, dtype=np.uint8)
    canvas = np.empty((side, side, 3), dtype=np.uint8)
    canvas[:] = background
    if len(tris):
        right, up, forward = _camera()
        flat = tris.reshape(-1, 3)
        p = tris - (flat.min(axis=0) + flat.max(axis=0)) / 2.0
        sx, sy, depth = p @ right, p @ up, p @ forward
        scale = side * 0.86 / max(float(np.ptp(sx)), float(np.ptp(sy)), 1e-9)
        px = side / 2.0 + sx * scale
        py = side / 2.0 - sy * scale
        # Flat shading: two-sided, so a mesh with flipped triangles is not drawn black.
        normal = np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0])
        length = np.linalg.norm(normal, axis=1)
        normal /= np.maximum(length, 1e-12)[:, None]
        light = -forward * 0.7 + up * 0.5 - right * 0.35
        light /= np.linalg.norm(light)
        shade = 0.30 + 0.70 * np.abs(normal @ light)
        colours = np.clip(np.array(MODEL_COLOUR, dtype=np.float64)[None, :] * shade[:, None],
                          0, 255).astype(np.uint8)
        owner = _rasterize(px, py, depth, side)
        hit = owner >= 0
        canvas[hit] = colours[owner[hit]]
    big = QImage(canvas.data, side, side, 3 * side, QImage.Format_RGB888).copy()
    out = big.scaled(size, size, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    if timings is not None:
        timings["simplify_ms"] = (t1 - t0) * 1000.0
        timings["draw_ms"] = (time.perf_counter() - t1) * 1000.0
    return out


# --- backends ----------------------------------------------------------------

Backend = Callable[[str, int, int], Optional[tuple]]


def _builtin_backend(path: str, size: int, budget: int, timings: Optional[dict] = None):
    import time

    ext = os.path.splitext(path)[1][1:].lower()
    loader = LOADERS.get(ext)
    if loader is None or not numpy_available():
        return None
    t0 = time.perf_counter()
    tris = loader(path)
    if timings is not None:
        timings["load_ms"] = (time.perf_counter() - t0) * 1000.0
    return render(tris, size, budget, timings), describe(mesh_info(tris))


_extra_backends: list[Backend] = []


def register_backend(fn: Backend, first: bool = False) -> None:
    """Add a preview backend (see the module docstring). Tried before the built-in one."""
    if first:
        _extra_backends.insert(0, fn)
    else:
        _extra_backends.append(fn)


def render_file_multi(path: str, specs, timings: Optional[dict] = None):
    """Draw one model at several sizes while reading the file only ONCE.

    specs is a list of (size, budget); returns a list of (QImage, info text), one per spec,
    or None when the model cannot be drawn. Another registered backend gets one call per spec.
    """
    import time

    if not _extra_backends and numpy_available():
        loader = LOADERS.get(os.path.splitext(path)[1][1:].lower())
        if loader is not None:
            try:
                t0 = time.perf_counter()
                tris = loader(path)
                if timings is not None:
                    timings["load_ms"] = (time.perf_counter() - t0) * 1000.0
                info = describe(mesh_info(tris))
                return [(render(tris, size, budget, timings if k == 0 else None), info)
                        for k, (size, budget) in enumerate(specs)]
            except Exception:
                return None
    out = [render_file(path, size, budget, timings if k == 0 else None) for k, (size, budget) in enumerate(specs)]
    return None if any(o is None for o in out) else out


def render_file(path: str, size: int, budget: int = THUMB_BUDGET, timings: Optional[dict] = None):
    """(QImage, info text) for a model file, or None when it cannot be drawn.
    `timings`, if given, is filled with load/simplify/draw milliseconds by the built-in renderer."""
    for backend in _extra_backends + [_builtin_backend]:
        try:
            if backend is _builtin_backend:
                result = backend(path, size, budget, timings)
            else:
                result = backend(path, size, budget)
        except Exception:
            result = None  # a broken file or backend must never break the window
        if result is not None:
            return result
    return None


if __name__ == "__main__":
    import shutil
    import struct
    import sys
    import tempfile
    import time

    import numpy as np
    from PySide6.QtGui import QGuiApplication

    app = QGuiApplication.instance() or QGuiApplication(sys.argv)

    def sphere(n_lat: int, n_lon: int, radius=10.0, centre=(0.0, 0.0, 0.0)):
        """Triangles of a UV sphere."""
        lat = np.linspace(0, np.pi, n_lat + 1)
        lon = np.linspace(0, 2 * np.pi, n_lon + 1)
        pts = np.array([[radius * np.sin(a) * np.cos(b), radius * np.sin(a) * np.sin(b), radius * np.cos(a)]
                        for a in lat for b in lon]) + np.array(centre)
        grid = pts.reshape(n_lat + 1, n_lon + 1, 3)
        tris = []
        for i in range(n_lat):
            for j in range(n_lon):
                a, b, c, d = grid[i, j], grid[i, j + 1], grid[i + 1, j + 1], grid[i + 1, j]
                tris.append([a, b, c])
                tris.append([a, c, d])
        return np.array(tris, dtype=np.float32)

    def write_binary(path, tris):
        with open(path, "wb") as fh:
            fh.write(b"binary stl".ljust(80, b" "))
            fh.write(struct.pack("<I", len(tris)))
            for t in tris:
                fh.write(struct.pack("<3f", 0, 0, 0))
                fh.write(struct.pack("<9f", *t.reshape(-1)))
                fh.write(b"\0\0")

    def write_ascii(path, tris):
        with open(path, "w") as fh:
            fh.write("solid test\n")
            for t in tris:
                fh.write("facet normal 0 0 0\nouter loop\n")
                for v in t:
                    fh.write(f"vertex {v[0]:.6f} {v[1]:.6f} {v[2]:.6f}\n")
                fh.write("endloop\nendfacet\n")
            fh.write("endsolid test\n")

    td = tempfile.mkdtemp()
    try:
        small = sphere(12, 16, radius=10.0, centre=(100.0, -50.0, 5.0))
        write_binary(os.path.join(td, "bin.stl"), small)
        write_ascii(os.path.join(td, "asc.stl"), small)
        b, a = load_stl(os.path.join(td, "bin.stl")), load_stl(os.path.join(td, "asc.stl"))
        assert b.shape == a.shape == small.shape, (b.shape, a.shape, small.shape)
        assert np.allclose(b, small, atol=1e-3) and np.allclose(a, small, atol=1e-3), "binary/ascii parse"
        info = mesh_info(b)
        assert info["triangles"] == len(small) and all(abs(v - 20.0) < 0.5 for v in info["size"]), info
        assert "triangles" in describe(info)
        # not an STL
        open(os.path.join(td, "bad.stl"), "wb").write(b"definitely not a mesh" * 10)
        try:
            load_stl(os.path.join(td, "bad.stl"))
            raise AssertionError("bad file must raise")
        except ValueError:
            pass
        assert render_file(os.path.join(td, "bad.stl"), 96) is None, "bad file -> no preview"
        assert not is_model(os.path.join(td, "x.png")) and is_model(os.path.join(td, "x.STL"))
        # render: not blank, and the model is not drawn off-picture
        img, text = render_file(os.path.join(td, "bin.stl"), 128, THUMB_BUDGET)
        assert img.width() == 128 and img.height() == 128
        bg = img.pixelColor(2, 2)
        coloured = sum(1 for x in range(0, 128, 4) for y in range(0, 128, 4)
                       if img.pixelColor(x, y) != bg)
        assert coloured > 100, f"model not drawn ({coloured} sampled pixels)"
        assert img.pixelColor(2, 2) == img.pixelColor(125, 125), "corners are background"
        # a big mesh is thinned to about the budget and still draws
        big = sphere(300, 400)                                   # 240,000 triangles
        thin = simplify(big, PREVIEW_BUDGET)
        assert 0 < len(thin) <= PREVIEW_BUDGET, len(thin)        # the bound is now guaranteed
        assert np.allclose(np.ptp(thin.reshape(-1, 3), axis=0), 20.0, atol=1.0), "outline kept"
        # the bound holds even when the grid shrinking does not converge: the leftover
        # is stride-sampled, so simplify NEVER returns more than the budget
        tight = simplify(sphere(120, 160), 500)                  # 38,400 triangles -> 500
        assert 0 < len(tight) <= 500, len(tight)
        # a corrupt STL with a NaN corner: the triangle is dropped, not propagated
        nan_tris = sphere(4, 6, radius=5.0).copy()               # 48 triangles
        nan_tris[0, 1, 0] = np.nan
        thin_nan = simplify(nan_tris, 50)                        # budget ABOVE the count:
        assert len(thin_nan) == 47 and np.isfinite(thin_nan).all(), "the NaN triangle is dropped"
        img_nan = render(nan_tris, 96, 50)
        assert img_nan.width() == 96
        write_binary(os.path.join(td, "nan.stl"), nan_tris)
        img_file, _text = render_file(os.path.join(td, "nan.stl"), 96, 50)
        assert img_file is not None and img_file.width() == 96, "a NaN triangle still draws"
        write_binary(os.path.join(td, "big.stl"), big)
        t0 = time.perf_counter()
        img2, text2 = render_file(os.path.join(td, "big.stl"), 640, PREVIEW_BUDGET)
        dt = time.perf_counter() - t0
        assert img2 is not None and "240,000" in text2, text2
        print(f"  240k-triangle model -> 640px preview in {dt:.2f} s")
        # a backend can be added and goes first; one that fails or declines falls through
        register_backend(lambda p, s, b: (_ for _ in ()).throw(RuntimeError("boom")), first=True)
        assert render_file(os.path.join(td, "bin.stl"), 64) is not None, "failing backend falls through"
        register_backend(lambda p, s, b: (img, "custom"), first=True)
        assert render_file(os.path.join(td, "bin.stl"), 64)[1] == "custom"
        _extra_backends.clear()
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("meshpreview self-test OK")
