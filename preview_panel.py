"""Preview panel for the right-hand side of the main window. PySide6 only.

Shows a large picture (or a type icon) and the basic facts about the file that
is selected in the results tree: type, extension, size, dates, location, and
the pixel size of an image. Images are decoded in a worker thread, so selecting
a row never blocks the window.
"""

from __future__ import annotations

import os
from datetime import datetime

from PySide6.QtCore import (
    QFileInfo, QMimeDatabase, QObject, QRunnable, QSize, Qt, QThreadPool, QUrl, Signal,
)
from PySide6.QtGui import QImage, QImageReader, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QFileIconProvider, QFormLayout, QFrame, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QSlider, QStackedWidget, QStyle, QVBoxLayout, QWidget,
)

import thumbs

PREVIEW_SIZE = 640          # longest side of the decoded preview, in pixels
MIN_PANEL_WIDTH = 220
EMPTY_TEXT = "Select a file to see its preview"
# Types the system labels neither audio/* nor video/* that Qt can still play.
PLAYABLE_EXTRA = {"application/ogg", "application/vnd.rn-realmedia", "application/mxf"}


def format_bytes(n: int) -> str:
    """"1.5 MB (1,572,864 bytes)" - the readable size plus the exact count."""
    if n < 1024:
        return f"{n} bytes"
    value, unit = float(n), "B"
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024.0
        if value < 1024:
            break
    return f"{value:.1f} {unit} ({n:,} bytes)"


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


class _Emitter(QObject):
    done = Signal(str, QImage)  # path, image (null image = could not load)


class _PreviewTask(QRunnable):
    """Decode one image, shrunk to PREVIEW_SIZE but never enlarged."""

    def __init__(self, path: str, emitter: _Emitter) -> None:
        super().__init__()
        self._path = path
        self._emitter = emitter

    def run(self) -> None:
        image = QImage()
        try:
            if os.path.getsize(self._path) <= thumbs.MAX_FILE_BYTES:
                reader = QImageReader(self._path)
                reader.setAutoTransform(True)  # honour EXIF rotation
                size = reader.size()
                if not size.isValid() or size.width() * size.height() <= thumbs.MAX_PIXELS:
                    if size.isValid() and max(size.width(), size.height()) > PREVIEW_SIZE:
                        size.scale(QSize(PREVIEW_SIZE, PREVIEW_SIZE), Qt.KeepAspectRatio)
                        reader.setScaledSize(size)
                    image = reader.read()
        except Exception:
            image = QImage()
        try:
            self._emitter.done.emit(self._path, image)
        except RuntimeError:
            pass  # the window closed while this ran


class _PictureLabel(QLabel):
    """Shows a pixmap scaled to fit the label, keeping the aspect ratio."""

    def __init__(self) -> None:
        super().__init__()
        self._pixmap: QPixmap | None = None
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumSize(MIN_PANEL_WIDTH - 20, 180)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setWordWrap(True)

    def show_pixmap(self, pixmap: QPixmap | None) -> None:
        self._pixmap = pixmap
        self._refit()

    def show_text(self, text: str) -> None:
        self._pixmap = None
        self.clear()
        self.setText(text)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refit()

    def _refit(self) -> None:
        if self._pixmap is None or self._pixmap.isNull():
            return
        target = self.size() - QSize(4, 4)
        if target.width() < 10 or target.height() < 10:
            return
        # Shrink to fit, but never enlarge past the real pixels (no blur).
        scaled = self._pixmap.scaled(
            target.boundedTo(self._pixmap.size()),
            Qt.KeepAspectRatio, Qt.SmoothTransformation,
        )
        self.setPixmap(scaled)


def format_clock(ms: int) -> str:
    """Milliseconds as "m:ss" (or "h:mm:ss")."""
    seconds = max(0, int(ms // 1000))
    h, rest = divmod(seconds, 3600)
    m, sec = divmod(rest, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


class MediaControls(QWidget):
    """Play/pause, seek bar, time and volume for one QMediaPlayer.

    Playback is self-contained in the app (Qt Multimedia + its bundled FFmpeg).
    A file starts playing or stays paused depending on the panel's autoplay setting.
    """

    error = Signal(str)
    video_changed = Signal(bool)  # the loaded file does / does not have a picture

    def __init__(self, video_widget: QVideoWidget, volume: float = 0.7) -> None:
        super().__init__()
        self._player = QMediaPlayer(self)
        self._audio = QAudioOutput(self)
        self._audio.setVolume(volume)
        self._player.setAudioOutput(self._audio)
        self._player.setVideoOutput(video_widget)
        self._seeking = False

        style = self.style()
        self._play_icon = style.standardIcon(QStyle.SP_MediaPlay)
        self._pause_icon = style.standardIcon(QStyle.SP_MediaPause)
        self._button = QPushButton(self._play_icon, "")
        self._button.setToolTip("Play / pause")
        self._button.setFixedWidth(40)
        self._button.clicked.connect(self._toggle)
        self._seek = QSlider(Qt.Horizontal)
        self._seek.setRange(0, 0)
        self._seek.setToolTip("Seek")
        self._seek.sliderPressed.connect(self._on_seek_pressed)
        self._seek.sliderReleased.connect(self._on_seek_released)
        self._seek.sliderMoved.connect(self._update_time_label)
        self._time = QLabel("0:00 / 0:00")
        self._time.setMinimumWidth(90)
        self._volume = QSlider(Qt.Horizontal)
        self._volume.setRange(0, 100)
        self._volume.setValue(int(volume * 100))
        self._volume.setFixedWidth(80)
        self._volume.setToolTip("Volume")
        self._volume.valueChanged.connect(lambda v: self._audio.setVolume(v / 100.0))

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.addWidget(self._button)
        top.addWidget(self._seek, stretch=1)
        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.addWidget(self._time)
        bottom.addStretch()
        bottom.addWidget(QLabel("Volume"))
        bottom.addWidget(self._volume)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(top)
        layout.addLayout(bottom)

        self._player.positionChanged.connect(self._on_position)
        self._player.durationChanged.connect(self._on_duration)
        self._player.playbackStateChanged.connect(self._on_state)
        self._player.hasVideoChanged.connect(self.video_changed)
        self._player.errorOccurred.connect(self._on_error)
        self.setEnabled(False)

    # --- public ---

    def load(self, path: str, want_picture: bool, autoplay: bool = False) -> None:
        """Load `path`: playing at once if `autoplay`, else paused (a video shows
        its first frame)."""
        self.release()
        self.setEnabled(True)
        self._player.setSource(QUrl.fromLocalFile(path))
        if autoplay:
            self._player.play()
        elif want_picture:
            self._player.pause()  # makes the first frame appear

    def release(self) -> None:
        """Stop and let go of the file (so it can be trashed or moved)."""
        self._player.stop()
        self._player.setSource(QUrl())
        self._seek.setRange(0, 0)
        self._update_time_label(0)
        self.setEnabled(False)

    def is_playing(self) -> bool:
        return self._player.playbackState() == QMediaPlayer.PlayingState

    # --- internals ---

    def _toggle(self) -> None:
        if self.is_playing():
            self._player.pause()
        else:
            if self._player.mediaStatus() == QMediaPlayer.EndOfMedia:
                self._player.setPosition(0)
            self._player.play()

    def _on_state(self, state) -> None:
        self._button.setIcon(
            self._pause_icon if state == QMediaPlayer.PlayingState else self._play_icon
        )

    def _on_duration(self, ms: int) -> None:
        self._seek.setRange(0, max(0, ms))
        self._update_time_label(self._player.position())

    def _on_position(self, ms: int) -> None:
        if not self._seeking:
            self._seek.setValue(ms)
            self._update_time_label(ms)

    def _update_time_label(self, ms: int) -> None:
        self._time.setText(f"{format_clock(ms)} / {format_clock(self._player.duration())}")

    def _on_seek_pressed(self) -> None:
        self._seeking = True

    def _on_seek_released(self) -> None:
        self._seeking = False
        self._player.setPosition(self._seek.value())

    def _on_error(self, _error, message: str) -> None:
        self.error.emit(message or "This file cannot be played")


class PreviewPanel(QFrame):
    """Large picture plus file facts for the file currently selected."""

    def __init__(self) -> None:
        super().__init__()
        self.setFrameShape(QFrame.StyledPanel)
        self.setMinimumWidth(MIN_PANEL_WIDTH)
        self._path = ""
        self.autoplay = True  # start audio/video as soon as its row is selected
        self._mime = QMimeDatabase()
        self._icons = QFileIconProvider()
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)  # one big decode at a time
        self._emitter = _Emitter(self)
        self._emitter.done.connect(self._on_image_ready)
        self._cache: dict[str, QPixmap | bool] = {}  # path -> pixmap | False (broken)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        self._picture = _PictureLabel()
        self._video = QVideoWidget()
        self._video.setMinimumSize(MIN_PANEL_WIDTH - 20, 180)
        self._stack = QStackedWidget()
        self._stack.addWidget(self._picture)
        self._stack.addWidget(self._video)
        layout.addWidget(self._stack, stretch=1)
        self._controls = MediaControls(self._video)
        self._controls.error.connect(self._on_play_error)
        self._controls.video_changed.connect(self._on_video_changed)
        self._controls.hide()
        layout.addWidget(self._controls)

        self._title = QLabel()
        self._title.setWordWrap(True)
        self._title.setTextInteractionFlags(Qt.TextSelectableByMouse)
        font = self._title.font()
        font.setBold(True)
        self._title.setFont(font)
        layout.addWidget(self._title)

        self._form = QFormLayout()
        self._form.setLabelAlignment(Qt.AlignRight | Qt.AlignTop)
        self._form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self._fields: dict[str, QLabel] = {}
        for key in ("Type", "Extension", "Size", "Dimensions", "Modified",
                    "Created", "Folder"):
            value = QLabel()
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            value.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            self._fields[key] = value
            self._form.addRow(f"{key}:", value)
        layout.addLayout(self._form)
        self.clear()

    # --- public ---

    def release_media(self) -> None:
        """Stop playback and release the file (call before trashing or closing)."""
        self._controls.release()

    def clear(self) -> None:
        """Show the empty state (nothing selected)."""
        self._controls.release()
        self._controls.hide()
        self._stack.setCurrentWidget(self._picture)
        self._path = ""
        self._title.clear()
        self._picture.show_text(EMPTY_TEXT)
        self._set_rows_visible(False)

    def show_file(self, path: str) -> None:
        """Show the preview and facts for `path`."""
        if not path:
            self.clear()
            return
        self._controls.release()  # the previous file stops the moment the selection moves
        self._controls.hide()
        self._stack.setCurrentWidget(self._picture)
        self._path = path
        info = QFileInfo(path)
        self._title.setText(os.path.basename(path))
        self._title.setToolTip(path)
        self._set_rows_visible(True)

        ext = os.path.splitext(path)[1].lstrip(".")
        self._fields["Extension"].setText(f".{ext.lower()}" if ext else "(none)")
        mime = self._mime.mimeTypeForFile(path)
        self._fields["Type"].setText(
            f"{mime.comment() or 'File'}  ({mime.name()})" if mime.isValid() else "File"
        )
        self._fields["Folder"].setText(os.path.dirname(path))
        self._fields["Folder"].setToolTip(path)

        try:
            st = os.stat(path)
        except OSError:
            self._fields["Size"].setText("unavailable")
            self._fields["Modified"].setText("unavailable")
            self._fields["Created"].setText("unavailable")
            self._fields["Dimensions"].setText("")
            self._picture.show_text("This file can no longer be read\n(moved, deleted or no access)")
            return
        self._fields["Size"].setText(format_bytes(st.st_size))
        self._fields["Modified"].setText(_stamp(st.st_mtime))
        created = info.birthTime()
        self._fields["Created"].setText(
            created.toString("yyyy-MM-dd HH:mm:ss") if created.isValid() else "not recorded"
        )

        if thumbs.is_image(path):
            reader = QImageReader(path)
            size = reader.size()
            self._fields["Dimensions"].setText(
                f"{size.width()} x {size.height()} pixels" if size.isValid() else "unknown"
            )
            cached = self._cache.get(path)
            if cached is False:
                self._show_broken()
            elif cached is not None:
                self._picture.show_pixmap(cached)
            else:
                self._picture.show_text("Loading...")
                self._pool.clear()  # drop decodes for rows we already left
                self._pool.start(_PreviewTask(path, self._emitter))
        else:
            self._fields["Dimensions"].setText("")
            self._picture.show_pixmap(self._type_icon(info))
            kind = mime.name().split("/")[0] if mime.isValid() else ""
            if kind in ("audio", "video") or mime.name() in PLAYABLE_EXTRA:
                is_video = kind == "video"
                self._controls.show()
                if is_video:
                    self._stack.setCurrentWidget(self._video)
                self._controls.load(path, want_picture=is_video, autoplay=self.autoplay)

    # --- internals ---

    def _set_rows_visible(self, visible: bool) -> None:
        for i in range(self._form.rowCount()):
            for role in (QFormLayout.LabelRole, QFormLayout.FieldRole):
                item = self._form.itemAt(i, role)
                if item is not None and item.widget() is not None:
                    item.widget().setVisible(visible)
        if not visible:
            for label in self._fields.values():
                label.clear()
            return
        # Dimensions only applies to pictures.
        is_pic = thumbs.is_image(self._path)
        self._fields["Dimensions"].setVisible(is_pic)
        label = self._form.labelForField(self._fields["Dimensions"])
        if label is not None:
            label.setVisible(is_pic)

    def _type_icon(self, info: QFileInfo) -> QPixmap:
        icon = self._icons.icon(info)
        pixmap = icon.pixmap(QSize(128, 128))
        if pixmap.isNull():
            pixmap = self._icons.icon(QFileIconProvider.File).pixmap(QSize(128, 128))
        return pixmap

    def _on_video_changed(self, has_video: bool) -> None:
        """Show the video area only for files that really have a picture."""
        if not self._path or not self._controls.isVisible():
            return
        if has_video:
            self._stack.setCurrentWidget(self._video)
        else:
            self._stack.setCurrentWidget(self._picture)

    def _on_play_error(self, message: str) -> None:
        if not self._path:
            return
        self._stack.setCurrentWidget(self._picture)
        self._picture.show_text(f"Cannot be played here\n({message})")
        self._controls.setEnabled(False)

    def _show_broken(self) -> None:
        self._picture.show_text("Cannot be opened as a picture\n(it may be damaged)")

    def _on_image_ready(self, path: str, image: QImage) -> None:
        if image.isNull():
            self._cache[path] = False
        else:
            self._cache[path] = QPixmap.fromImage(image)
        while len(self._cache) > 12:  # previews are big; keep only a few
            self._cache.pop(next(iter(self._cache)))
        if path != self._path:
            return  # the selection moved on
        if image.isNull():
            self._show_broken()
        else:
            self._picture.show_pixmap(self._cache[path])
