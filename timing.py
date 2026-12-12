"""Optional timing log, for finding out why something feels slow. Standard library only.

Off by default. Start the app with  SUPERDUPER_TIMING=1 ./run.sh  and it appends one
line per event to  <data folder>/timing.log  (the same folder as the Undo log): how long
a preview or thumbnail took to read, draw and show, whether the disk cache answered, and
every moment the window froze for more than 120 ms (the app logs a ui_stall above a
120 ms event-loop gap). It records file NAMES only, never file contents.
"""

from __future__ import annotations

import os
import threading
import time

_lock = threading.Lock()
_path: str | None = None
# The folder whose existence we already ensured. makedirs ran on EVERY log
# line before; one check per folder is enough (set_path resets it).
_dir_made: str | None = None


def enabled() -> bool:
    return os.environ.get("SUPERDUPER_TIMING", "").lower() in ("1", "true", "yes", "on")


def set_path(path: str) -> None:
    """Where the log goes (the app passes its data folder)."""
    global _path, _dir_made
    _path = path
    _dir_made = None  # a new log location needs its folder ensured again


def path() -> str:
    return _path or os.path.join(os.path.expanduser("~"), ".local", "share", "super-duper", "timing.log")


def log(event: str, **fields) -> None:
    """Append "HH:MM:SS.mmm event key=value ..." to the log when timing is on."""
    if not enabled():
        return
    global _dir_made
    now = time.time()
    stamp = time.strftime("%H:%M:%S", time.localtime(now)) + f".{int(now * 1000) % 1000:03d}"
    parts = []
    for key, value in fields.items():
        if isinstance(value, float):
            value = f"{value:.1f}" if key.endswith("_ms") else f"{value:.3f}"
        parts.append(f"{key}={value}")
    line = f"{stamp} {event} {' '.join(parts)}\n"
    try:
        with _lock:
            target = path()
            parent = os.path.dirname(target)
            if parent and parent != _dir_made:
                os.makedirs(parent, exist_ok=True)
                _dir_made = parent  # one-shot: later lines skip the makedirs
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        pass  # a log that cannot be written must never break the app


class Stopwatch:
    """ms = Stopwatch(); ... ; ms.ms() -> milliseconds since it started."""

    def __init__(self) -> None:
        self._t0 = time.perf_counter()

    def ms(self) -> float:
        return (time.perf_counter() - self._t0) * 1000.0


if __name__ == "__main__":
    import tempfile

    td = tempfile.mkdtemp()
    try:
        set_path(os.path.join(td, "t.log"))
        os.environ.pop("SUPERDUPER_TIMING", None)
        log("off", a=1)
        assert not os.path.exists(path()), "nothing is written unless timing is on"
        os.environ["SUPERDUPER_TIMING"] = "1"
        log("preview", file="a.stl", total_ms=12.345, hit=True)
        text = open(path()).read()
        assert " preview file=a.stl total_ms=12.3 hit=True" in text, text
        assert _dir_made == os.path.dirname(path())

        # the folder check is one-shot: later lines must not re-makedirs
        calls = []
        real_makedirs = os.makedirs
        os.makedirs = lambda p, **kw: (calls.append(p), real_makedirs(p, **kw))[1]
        try:
            log("preview", file="b.stl", total_ms=1.0, hit=True)
        finally:
            os.makedirs = real_makedirs
        assert not calls, f"makedirs must not run per line, got {calls}"
        assert len(open(path()).read().splitlines()) == 2

        # set_path to a new location re-arms the one-shot check
        set_path(os.path.join(td, "sub", "dir", "t2.log"))
        assert _dir_made is None
        log("first", x=1)
        assert os.path.isfile(path()) and _dir_made == os.path.dirname(path())
        assert len(open(path()).read().splitlines()) == 1
    finally:
        import shutil
        shutil.rmtree(td, ignore_errors=True)
    print("timing self-test OK")
