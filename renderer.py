"""Draws 3D-model thumbnails and previews without freezing the window. PySide6 only.

Three things make a click on a big model feel fast:
  * a DISK CACHE: a picture already drawn (this run or an earlier one) comes back at once;
  * a SEPARATE PROCESS does the drawing, so its Python loops can never hold up the window
    (threads in one process share one interpreter lock, which is what made clicks sticky);
  * network files are treated gently: a very large model on a network share gets no list
    thumbnail unless it is already cached (selecting it still draws the preview).

Until the drawing process has started (about a second) pictures are drawn in the calling
thread, exactly as before, and if the process ever dies the service falls back to that
too. Everything is optional: with no cache path and no processes it is the old behaviour.
"""

from __future__ import annotations

import multiprocessing
import os
import threading
import time
from concurrent.futures import ProcessPoolExecutor

import meshpreview
import netfolders
import previewcache
import timing

# A model bigger than this on a network share is not read just to draw a 72 px list thumbnail.
NETWORK_THUMB_MAX_BYTES = 25 * 1024 * 1024


def _png(image) -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice

    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    image.save(buf, "PNG")
    return bytes(buf.data())


def render_job(path: str, size: int, budget: int, also=()):
    """(PNG bytes, info text, timings, [PNG bytes of each `also` size]) or None.

    `also` is a list of extra (size, budget) pictures made from the SAME read of the file
    (a preview also yields the list thumbnail for nothing). Runs in the drawing process (or a thread).
    """
    timings: dict = {}
    t0 = time.perf_counter()
    drawn = meshpreview.render_file_multi(path, [(size, budget)] + list(also), timings)
    if drawn is None:
        return None
    t1 = time.perf_counter()
    pngs = [_png(image) for image, _info in drawn]
    timings["encode_ms"] = (time.perf_counter() - t1) * 1000.0
    timings["job_ms"] = (time.perf_counter() - t0) * 1000.0
    return pngs[0], drawn[0][1], timings, pngs[1:]


def _ping() -> bool:
    import meshpreview as _m  # noqa: F401  (importing it is what warms the process up)
    return True


class RenderService:
    """One drawing process plus the disk cache. render() is safe to call from many threads."""

    def __init__(self, name: str, cache_path: str | None = None, use_process: bool = True) -> None:
        self.name = name
        self._cache_path = cache_path
        self._cache: previewcache.PreviewCache | None = None
        self._use_process = use_process
        self._pool: ProcessPoolExecutor | None = None
        self._ready = threading.Event()
        self._broken = False
        self._lock = threading.Lock()

    # --- plumbing ---

    def _cache_obj(self):
        if self._cache is None and self._cache_path:
            with self._lock:
                if self._cache is None:
                    try:
                        self._cache = previewcache.PreviewCache(self._cache_path)
                    except Exception:
                        self._cache_path = None   # an unusable cache just means no cache
        return self._cache

    def _warm_up(self) -> None:
        try:
            ctx = multiprocessing.get_context("spawn")
            pool = ProcessPoolExecutor(1, mp_context=ctx)
            pool.submit(_ping).result(timeout=60)
            self._pool = pool
            self._ready.set()
            timing.log("render_process_ready", service=self.name)
        except Exception:
            self._broken = True

    def _ensure_started(self) -> None:
        if self._use_process and not self._broken and self._pool is None and not self._ready.is_set():
            with self._lock:
                if getattr(self, "_starting", False):
                    return
                self._starting = True
            threading.Thread(target=self._warm_up, name=f"render-start-{self.name}", daemon=True).start()

    def shutdown(self) -> None:
        pool, self._pool = self._pool, None
        self._ready.clear()
        self._broken = True
        if pool is not None:
            # wait=False on purpose: a render mid-job on a big mesh can hold the worker
            # for up to about a second (measured: a 240k-triangle model draws a 640 px
            # preview in ~0.5 s), and the window closing should not wait for that.
            # cancel_futures drops everything still queued; the worker finishes its
            # current job and exits on its own, so the exit delay is bounded by one
            # job - acceptable.
            pool.shutdown(wait=False, cancel_futures=True)
        if self._cache is not None:
            try:
                self._cache.close()
            except Exception:
                pass
            self._cache = None

    # --- the call ---

    def render(self, path: str, px: int, budget: int, cache_only: bool = False, also=()):
        """(PNG bytes, info text, source) for the model at `path`, or None.

        source is "cache", "process" or "thread". With cache_only a miss returns None
        without reading the file at all. `also` = extra (size, budget) pictures to make
        and cache from the same read (so the list thumbnail appears once you have previewed it)."""
        watch = timing.Stopwatch()
        try:
            st = os.stat(path)
        except OSError:
            return None
        cache = self._cache_obj()
        if cache is not None:
            hit = cache.get(path, st.st_size, st.st_mtime, px, budget, meshpreview.RENDER_VERSION)
            if hit is not None:
                timing.log("model_render", service=self.name, file=os.path.basename(path), source="cache",
                           total_ms=watch.ms())
                return hit[0], hit[1], "cache"
        if cache_only:
            return None
        self._ensure_started()
        source = "thread"
        result = None
        pool = self._pool if self._ready.is_set() and not self._broken else None
        if pool is not None:
            try:
                result = pool.submit(render_job, path, px, budget, tuple(also)).result()
                source = "process"
            except Exception:
                self._broken = True      # the process died: draw in this thread from now on
                result = None
        if result is None:
            result = render_job(path, px, budget, tuple(also))
        if result is None:
            return None
        png, info, timings, extra_pngs = result
        if cache is not None:
            try:
                cache.put(path, st.st_size, st.st_mtime, px, budget, meshpreview.RENDER_VERSION, png, info)
                for (epx, ebudget), epng in zip(also, extra_pngs):
                    cache.put(path, st.st_size, st.st_mtime, epx, ebudget, meshpreview.RENDER_VERSION, epng, info)
            except Exception:
                pass
        timing.log("model_render", service=self.name, file=os.path.basename(path), mb=st.st_size / 1e6,
                   source=source, total_ms=watch.ms(), network=netfolders.is_network_path(path),
                   **{k: round(v, 1) for k, v in timings.items()})
        return png, info, source


_services: dict[str, RenderService] = {}
_cache_path: str | None = None
_processes = True
# service() is FIRST called from pool threads (thumbs.py, preview_panel.py), so the dict
# needs a lock: without it two threads could each create a service and orphan one of the
# two drawing processes. configure()/shutdown() are guarded by the same lock.
_services_lock = threading.Lock()
# shutdown() is TERMINAL and idempotent: a draw that is still running when the window
# closes must not respawn a service (and its process) mid-exit. configure() re-opens the
# factory (a second window starts a fresh app life). Late callers get one process-less,
# cache-less service so their in-flight render can still finish in-thread.
_shut_down = False
_retired: RenderService | None = None


def configure(cache_path: str | None, use_processes: bool = True) -> None:
    """Called once by the app: where the disk cache lives, and whether to draw in a separate process.

    Re-opens the service factory after a shutdown()."""
    global _cache_path, _processes, _shut_down, _retired
    _cache_path, _processes = cache_path, use_processes
    with _services_lock:
        _shut_down, _retired = False, None


def service(kind: str) -> RenderService:
    """The service for "thumb" (list thumbnails) or "preview" (the large picture); one process each,
    so a big preview is never queued behind a row of thumbnails.

    Safe to call from any thread. After shutdown() it hands out one retired service
    (no process, no cache) instead of respawning: a late render still works, in-thread.
    """
    global _retired
    with _services_lock:
        if _shut_down:
            if _retired is None:
                _retired = RenderService(kind, None, use_process=False)
            return _retired
        if kind not in _services:
            _services[kind] = RenderService(kind, _cache_path, _processes)
        return _services[kind]


def shutdown() -> None:
    """Stop every service. Terminal and idempotent: calling it again - or letting a task
    that is still finishing call service() - starts nothing new until configure() runs."""
    global _shut_down, _retired
    with _services_lock:
        _shut_down, _retired = True, None
        services = list(_services.values())
        _services.clear()
    for svc in services:
        svc.shutdown()


def is_big_network_model(path: str) -> bool:
    try:
        return (os.path.getsize(path) > NETWORK_THUMB_MAX_BYTES) and netfolders.is_network_path(path)
    except OSError:
        return False


if __name__ == "__main__":
    import shutil
    import struct
    import sys
    import tempfile

    import numpy as np
    from PySide6.QtGui import QGuiApplication, QImage

    app = QGuiApplication.instance() or QGuiApplication(sys.argv)

    def write_cube(path):
        lo, hi = (0, 0, 0), (10, 20, 30)
        v = np.array([[x, y, z] for z in (lo[2], hi[2]) for y in (lo[1], hi[1]) for x in (lo[0], hi[0])], dtype=np.float32)
        f = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1), (1, 5, 7), (1, 7, 3), (3, 7, 6), (3, 6, 2), (2, 6, 4), (2, 4, 0)]
        with open(path, "wb") as fh:
            fh.write(b"x".ljust(80, b" "))
            fh.write(struct.pack("<I", len(f)))
            for a, b, c in f:
                fh.write(struct.pack("<3f", 0, 0, 0))
                fh.write(struct.pack("<9f", *v[a], *v[b], *v[c]))
                fh.write(b"\0\0")

    td = tempfile.mkdtemp()
    try:
        model = os.path.join(td, "cube.stl")
        write_cube(model)
        # 1) in-thread, with a disk cache: the first call draws, the second is answered by the cache
        configure(os.path.join(td, "c", "previews.sqlite"), use_processes=False)
        # service() is first called from pool threads: 8 threads racing to CREATE the
        # service must all get the SAME one (one would orphan its drawing process).
        seen: list = []

        def _grab() -> None:
            seen.append(service("thumb"))

        racers = [threading.Thread(target=_grab) for _ in range(8)]
        for racer in racers:
            racer.start()
        for racer in racers:
            racer.join()
        assert len(seen) == 8 and all(s is seen[0] for s in seen), "service() raced: two services"
        svc = seen[0]
        first = svc.render(model, 96, meshpreview.THUMB_BUDGET)
        assert first and first[2] == "thread" and "12 triangles" in first[1], first
        assert QImage.fromData(first[0], "PNG").width() == 96, "a real 96 px picture"
        second = svc.render(model, 96, meshpreview.THUMB_BUDGET)
        assert second and second[2] == "cache" and second[0] == first[0], second
        assert svc.render(model, 96, meshpreview.THUMB_BUDGET + 1, cache_only=True) is None, "cache_only never draws"
        assert svc.render(os.path.join(td, "missing.stl"), 96, 100) is None
        open(os.path.join(td, "bad.stl"), "wb").write(b"nope" * 50)
        assert svc.render(os.path.join(td, "bad.stl"), 96, 100) is None, "an unreadable model gives None"
        # a preview made with also=... caches the thumbnail from the same read
        both = svc.render(model, 200, 100, also=[(48, 50)])
        assert both and both[2] == "thread"
        thumb = svc.render(model, 48, 50, cache_only=True)
        assert thumb and thumb[2] == "cache" and QImage.fromData(thumb[0], "PNG").width() == 48, thumb
        os.utime(model, (1, 1))                                    # the file "changed": drawn again
        assert svc.render(model, 96, meshpreview.THUMB_BUDGET)[2] == "thread"
        shutdown()
        # 2) a separate process does the drawing once it is up
        configure(os.path.join(td, "c2", "previews.sqlite"), use_processes=True)
        svc = service("preview")
        svc.render(model, 64, 100)                                 # starts the process; this one is in-thread
        deadline = time.time() + 60
        while not svc._ready.is_set() and time.time() < deadline:
            time.sleep(0.1)
        assert svc._ready.is_set(), "the drawing process did not start"
        out = svc.render(model, 128, 100)
        assert out and out[2] == "process" and QImage.fromData(out[0], "PNG").width() == 128, out
        assert svc.render(model, 128, 100)[2] == "cache"
        # 3) a dead process: fall back to drawing in the thread, no error
        for p in list(svc._pool._processes.values()):
            p.kill()
        time.sleep(0.5)
        back = svc.render(model, 160, 100)
        assert back and back[2] == "thread", back
        shutdown()
        # 4) shutdown is terminal and idempotent: a second call does nothing, and a
        #    service() call from a task still finishing gets the retired service (it
        #    draws in-thread) instead of respawning a process mid-exit.
        shutdown()
        late = service("thumb")
        assert late is service("preview"), "one retired service for late callers"
        out = late.render(model, 96, meshpreview.THUMB_BUDGET)
        assert out and out[2] == "thread", out
    finally:
        shutdown()
        shutil.rmtree(td, ignore_errors=True)
    print("renderer self-test OK")
