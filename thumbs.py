"""Background thumbnail loading for the results tree. PySide6 only.

Images are decoded in worker threads (QImage is thread-safe, QPixmap is not)
with the decoder asked for a downscaled size, so a 20 MB JPEG costs about as
much as a small one. Results come back to the main thread through a signal.
"""

from __future__ import annotations

import os

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, Signal
from PySide6.QtGui import QImage, QImageReader

import meshpreview
import renderer

THUMB_SIZE = 72
# Skip absurdly large images instead of decoding them (memory / time).
MAX_PIXELS = 120_000_000
MAX_FILE_BYTES = 200 * 1024 * 1024

# WHY a thumbnail is absent - carried as the third argument of
# ThumbEmitter.done. The GUI words each one differently: "too big to bother"
# must not read as "damaged" (it conflated two very different situations).
# "" means the thumbnail was drawn.
TOO_BIG = "too-big"             # skipped: more than MAX_PIXELS (a decode would be huge)
TOO_BIG_FILE = "too-big-file"   # skipped: more than MAX_FILE_BYTES on disk
BROKEN = "broken"               # could not be decoded / drawn

_formats: set[str] | None = None


def image_extensions() -> set[str]:
    """Lower-case extensions Qt can decode here (without the dot). SVG is left out."""
    global _formats
    if _formats is None:
        found = {bytes(f).decode("ascii", "ignore").lower()
                 for f in QImageReader.supportedImageFormats()}
        found.discard("svg")
        found.discard("svgz")
        if "jpeg" in found or "jpg" in found:
            found.update({"jpg", "jpeg", "jpe"})
        _formats = found
    return _formats


def is_image(path: str) -> bool:
    return os.path.splitext(path)[1][1:].lower() in image_extensions()


def has_thumbnail(path: str) -> bool:
    """True if the app can draw a list thumbnail for this file (a picture or a 3D model)."""
    return is_image(path) or meshpreview.is_model(path)


class ThumbEmitter(QObject):
    """Lives in the main thread; tasks emit through it from worker threads."""

    # path, thumbnail (null image = absent), reason: "" when drawn, else one
    # of TOO_BIG / TOO_BIG_FILE / BROKEN (see the constants above).
    done = Signal(str, QImage, str)
    skipped = Signal(str)       # path: not drawn (scrolled away); try again when it is on screen
    deferred = Signal(str)      # path: a big model on a network share; its thumbnail comes once it is selected


class ThumbTask(QRunnable):
    def __init__(self, path: str, emitter: ThumbEmitter, size: int = THUMB_SIZE, wanted=None,
                 background: bool = False) -> None:
        super().__init__()
        self._path = path
        self._emitter = emitter
        self._size = size
        self._wanted = wanted   # callable(path) -> bool: is the row still on screen?
        self._background = background   # slow-lane job: a big network model IS read and drawn

    def run(self) -> None:
        image = QImage()
        reason = ""   # "" = drawn; the GUI words each absence differently
        try:
            if self._wanted is not None and not self._wanted(self._path):
                self._emitter.skipped.emit(self._path)   # scrolled away while waiting: do no work
                return
            if meshpreview.is_model(self._path):
                # 3D print model: drawn (in a separate process, with a disk cache) at double
                # size and scaled down for a smooth edge. A big model on a network share is
                # only shown if it is already cached; selecting it still draws the preview.
                drawn = renderer.service("thumb").render(
                    self._path, self._size * 2, meshpreview.THUMB_BUDGET,
                    cache_only=(not self._background) and renderer.is_big_network_model(self._path))
                if drawn is None:
                    if (not self._background) and renderer.is_big_network_model(self._path):
                        self._emitter.deferred.emit(self._path)
                        return
                    reason = BROKEN   # a model we cannot draw
                else:
                    image = QImage.fromData(drawn[0], "PNG").scaled(
                        self._size, self._size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            elif os.path.getsize(self._path) <= MAX_FILE_BYTES:
                reader = QImageReader(self._path)
                reader.setAutoTransform(True)  # honour EXIF rotation
                size = reader.size()
                if not size.isValid() or size.width() * size.height() <= MAX_PIXELS:
                    if size.isValid():
                        size.scale(QSize(self._size, self._size), Qt.KeepAspectRatio)
                        reader.setScaledSize(size)
                    image = reader.read()
                    if image.isNull():
                        reason = BROKEN   # header read, but the decode failed
                else:
                    reason = TOO_BIG   # fine, just huge: not "damaged"
            else:
                reason = TOO_BIG_FILE
        except Exception:
            image = QImage()
            reason = BROKEN
        try:
            self._emitter.done.emit(self._path, image, reason)
        except RuntimeError:
            pass  # the window was closed while this task was running


def can_decode(path: str) -> bool:
    """True if Qt can open the image (a small scaled decode, so it is cheap).

    This is the same test a viewer would fail: a file whose header or data is
    damaged returns False. Huge images are assumed fine without decoding.
    """
    try:
        reader = QImageReader(path)
        if not reader.canRead():
            return False
        size = reader.size()
        if size.isValid():
            if size.width() * size.height() > MAX_PIXELS:
                return True
            size.scale(QSize(64, 64), Qt.KeepAspectRatio)
            reader.setScaledSize(size)
        return not reader.read().isNull()
    except Exception:
        return False


if __name__ == "__main__":
    # Self-test: the extension rules and the absent-thumbnail reasons.
    import shutil
    import tempfile

    from PySide6.QtGui import QColor

    exts = image_extensions()
    assert "png" in exts and "jpg" in exts and "svg" not in exts, sorted(exts)
    assert is_image("photo.PNG") and not is_image("notes.txt")
    assert has_thumbnail("photo.png") and not has_thumbnail("notes.txt")

    tmp = tempfile.mkdtemp()
    try:
        good = os.path.join(tmp, "good.png")
        img = QImage(32, 24, QImage.Format_RGB32)
        img.fill(QColor(10, 200, 30))
        assert img.save(good, "PNG")
        broken = os.path.join(tmp, "broken.png")
        with open(broken, "wb") as fh:
            fh.write(b"not really a png")

        results = []
        emitter = ThumbEmitter()
        emitter.done.connect(
            lambda p, image, reason: results.append((p, image.isNull(), reason))
        )
        for path, want in ((good, (False, "")), (broken, (True, BROKEN))):
            results.clear()
            ThumbTask(path, emitter).run()
            assert len(results) == 1 and results[0][0] == path, results
            assert (results[0][1], results[0][2]) == want, (path, results)
        # "Too big to bother" cannot be built cheaply here (the cap is checked
        # from the image header), but the GUI relies on the three constants.
        assert {TOO_BIG, TOO_BIG_FILE, BROKEN} == {"too-big", "too-big-file", "broken"}
        assert can_decode(good) and not can_decode(broken)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("THUMBS SELFTEST OK")
