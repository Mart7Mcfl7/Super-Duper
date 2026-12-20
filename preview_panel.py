"""Preview panel for the right-hand side of the main window. PySide6 only.

Shows a large picture (or a type icon) and the basic facts about the file that
is selected in the results tree: type, extension, size, dates, location, and
the pixel size of an image. Images are decoded in a worker thread, so selecting
a row never blocks the window.

3D models: with the optional f3d library (model_view.py) the model can be turned with
the mouse; without it, or when the display has no usable OpenGL, the still picture
drawn by meshpreview is shown as before.
"""

from __future__ import annotations

import os
import time
from datetime import datetime

from PySide6.QtCore import (
    QFileInfo, QMimeDatabase, QObject, QRunnable, QSize, Qt, QThreadPool, QUrl, Signal,
)
from PySide6.QtGui import QImage, QImageReader, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaFormat, QMediaMetaData, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QFileIconProvider, QFormLayout, QFrame, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QSlider, QStackedWidget, QStyle, QVBoxLayout, QWidget,
)

import meshpreview
import model_view
import renderer
import thumbs
import timing
import util

PREVIEW_SIZE = 640          # longest side of a decoded picture preview, in pixels
MIN_PANEL_WIDTH = 220
EMPTY_TEXT = "Select a file to see its preview"
FIELD_NAMES = ("Type", "Extension", "Size", "Dimensions", "Model", "Duration", "Video", "Audio",
               "Modified", "Created", "Folder")
MEDIA_FIELDS = ("Duration", "Video", "Audio")
# Types the system labels neither audio/* nor video/* that Qt can still play.
PLAYABLE_EXTRA = {"application/ogg", "application/vnd.rn-realmedia", "application/mxf"}
CACHE_LIMIT = 12            # decoded previews are big; only this many stay in memory


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


class _Emitter(QObject):
    done = Signal(str, QImage, str)  # path, image (null image = could not load), model facts


class _PreviewTask(QRunnable):
    """Decode one image, shrunk to PREVIEW_SIZE but never enlarged."""

    def __init__(self, path: str, emitter: _Emitter) -> None:
        super().__init__()
        self._path = path
        self._emitter = emitter

    def run(self) -> None:
        image = QImage()
        info = ""
        try:
            if meshpreview.is_model(self._path):
                # drawn in a separate process (and cached on disk), so the window never waits for it
                drawn = renderer.service("preview").render(
                    self._path, meshpreview.PREVIEW_PX, meshpreview.PREVIEW_BUDGET,
                    also=[(thumbs.THUMB_SIZE * 2, meshpreview.THUMB_BUDGET)])
                if drawn is not None:
                    image, info = QImage.fromData(drawn[0], "PNG"), drawn[1]
            elif os.path.getsize(self._path) <= thumbs.MAX_FILE_BYTES:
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
            self._emitter.done.emit(self._path, image, info)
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
    started = Signal()            # playback began (the user pressed play, or autoplay)
    info_changed = Signal()       # duration / stream details became known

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
        self._player.metaDataChanged.connect(self.info_changed)
        self._player.durationChanged.connect(lambda _ms: self.info_changed.emit())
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

    def play(self) -> None:
        if self.isEnabled() and not self.is_playing():
            self._toggle()

    def pause(self) -> None:
        if self.is_playing():
            self._player.pause()

    def restart(self) -> None:
        if self.isEnabled():
            self._player.setPosition(0)
            self._player.play()

    def stream_details(self) -> dict:
        """What the player knows about the loaded file: duration_ms, resolution, codecs, bitrates."""
        md = self._player.metaData()
        out = {"duration_ms": self._player.duration()}
        size = md.value(QMediaMetaData.Key.Resolution)
        if size is not None and hasattr(size, "width") and size.width() > 0:
            out["resolution"] = (size.width(), size.height())
        for key, name in ((QMediaMetaData.Key.VideoBitRate, "video_bps"),
                          (QMediaMetaData.Key.AudioBitRate, "audio_bps")):
            value = md.value(key)
            if isinstance(value, int) and value > 0:
                out[name] = value
        for key, name, fn in ((QMediaMetaData.Key.VideoCodec, "video_codec", QMediaFormat.videoCodecName),
                              (QMediaMetaData.Key.AudioCodec, "audio_codec", QMediaFormat.audioCodecName)):
            value = md.value(key)
            if value is not None:
                try:
                    out[name] = fn(value)
                except Exception:
                    pass
        return out

    # --- internals ---

    def _toggle(self) -> None:
        if self.is_playing():
            self._player.pause()
        else:
            if self._player.mediaStatus() == QMediaPlayer.EndOfMedia:
                self._player.setPosition(0)
            self._player.play()

    def _on_state(self, state) -> None:
        playing = state == QMediaPlayer.PlayingState
        self._button.setIcon(self._pause_icon if playing else self._play_icon)
        if playing:
            self.started.emit()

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


def format_rate(bps: int) -> str:
    return f"{bps / 1_000_000:.1f} Mbps" if bps >= 1_000_000 else f"{bps / 1000:.0f} kbps"


class PreviewPanel(QFrame):
    """Large picture plus file facts for the file currently selected."""

    model_cached = Signal(str)  # a 3D model was drawn: its list thumbnail is now in the disk cache too
    facts_changed = Signal()   # a fact (e.g. duration) became known after the file was shown
    playback_started = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setFrameShape(QFrame.StyledPanel)
        self.setMinimumWidth(MIN_PANEL_WIDTH)
        self._path = ""
        self._forced_rows: set = set()  # rows kept visible (as "none") so side-by-side panes line up
        self.autoplay = True  # start audio/video as soon as its row is selected
        self._mime = QMimeDatabase()
        self._icons = QFileIconProvider()
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)  # one big decode at a time
        self._emitter = _Emitter(self)
        self._emitter.done.connect(self._on_image_ready)
        self._cache: dict[str, QPixmap | bool] = {}  # path -> pixmap | False (broken); insertion order = LRU order
        self._model_info: dict[str, str] = {}        # path -> "N triangles, X x Y x Z"
        self._model_view: model_view.ModelView | None = None  # made the first time a model is shown

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        self._picture = _PictureLabel()
        self._video = QVideoWidget()
        self._video.setMinimumSize(MIN_PANEL_WIDTH - 20, 180)
        self._stack = QStackedWidget()
        self._stack.addWidget(self._picture)
        self._stack.addWidget(self._video)
        layout.addWidget(self._stack, stretch=1)
        self._hint = QLabel()  # "install the 3D extra" / "no OpenGL here", under a model's still picture
        self._hint.setWordWrap(True)
        self._hint.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._hint.setStyleSheet("color: gray;")
        self._hint.hide()
        layout.addWidget(self._hint)
        self._controls = MediaControls(self._video)
        self._controls.error.connect(self._on_play_error)
        self._controls.video_changed.connect(self._on_video_changed)
        self._controls.info_changed.connect(self._on_info_changed)
        self._controls.started.connect(self.playback_started)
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
        for key in FIELD_NAMES:
            value = QLabel()
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            value.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            self._fields[key] = value
            self._form.addRow(f"{key}:", value)
        layout.addLayout(self._form)
        self.clear()

    # --- public ---

    def controls(self) -> "MediaControls":
        return self._controls

    def showing_widget(self) -> QWidget:
        """What the preview area shows now: the picture, the video, or the 3D view."""
        return self._stack.currentWidget()

    def set_forced_rows(self, keys) -> None:
        """Keep these rows visible even when empty (so panes in the compare view line up)."""
        keys = set(keys)
        if keys != self._forced_rows:
            self._forced_rows = keys
            self._apply_conditional_rows()

    def fact(self, key: str) -> str:
        return self._fields[key].text()

    def mark_differences(self, keys) -> None:
        """Highlight the facts named in `keys` (used by the compare view)."""
        for name, label in self._fields.items():
            label.setStyleSheet("color: #d9822b; font-weight: bold;" if name in keys else "")

    def release_media(self) -> None:
        """Stop playback and release the file (call before trashing or closing)."""
        self._controls.release()

    def clear(self) -> None:
        """Show the empty state (nothing selected)."""
        self._controls.release()
        self._controls.hide()
        self._stack.setCurrentWidget(self._picture)
        self._leave_model_view()
        self._hint.hide()
        self._path = ""
        self._title.clear()
        self._picture.show_text(EMPTY_TEXT)
        self._set_rows_visible(False)

    def show_file(self, path: str) -> None:
        """Show the preview and facts for `path`."""
        watch = timing.Stopwatch()
        self._clicked_at = time.perf_counter()
        self._show_file(path)
        if path:
            timing.log("preview_main_thread", file=os.path.basename(path), ms=watch.ms())

    def _cache_lookup(self, path: str):
        """The cached pixmap (False = known broken) or None, promoting the entry on a hit.

        The dict keeps insertion order and eviction below drops the FIRST key, so
        re-inserting on a hit turns the cache from FIFO into LRU: a preview you keep
        going back to survives, one you have not touched in a while is the one lost.
        """
        value = self._cache.get(path)
        if value is not None:
            del self._cache[path]
            self._cache[path] = value
        return value

    def _show_file(self, path: str) -> None:
        if not path:
            self.clear()
            return
        self._controls.release()  # the previous file stops the moment the selection moves
        self._controls.hide()
        self._stack.setCurrentWidget(self._picture)
        self._hint.hide()
        self._path = path
        info = QFileInfo(path)
        self._title.setText(os.path.basename(path))
        self._title.setToolTip(path)
        self._set_rows_visible(True)

        for key in ("Dimensions", "Model") + MEDIA_FIELDS:
            self._fields[key].clear()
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
            self._leave_model_view()
            self._apply_conditional_rows()
            return
        self._fields["Size"].setText(util.format_size_exact(st.st_size))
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
            cached = self._cache_lookup(path)
            if cached is False:
                self._show_broken()
            elif cached is not None:
                self._picture.show_pixmap(cached)
            else:
                self._picture.show_text("Loading...")
                self._pool.clear()  # drop decodes for rows we already left
                self._pool.start(_PreviewTask(path, self._emitter))
        elif meshpreview.is_model(path):
            self._fields["Dimensions"].setText("")
            cached = self._cache_lookup(path)
            if cached is False:
                self._picture.show_pixmap(self._type_icon(info))   # cannot be drawn: keep the icon
            elif cached is not None:
                self._picture.show_pixmap(cached)
                self._fields["Model"].setText(self._model_info.get(path, ""))
            else:
                self._picture.show_text("Drawing model...")
                self._pool.clear()
                self._pool.start(_PreviewTask(path, self._emitter))
            # The still picture is still drawn (it gives the Model facts and the list
            # thumbnail, and is the fallback); the 3D view goes in front of it.
            if not self._show_in_model_view(path, st.st_size):
                self._show_model_hint()
        elif self._show_in_model_view(path, st.st_size):
            self._fields["Dimensions"].setText("")
            self._picture.show_pixmap(self._type_icon(info))   # behind the view, and if it fails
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
        if self._stack.currentWidget() is not self._model_view:
            self._leave_model_view()
        self._apply_conditional_rows()

    # --- internals ---

    def _show_in_model_view(self, path: str, size: int) -> bool:
        """Put `path` in the interactive 3D view when f3d and OpenGL can do it."""
        if model_view.status()[0] != "ok" or not model_view.can_show(path, size):
            return False
        if self._model_view is None:
            try:
                view = model_view.ModelView()
            except Exception as exc:   # e.g. OpenGL widgets unsupported here
                model_view.mark_broken(str(exc))
                return False
            view.failed.connect(self._on_view_failed)
            view.load_failed.connect(self._on_view_load_failed)
            view.loaded.connect(self._on_view_loaded)
            self._stack.addWidget(view)
            self._model_view = view
        if self._model_view.is_dead():
            return False
        self._stack.setCurrentWidget(self._model_view)
        if path not in (self._model_view.current_path(), self._model_view.pending_path()):
            self._model_view.load(path)
        return True

    def _leave_model_view(self) -> None:
        """The selection is not a model in the 3D view: let it forget the old one."""
        if self._model_view is not None:
            self._model_view.release()

    def _show_model_hint(self) -> None:
        """Under a model's still picture: why it cannot be turned with the mouse."""
        state = model_view.status()[0]
        if state == "missing":
            self._hint.setText(model_view.INSTALL_HINT)
        elif state == "no-gl":
            self._hint.setText(model_view.NO_GL_HINT)
        else:
            self._hint.hide()
            return
        self._hint.show()

    def _on_view_failed(self, _reason: str) -> None:
        """No OpenGL after all: show the still picture (model_view stops offering itself)."""
        if self._stack.currentWidget() is self._model_view:
            self._stack.setCurrentWidget(self._picture)
            if self._path and meshpreview.is_model(self._path):
                self._show_model_hint()

    def _on_view_load_failed(self, path: str, _message: str) -> None:
        if path == self._path and self._stack.currentWidget() is self._model_view:
            self._stack.setCurrentWidget(self._picture)   # still picture, or the type icon

    def _on_view_loaded(self, path: str, facts: str) -> None:
        if path != self._path or not facts or meshpreview.is_model(path):
            return   # meshpreview's facts (triangles, size) win for the files it reads
        self._fields["Model"].setText(facts)
        self._apply_conditional_rows()
        self.facts_changed.emit()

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
        self._apply_conditional_rows()

    def _apply_conditional_rows(self) -> None:
        """Dimensions/Duration/Video/Audio only show when the file has them."""
        for key in ("Dimensions", "Model") + MEDIA_FIELDS:
            field = self._fields[key]
            if self._path and key in self._forced_rows and not field.text():
                field.setText("none")
            show = bool(self._path) and bool(field.text())
            field.setVisible(show)
            label = self._form.labelForField(field)
            if label is not None:
                label.setVisible(show)

    def _on_info_changed(self) -> None:
        """Fill Duration / Video / Audio once the player has read the file's header."""
        if not self._path or not self._controls.isEnabled():
            return
        d = self._controls.stream_details()
        if d.get("duration_ms", 0) > 0:
            self._fields["Duration"].setText(format_clock(d["duration_ms"]))
        video = []
        if "resolution" in d:
            video.append(f"{d['resolution'][0]} x {d['resolution'][1]}")
            self._fields["Dimensions"].setText(f"{d['resolution'][0]} x {d['resolution'][1]} pixels")
        if d.get("video_codec"):
            video.append(d["video_codec"])
        if d.get("video_bps"):
            video.append(format_rate(d["video_bps"]))
        self._fields["Video"].setText(", ".join(video))
        audio = [x for x in (d.get("audio_codec"),
                             format_rate(d["audio_bps"]) if d.get("audio_bps") else None) if x]
        self._fields["Audio"].setText(", ".join(audio))
        self._apply_conditional_rows()
        self.facts_changed.emit()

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

    def _on_image_ready(self, path: str, image: QImage, info: str = "") -> None:
        if image.isNull():
            self._cache[path] = False
        else:
            self._cache[path] = QPixmap.fromImage(image)
            if info:
                self._model_info[path] = info
                self.model_cached.emit(path)
        while len(self._cache) > CACHE_LIMIT:  # previews are big; keep only a few
            self._cache.pop(next(iter(self._cache)))  # the FIRST key: least recently used
        if path != self._path:
            return  # the selection moved on
        timing.log("preview_shown", file=os.path.basename(path), ok=not image.isNull(),
                   click_to_shown_ms=(time.perf_counter() - getattr(self, "_clicked_at", time.perf_counter())) * 1000.0)
        if image.isNull():
            if meshpreview.is_model(path):
                self._picture.show_pixmap(self._type_icon(QFileInfo(path)))
            else:
                self._show_broken()
        else:
            self._picture.show_pixmap(self._cache[path])
            if info:
                self._fields["Model"].setText(info)
                self._apply_conditional_rows()
                self.facts_changed.emit()
