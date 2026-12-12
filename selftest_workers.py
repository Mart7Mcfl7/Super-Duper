"""Check that every background-worker job runs in a real worker process.

    python gui.py --selftest-workers          (or: Super_Duper.AppImage --selftest-workers)

Music, pictures, videos and 3D models are matched in separate "spawn" processes. In the
portable (bundled) app those processes start the app executable again, which only works
when everything they need was bundled and multiprocessing.freeze_support() runs first.
This makes a small picture, song, video and STL in a temp folder, runs each worker job
on it through a spawn process pool, checks the results, and removes the temp folder.
Needs the optional extras (numpy, av, mutagen).
"""

from __future__ import annotations

import multiprocessing
import os
import shutil
import struct
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool


def _crash_worker(_arg) -> None:
    """Dies mid-task on purpose: the pool must surface BrokenProcessPool, not hang."""
    os._exit(1)


def _make_files(folder: str) -> dict:
    import av
    import numpy as np
    from PySide6.QtGui import QColor, QImage

    files = {}

    img = QImage(320, 240, QImage.Format_RGB32)
    for y in range(240):
        for x in range(320):
            img.setPixelColor(x, y, QColor((x * 3) % 256, (y * 5) % 256, (x + y) % 256))
    files["picture"] = os.path.join(folder, "picture.jpg")
    if not img.save(files["picture"], "JPEG"):
        raise RuntimeError("could not write the test JPEG")

    files["song"] = os.path.join(folder, "song.mp3")  # 8 s, two tones, one of them sliding
    with av.open(files["song"], "w") as out:
        stream = out.add_stream("libmp3lame" if "libmp3lame" in av.codecs_available else "mp3",
                                rate=44100, layout="mono")
        t = np.arange(44100 * 8) / 44100
        pcm = (0.3 * np.sin(2 * np.pi * 440 * t)
               + 0.2 * np.sin(2 * np.pi * 660 * t * (1 + t / 8))).astype(np.float32)
        for i in range(0, len(pcm), 1152):
            frame = av.AudioFrame.from_ndarray(pcm[None, i:i + 1152], format="flt", layout="mono")
            frame.sample_rate = 44100
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)

    files["video"] = os.path.join(folder, "clip.mp4")  # 3 s, moving colour bands
    with av.open(files["video"], "w") as out:
        stream = out.add_stream("mpeg4", rate=10)
        stream.width, stream.height, stream.pix_fmt = 160, 120, "yuv420p"
        for i in range(30):
            rgb = np.zeros((120, 160, 3), np.uint8)
            rgb[:, :, 0] = (np.arange(160) * 2 + i * 8) % 256
            rgb[:, :, 1] = i * 8
            for packet in stream.encode(av.VideoFrame.from_ndarray(rgb, format="rgb24")):
                out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)

    files["model"] = os.path.join(folder, "box.stl")  # binary STL, a 10 x 20 x 30 box
    v = [(0, 0, 0), (10, 0, 0), (10, 20, 0), (0, 20, 0),
         (0, 0, 30), (10, 0, 30), (10, 20, 30), (0, 20, 30)]
    faces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
             (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    with open(files["model"], "wb") as fh:
        fh.write(b"\0" * 80 + struct.pack("<I", len(faces)))
        for tri in faces:
            fh.write(struct.pack("<3f", 0, 0, 0))
            for k in tri:
                fh.write(struct.pack("<3f", *v[k]))
            fh.write(b"\0\0")
    return files


def run() -> int:
    """Run the check; prints one line per job. 0 = all good (or skipped)."""
    try:
        import av  # noqa: F401
        import mutagen  # noqa: F401
        import numpy  # noqa: F401
    except ImportError as exc:
        # A machine without the optional extras is a legitimate skip, not a
        # failure: the app itself runs without them (the workers just skip).
        print(f"WORKER SELFTEST SKIPPED: optional extras not installed ({exc})")
        return 0

    import images
    import models
    import music
    import renderer
    import videos

    folder = tempfile.mkdtemp(prefix="superduper-workers-")
    try:
        f = _make_files(folder)
        checks = {  # job name -> (function, args, "is the result good?")
            "pictures (images.compute_one)": (images.compute_one, (f["picture"],),
                                              lambda r: bool(r[1]) and not r[-1]),
            "music (music.compute_one)": (music.compute_one, (f["song"],),
                                          lambda r: bool(r[2]) and not r[3]),
            "videos (videos.compute_one)": (videos.compute_one, (f["video"],),
                                            lambda r: r[1] is not None and not r[-1]),
            "3D models (models.compute_one)": (models.compute_one, (f["model"],),
                                               lambda r: r[1] is not None and not r[2]),
            "3D preview (renderer.render_job)": (renderer.render_job, (f["model"], 128, 50000),
                                                 lambda r: r is not None and r[0][:4] == b"\x89PNG"),
        }
        ok = True
        ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(2, mp_context=ctx) as pool:
            futures = {name: pool.submit(fn, *args) for name, (fn, args, _) in checks.items()}
            for name, future in futures.items():
                try:
                    result = future.result(timeout=120)
                    good = checks[name][2](result)
                    detail = "" if good else f": unexpected result {repr(result)[:200]}"
                except Exception as exc:  # report every job, not just the first failure
                    good, detail = False, f": {type(exc).__name__}: {exc}"
                ok &= good
                print(f"{'ok  ' if good else 'FAIL'} {name}{detail}")
        # A worker that dies mid-task (a C-level crash, an OOM kill in the field)
        # must surface as BrokenProcessPool - not a hang, and not a silently
        # empty result that looks like success.
        broken = False
        with ProcessPoolExecutor(1, mp_context=ctx) as pool:
            try:
                pool.submit(_crash_worker, None).result(timeout=120)
            except BrokenProcessPool:
                broken = True
        ok &= broken
        print(f"{'ok  ' if broken else 'FAIL'} broken-pool detection (BrokenProcessPool)")
        print("WORKER SELFTEST OK" if ok else "WORKER SELFTEST FAILED")
        return 0 if ok else 1
    finally:
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(run())
