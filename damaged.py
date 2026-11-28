"""Find damaged image copies: images that will not open, but have a readable
twin with the same name and a similar size.

Needs Qt only for decoding (thumbs.can_decode). No GUI code.

A file is only judged in formats every Qt build can decode (JPEG, PNG, GIF,
BMP), so an unusual-but-valid format is never reported as damaged. Being
unreadable does not prove the file is worthless, and a same-named twin does not
prove it is the same picture: the caller must show both and let the user decide.
"""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass
from typing import Callable, Optional

import thumbs
from matching import group_by_similar_name

CHECKABLE = {"jpg", "jpeg", "jpe", "png", "gif", "bmp"}


@dataclass(frozen=True)
class Finding:
    path: str          # the unreadable file
    size: int
    mtime: float
    twin_path: str     # the readable file of the same name, closest in size
    twin_size: int
    twin_mtime: float
    gap: float         # |size - twin_size| / max(size, twin_size), 0..1


_NUMBER = re.compile(r"\((\d+)\)$")


def _marker(name: str):
    """The trailing "(n)" number of a file name, or None ("Picture(11).jpg" -> "11")."""
    m = _NUMBER.search(os.path.splitext(name)[0].strip())
    return m.group(1) if m else None


def compatible_names(a: str, b: str) -> bool:
    """Could these two names be the same picture and a copy of it?

    The similar-name rules treat any "(n)" as a copy marker, but phones number
    different photos that way ("Picture(11)", "Picture(12)"). So two names that
    BOTH carry different numbers are not twins; "photo.jpg" ~ "photo (2).jpg" are.
    """
    if a.lower() == b.lower():
        return True
    ma, mb = _marker(a), _marker(b)
    return ma is None or mb is None or ma == mb


def checkable(name: str) -> bool:
    ext = os.path.splitext(name)[1][1:].lower()
    return ext in CHECKABLE and ext in thumbs.image_extensions()


def find_damaged(
    entries,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_flag: Optional[threading.Event] = None,
    readable_fn: Callable[[str], bool] = thumbs.can_decode,
) -> list[Finding]:
    """Return one Finding per unreadable image that has a readable same-name twin.

    entries are scanner.FileEntry objects. Names are compared with the app's
    similar-name rules ("photo (1).jpg" is a twin of "photo.jpg"). Findings are
    sorted by size gap, closest first. Only files that sit in a same-name group
    are ever decoded.
    """
    groups = group_by_similar_name([e for e in entries if checkable(e.name)])
    total = sum(len(members) for members in groups.values())
    done = 0
    findings: list[Finding] = []

    def cancelled() -> bool:
        return cancel_flag is not None and cancel_flag.is_set()

    for members in groups.values():
        if cancelled():
            break
        status: dict[str, Optional[bool]] = {}
        for e in members:
            if cancelled():
                break
            try:
                with open(e.path, "rb") as fh:
                    fh.read(1)
                status[e.path] = readable_fn(e.path)
            except OSError:
                status[e.path] = None  # cannot even be read: unknown, never flagged
            done += 1
            if progress_cb is not None:
                progress_cb(done, total, e.path)
        good = [e for e in members if status.get(e.path) is True]
        for e in members:
            if status.get(e.path) is not False:
                continue
            candidates = [g for g in good if compatible_names(e.name, g.name)]
            if not candidates:
                continue
            twin = min(candidates, key=lambda g: abs(g.size - e.size))
            gap = abs(twin.size - e.size) / max(twin.size, e.size, 1)
            findings.append(
                Finding(e.path, e.size, e.mtime, twin.path, twin.size, twin.mtime, gap)
            )
    findings.sort(key=lambda f: (f.gap, f.path))
    return findings


if __name__ == "__main__":
    import shutil
    import tempfile

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QColor, QGuiApplication, QImage

    from scanner import scan

    app = QGuiApplication([])
    tmp = os.path.realpath(tempfile.mkdtemp())
    try:
        def folder(name):
            path = os.path.join(tmp, name)
            os.makedirs(path)
            return path

        img = QImage(600, 400, QImage.Format_RGB32)
        img.fill(QColor("green"))
        good_a = os.path.join(folder("A"), "photo.jpg")
        img.save(good_a, "JPG", 90)
        good_bytes = open(good_a, "rb").read()

        # damaged: same size as the good twin, header + data scrambled
        bad_b = os.path.join(folder("B"), "photo.jpg")
        open(bad_b, "wb").write(bytes((b * 7 + 13) % 256 for b in good_bytes))
        # damaged, 4% smaller twin of a PNG, plus a "(1)" copy name
        png = os.path.join(folder("C"), "shot.png")
        img.save(png, "PNG")
        png_bytes = open(png, "rb").read()
        bad_png = os.path.join(folder("D"), "shot (1).png")
        open(bad_png, "wb").write(b"\x00" * int(len(png_bytes) * 0.96))
        # damaged with NO twin: must never be reported
        lonely = os.path.join(folder("E"), "lonely.jpg")
        open(lonely, "wb").write(b"noise" * 500)
        # damaged, same name as a good file but 10x smaller (a different picture?)
        small_good = os.path.join(folder("F"), "pic.jpg")
        img.save(small_good, "JPG", 90)
        small_bad = os.path.join(folder("G"), "pic.jpg")
        open(small_bad, "wb").write(b"x" * (os.path.getsize(small_good) // 10))
        # a format that is not checkable must never be judged
        heic = os.path.join(folder("H"), "photo.heic")
        open(heic, "wb").write(b"not decodable by qt" * 100)
        open(os.path.join(folder("I"), "photo.heic"), "wb").write(b"x" * 10)
        # phone numbering: "(11)" and "(12)" are different photos, not copy + original
        phone_good = os.path.join(folder("M"), "Picture(12).jpg")
        img.save(phone_good, "JPG", 90)
        phone_bad = os.path.join(folder("N"), "Picture(11).jpg")
        open(phone_bad, "wb").write(b"z" * os.path.getsize(phone_good))
        phone_orig = os.path.join(folder("O"), "Picture.jpg")
        img.save(phone_orig, "JPG", 90)
        # two readable copies: no finding
        img.save(os.path.join(folder("J"), "fine.jpg"), "JPG", 90)
        img.save(os.path.join(folder("K"), "fine.jpg"), "JPG", 50)
        # a file that cannot be read at all is unknown, not damaged
        locked = os.path.join(folder("L"), "photo.jpg")
        open(locked, "wb").write(b"locked")
        os.chmod(locked, 0)

        entries, _ = scan([tmp], set())
        events = []
        found = find_damaged(entries, progress_cb=lambda d, t, p: events.append((d, t)))
        by = {f.path: f for f in found}

        assert bad_b in by and by[bad_b].twin_path == good_a, found
        assert by[bad_b].gap < 0.001, by[bad_b].gap
        assert bad_png in by and by[bad_png].twin_path == png, "'shot (1).png' must pair with 'shot.png'"
        assert 0.03 < by[bad_png].gap < 0.05, by[bad_png].gap
        assert small_bad in by and by[small_bad].gap > 0.8, "large gaps are reported, the caller filters"
        assert lonely not in by, "no readable twin: never reported"
        assert by[phone_bad].twin_path == phone_orig, "Picture(11) pairs with Picture.jpg, never with Picture(12)"
        assert compatible_names("photo.jpg", "photo (2).jpg") and compatible_names("A.JPG", "a.jpg")
        assert not compatible_names("Picture(11).jpg", "Picture(12).jpg")
        assert not compatible_names("photo (1).jpg", "photo (2).jpg")
        assert not any(f.path in (good_a, png, small_good, heic) for f in found), "readable/other formats must not be flagged"
        assert not any("fine.jpg" in f.path for f in found)
        if os.geteuid() != 0:
            assert locked not in by, "unreadable-by-permission is unknown, not damaged"
        assert [f.gap for f in found] == sorted(f.gap for f in found), "sorted by gap"
        assert events and events[-1][0] == events[-1][1]

        flag = threading.Event()
        flag.set()
        assert find_damaged(entries, cancel_flag=flag) == []
        os.chmod(locked, 0o600)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("DAMAGED SELFTEST OK")
