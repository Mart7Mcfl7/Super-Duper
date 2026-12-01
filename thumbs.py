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

    done = Signal(str, QImage)  # path, thumbnail (null image = could not load)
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
        except Exception:
            image = QImage()
        try:
            self._emitter.done.emit(self._path, image)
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
