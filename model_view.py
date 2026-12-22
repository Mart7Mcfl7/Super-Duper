"""Interactive 3D model view for the preview panel, drawn by the optional f3d library.

Hold the left mouse button and drag to turn the model, use the wheel to zoom, drag
with the middle button (or Shift + left) to move it, and double-click to go back to
the first view. The mouse handling is f3d's own, so it feels like the f3d viewer.

f3d (BSD licence, `pip install -r requirements-3d.txt`) is OPTIONAL. Without it, or
when this display cannot give an OpenGL context (remote desktops, some VMs, the
"offscreen" Qt platform used by the self-tests), the preview panel keeps showing the
still picture drawn by meshpreview, exactly as before. List thumbnails never use f3d.

How it is embedded: f3d draws into the OpenGL context of a QOpenGLWidget
(`f3d.Engine.create_external(context.getProcAddress)`), and the widget forwards its
mouse events to f3d's interactor. Everything runs in the GUI thread; there is no timer,
the widget only redraws after an event.

Everything that decides WHETHER the view is used (status, can_show, the fallbacks) is
plain Python and is tested by the self-test below without f3d or a display. The drawing
itself needs a real OpenGL display and is checked by hand.
"""

from __future__ import annotations

import os
import time
from typing import Optional

from PySide6.QtCore import QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QOffscreenSurface, QOpenGLContext, QSurfaceFormat
from PySide6.QtOpenGLWidgets import QOpenGLWidget

import meshpreview

INSTALL_HINT = ("To turn models with the mouse, install the 3D view extra:\n"
                "pip install -r requirements-3d.txt")
NO_GL_HINT = "The 3D view cannot start on this display (no usable OpenGL); showing a still picture."
DISABLE_ENV = "SUPER_DUPER_NO_F3D"   # set to 1 to never use f3d (still pictures only)
LOAD_DELAY_MS = 150                  # wait this long after a selection before loading (arrow-key scrolling)

# Formats the view is used for (only those the installed f3d really reads count, see
# can_show). Ambiguous extensions f3d also claims (.bin, .e, .g, .x, .nc, ...) and the
# image formats it reads are left out on purpose.
MESH_EXTENSIONS = frozenset({
    "stl", "obj", "ply", "3mf", "amf", "off", "gltf", "glb", "fbx", "dae", "3ds",
    "wrl", "vrml", "vtk", "vtp", "abc", "drc",
})
# CAD formats are turned into triangles while loading, which is slow for big files:
# above CAD_MAX_BYTES they are not opened automatically.
CAD_EXTENSIONS = frozenset({"step", "stp", "iges", "igs", "brep", "fcstd", "ifc"})
CAD_MAX_BYTES = 30 * 1024 * 1024
MESH_MAX_BYTES = meshpreview.MAX_FILE_BYTES
Z_UP = frozenset({"stl", "3mf", "amf"})      # 3D-printing formats: z points up
VIEW_DIRECTION = (1.0, -1.3, 0.9)            # same three-quarter view as meshpreview's still picture
NO_GL_PLATFORMS = frozenset({"offscreen", "minimal", "vnc", "linuxfb"})

_f3d = None            # the imported module, once
_import_error = ""     # why it could not be imported ("" = not tried or fine)
_gl_problem: Optional[str] = None   # None = not probed yet, "" = fine, else the reason
_broken = ""           # the view failed at runtime: f3d is not used again this session
_extensions: Optional[frozenset] = None


def _load_qt_ffmpeg_first() -> None:
    """Have Qt load its FFmpeg libraries before f3d loads its own.

    Both ship a libavcodec.so.<n> with the same name, and a process gets only one: the
    first. f3d's is cut down to almost nothing, and with it Qt's player ends the whole
    app ("undefined symbol: avpriv_...") on the first video or song. Qt's is complete,
    and f3d works with it."""
    if QGuiApplication.instance() is None:
        return
    try:
        from PySide6.QtMultimedia import QMediaPlayer
        QMediaPlayer()     # makes Qt load its player plugin, and FFmpeg with it
    except Exception:
        pass   # no player then, but the 3D view still works


def _import_f3d():
    """Import f3d (a separate function so the self-test can pretend it is missing)."""
    _load_qt_ffmpeg_first()
    import f3d
    try:
        f3d.Log.set_verbose_level(f3d.Log.VerboseLevel.ERROR)  # no progress bars on the terminal
    except Exception:
        pass
    return f3d


def f3d_module():
    """The f3d module, or None when it is not installed (or does not load)."""
    global _f3d, _import_error
    if _f3d is None and not _import_error:
        try:
            _f3d = _import_f3d()
        except Exception as exc:   # ImportError, or a broken wheel (missing system library)
            _import_error = str(exc) or type(exc).__name__
    return _f3d


def probe_gl() -> str:
    """"" when this display can give the OpenGL context f3d needs, else why not. Cached."""
    global _gl_problem
    if _gl_problem is None:
        _gl_problem = _probe_gl()
    return _gl_problem


def _probe_gl() -> str:
    app = QGuiApplication.instance()
    if app is None:
        return "no application"
    platform = QGuiApplication.platformName()
    if platform in NO_GL_PLATFORMS:
        return f"the '{platform}' display has no OpenGL"
    try:
        ctx = QOpenGLContext()
        ctx.setFormat(QSurfaceFormat.defaultFormat())
        if not ctx.create():
            return "no OpenGL context"
        if ctx.isOpenGLES():
            return "only OpenGL ES is available"
        surface = QOffscreenSurface()
        surface.setFormat(ctx.format())
        surface.create()
        if not surface.isValid() or not ctx.makeCurrent(surface):
            return "the OpenGL context cannot be used"
        ctx.doneCurrent()
        major, minor = ctx.format().majorVersion(), ctx.format().minorVersion()
        if (major, minor) < (3, 2):
            return f"OpenGL {major}.{minor} is too old (3.2 needed)"
    except Exception as exc:
        return f"OpenGL check failed: {exc}"
    return ""


def status() -> tuple[str, str]:
    """("ok" | "missing" | "no-gl" | "disabled", detail) - can the interactive view be used?"""
    if os.environ.get(DISABLE_ENV, "") not in ("", "0"):
        return "disabled", f"{DISABLE_ENV} is set"
    if f3d_module() is None:
        return "missing", _import_error
    if _broken:
        return "no-gl", _broken
    problem = probe_gl()
    if problem:
        return "no-gl", problem
    return "ok", ""


def mark_broken(reason: str) -> None:
    """The view failed while running: use still pictures for the rest of the session."""
    global _broken
    _broken = reason or "the 3D view failed"


def readable_extensions() -> frozenset:
    """Extensions the installed f3d reads (lower case, no dot); empty without f3d."""
    global _extensions
    if _extensions is None:
        mod = f3d_module()
        found = set()
        if mod is not None:
            try:
                for reader in mod.Engine.get_readers_info():
                    found.update(e.lower() for e in reader.extensions)
            except Exception:
                found = set()
        _extensions = frozenset(found)
    return _extensions


def is_candidate(path: str) -> bool:
    """A file type this view is meant for (whether or not f3d is installed)."""
    ext = os.path.splitext(path)[1][1:].lower()
    return ext in MESH_EXTENSIONS or ext in CAD_EXTENSIONS


def can_show(path: str, size: Optional[int] = None) -> bool:
    """True when the installed f3d reads this file type and it is small enough to open
    without a long wait. Does not check status() (the display); the panel does both."""
    ext = os.path.splitext(path)[1][1:].lower()
    if ext not in MESH_EXTENSIONS and ext not in CAD_EXTENSIONS:
        return False
    if ext not in readable_extensions():
        return False
    if size is None:
        try:
            size = os.path.getsize(path)
        except OSError:
            return False
    limit = CAD_MAX_BYTES if ext in CAD_EXTENSIONS else MESH_MAX_BYTES
    return 0 < size <= limit


def view_options(path: str) -> dict:
    """f3d options for one file: the app's colours, smooth edges, z up for print formats."""
    bg = [c / 255.0 for c in meshpreview.BACKGROUND]
    ext = os.path.splitext(path)[1][1:].lower()
    opts = {
        "render.background.color": bg,
        "render.effect.antialiasing.mode": "fxaa",
        "scene.up_direction": [0.0, 0.0, 1.0] if ext in Z_UP else [0.0, 1.0, 0.0],
        "ui.loader_progress": False,
    }
    if ext in ("stl", "off", "ply", "obj"):   # usually no colours of their own
        opts["model.color.rgb"] = [c / 255.0 for c in meshpreview.MODEL_COLOUR]
    return opts


def view_position(focal, position, z_up: bool):
    """Camera position for the three-quarter view, at the distance f3d chose."""
    dist = sum((p - f) ** 2 for p, f in zip(position, focal)) ** 0.5 or 1.0
    x, y, z = VIEW_DIRECTION
    d = (x, y, z) if z_up else (x, z, -y)          # the same view with y pointing up
    norm = sum(v * v for v in d) ** 0.5
    return tuple(f + dist * v / norm for f, v in zip(focal, d))


def describe_scene(info) -> str:
    """The Model fact for formats meshpreview cannot read (from f3d's scene info)."""
    try:
        cells, points = int(info.number_of_cells), int(info.number_of_points)
    except Exception:
        return ""
    return f"{cells:,} faces, {points:,} points" if cells or points else ""


# --- mouse mapping (pure: the self-test checks them with a stand-in interactor) ---

def f3d_button(interactor, button) -> Optional[object]:
    mb = interactor.MouseButton
    return {Qt.LeftButton: mb.LEFT, Qt.RightButton: mb.RIGHT, Qt.MiddleButton: mb.MIDDLE}.get(button)


def f3d_wheel(interactor, dx: int, dy: int) -> Optional[object]:
    wd = interactor.WheelDirection
    if dy:
        return wd.FORWARD if dy > 0 else wd.BACKWARD
    if dx:
        return wd.LEFT if dx > 0 else wd.RIGHT
    return None


def f3d_modifier(interactor, modifiers) -> object:
    im = interactor.InputModifier
    ctrl, shift = bool(modifiers & Qt.ControlModifier), bool(modifiers & Qt.ShiftModifier)
    if ctrl and shift:
        return im.CTRL_SHIFT
    return im.CTRL if ctrl else im.SHIFT if shift else im.NONE


class ModelView(QOpenGLWidget):
    """One f3d view. load(path) shows a model, release() empties it.

    failed(reason) means it cannot draw at all (the panel switches to still pictures,
    and so does every later panel: see mark_broken). load_failed(path, reason) is for
    one file f3d could not read. loaded(path, facts) after a model is shown.
    """

    failed = Signal(str)
    load_failed = Signal(str, str)
    loaded = Signal(str, str)

    def __init__(self, f3d=None, parent=None) -> None:
        super().__init__(parent)
        self._f3d = f3d if f3d is not None else f3d_module()
        self._engine = None
        self._path = ""          # the model on screen
        self._pending = ""       # the model to load next
        self._dead = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._load_pending)
        self.setMinimumSize(meshpreview.PREVIEW_PX // 3, 180)
        self.setToolTip("Drag: turn  ·  Wheel: zoom  ·  Middle drag or Shift+drag: move  ·  "
                        "Double-click: reset")

    # --- public ---

    def load(self, path: str) -> None:
        """Show `path` (after a short pause, so scrolling through a list stays quick)."""
        self._pending = path
        if not self._dead:
            self._timer.start(LOAD_DELAY_MS)

    def release(self) -> None:
        """Forget the model (frees its memory)."""
        self._timer.stop()
        self._pending = ""
        if self._path and self._engine is not None:
            self._with_context(lambda: self._engine.scene.clear())
        self._path = ""
        self.update()

    def current_path(self) -> str:
        return self._path

    def pending_path(self) -> str:
        return self._pending

    def is_dead(self) -> bool:
        return self._dead

    # --- OpenGL ---

    def initializeGL(self) -> None:
        ctx = self.context()
        if ctx is None or not ctx.isValid():
            self._fail("no OpenGL context")
            return
        ctx.aboutToBeDestroyed.connect(self._teardown)
        self._init_engine(ctx.getProcAddress)

    def _init_engine(self, get_proc_address) -> None:
        if self._dead or self._engine is not None:
            return
        if self._f3d is None:
            self._fail("f3d is not installed")
            return
        try:
            engine = self._f3d.Engine.create_external(get_proc_address)
            engine.options.update({"render.background.color": [c / 255.0 for c in meshpreview.BACKGROUND]})
        except Exception as exc:
            self._fail(f"the 3D view could not start: {exc}")
            return
        self._engine = engine
        self._apply_size()
        if self._pending:          # asked for before the widget was first shown
            self._timer.stop()
            self._load_pending()

    def resizeGL(self, _w: int, _h: int) -> None:
        self._apply_size()

    def paintGL(self) -> None:
        if self._engine is None:
            return
        try:
            self._engine.window.render()
            self._make_opaque()
        except Exception as exc:
            self._fail(f"the 3D view stopped drawing: {exc}")

    def _apply_size(self) -> None:
        if self._engine is not None:
            r = self.devicePixelRatioF()
            self._engine.window.size = (max(1, round(self.width() * r)), max(1, round(self.height() * r)))

    def _make_opaque(self) -> None:
        """f3d leaves the background transparent; make it solid so the panel shows our colour."""
        ctx = self.context()
        if ctx is None:
            return
        gl = ctx.functions()
        gl.glBindFramebuffer(0x8D40, self.defaultFramebufferObject())   # GL_FRAMEBUFFER: Qt's, not f3d's
        gl.glDisable(0x0C11)   # GL_SCISSOR_TEST
        gl.glColorMask(False, False, False, True)
        gl.glClearColor(0.0, 0.0, 0.0, 1.0)
        gl.glClear(0x4000)   # GL_COLOR_BUFFER_BIT
        gl.glColorMask(True, True, True, True)

    def _with_context(self, fn):
        """Run fn with this widget's OpenGL context current (when it has one)."""
        if self.context() is None:
            return fn()
        self.makeCurrent()
        try:
            return fn()
        finally:
            self.doneCurrent()

    def _teardown(self) -> None:
        if self._engine is not None:
            try:
                self.makeCurrent()
                self._engine = None
                self.doneCurrent()
            except Exception:
                self._engine = None

    def _fail(self, reason: str) -> None:
        if self._dead:
            return
        self._dead = True
        self._timer.stop()
        mark_broken(reason)
        # not from inside initializeGL / paintGL: the panel hides this widget in response
        QTimer.singleShot(0, lambda: self.failed.emit(reason))

    # --- loading ---

    def _load_pending(self) -> None:
        path = self._pending
        if not path or self._dead or self._engine is None:
            return   # (no engine yet: initializeGL loads it once the widget is shown)
        try:
            facts = self._with_context(lambda: self._load(path))
        except Exception as exc:
            self._path = ""
            self.load_failed.emit(path, str(exc) or "f3d could not read this file")
            return
        if path != self._pending:
            return
        self._path = path
        self.update()
        self.loaded.emit(path, facts)

    def _load(self, path: str) -> str:
        engine = self._engine
        engine.scene.clear()
        engine.options.update(view_options(path))
        engine.scene.add(path)
        facts = describe_scene(engine.scene.get_scene_info())
        cam = engine.window.camera
        cam.reset_to_bounds()
        z_up = os.path.splitext(path)[1][1:].lower() in Z_UP
        cam.position = view_position(cam.focal_point, cam.position, z_up)
        cam.view_up = (0.0, 0.0, 1.0) if z_up else (0.0, 1.0, 0.0)
        cam.set_current_as_default()
        return facts

    # --- mouse ---

    def _interactor(self):
        if self._engine is None or not self._path:
            return None
        return self._engine.interactor

    def _pos(self, event) -> tuple[float, float]:
        p: QPointF = event.position()
        r = self.devicePixelRatioF()
        return p.x() * r, p.y() * r

    def _send(self, fn) -> None:
        try:
            self._with_context(fn)
        except Exception:
            return
        self.update()

    def mousePressEvent(self, event) -> None:
        it = self._interactor()
        button = f3d_button(it, event.button()) if it is not None else None
        if button is None:
            return super().mousePressEvent(event)
        x, y = self._pos(event)

        def go():
            it.trigger_mod_update(f3d_modifier(it, event.modifiers()))
            it.trigger_mouse_position(x, y)
            it.trigger_mouse_button(it.InputAction.PRESS, button)
        self._send(go)

    def mouseMoveEvent(self, event) -> None:
        it = self._interactor()
        if it is None or not event.buttons():
            return super().mouseMoveEvent(event)
        x, y = self._pos(event)
        self._send(lambda: it.trigger_mouse_position(x, y))

    def mouseReleaseEvent(self, event) -> None:
        it = self._interactor()
        button = f3d_button(it, event.button()) if it is not None else None
        if button is None:
            return super().mouseReleaseEvent(event)
        x, y = self._pos(event)

        def go():
            it.trigger_mouse_position(x, y)
            it.trigger_mouse_button(it.InputAction.RELEASE, button)
            it.trigger_mod_update(it.InputModifier.NONE)
        self._send(go)

    def mouseDoubleClickEvent(self, event) -> None:
        if self._interactor() is None or event.button() != Qt.LeftButton:
            return super().mouseDoubleClickEvent(event)
        self._send(lambda: self._engine.window.camera.reset_to_default())

    def wheelEvent(self, event) -> None:
        it = self._interactor()
        if it is None:
            return super().wheelEvent(event)
        delta = event.angleDelta()
        direction = f3d_wheel(it, delta.x(), delta.y())
        if direction is None:
            return
        x, y = self._pos(event)

        def go():
            it.trigger_mouse_position(x, y)
            it.trigger_mouse_wheel(direction)
        self._send(go)
        event.accept()


# --- self-test -----------------------------------------------------------------

def _reset_for_test() -> None:
    global _f3d, _import_error, _gl_problem, _broken, _extensions
    _f3d, _import_error, _gl_problem, _broken, _extensions = None, "", None, "", None


def selftest_player_with_f3d(folder: str) -> str:
    """Play a small video with f3d loaded: the two bring FFmpeg libraries of the same name,
    and the wrong one ends the process. Really decodes frames; needs f3d and av (PyAV)."""
    try:
        import av
        import numpy as np
    except ImportError:
        return "skipped: av is not installed"
    if f3d_module() is None:
        return "skipped: f3d is not installed"
    from PySide6.QtCore import QUrl
    from PySide6.QtMultimedia import QMediaPlayer, QVideoSink

    clip = os.path.join(folder, "f3d-player-check.mp4")
    with av.open(clip, "w") as out:
        stream = out.add_stream("mpeg4", rate=25)
        cc = stream.codec_context
        cc.width, cc.height, cc.pix_fmt = 128, 128, "yuv420p"
        for i in range(50):
            frame = av.VideoFrame.from_ndarray(np.full((128, 128, 3), i * 5, np.uint8), format="rgb24")
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)
    frames = []
    player, sink = QMediaPlayer(), QVideoSink()
    sink.videoFrameChanged.connect(lambda f: frames.append(1) if f.isValid() else None)
    player.setVideoSink(sink)
    player.setSource(QUrl.fromLocalFile(clip))
    player.play()
    end = time.monotonic() + 15
    while len(frames) < 5 and time.monotonic() < end:
        QGuiApplication.processEvents()
        time.sleep(0.01)
    player.stop()
    player.setSource(QUrl())
    assert len(frames) >= 5, f"no video with f3d loaded: {player.errorString()} ({len(frames)} frames)"
    return "ok"


def _selftest() -> None:
    """The decisions around the view, without f3d or a display. The OpenGL drawing
    itself cannot run headless: it is tried by hand on a real desktop."""
    import shutil
    import sys
    import tempfile
    import types

    from PySide6.QtWidgets import QApplication

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(sys.argv)
    global _import_f3d
    real_import = _import_f3d
    os.environ.pop(DISABLE_ENV, None)

    # --- a stand-in f3d: enough of the API for the fallback logic ---
    class _Enum:
        def __init__(self, *names):
            for n in names:
                setattr(self, n, n)

    class FakeInteractor:
        MouseButton = _Enum("LEFT", "RIGHT", "MIDDLE")
        WheelDirection = _Enum("FORWARD", "BACKWARD", "LEFT", "RIGHT")
        InputModifier = _Enum("NONE", "CTRL", "SHIFT", "CTRL_SHIFT")
        InputAction = _Enum("PRESS", "RELEASE")

    class Reader:
        def __init__(self, exts):
            self.extensions = exts

    def fake_module(create_external=None, add=None):
        calls = []

        class Scene:
            def clear(self):
                calls.append("clear")

            def add(self, path):
                if add is not None:
                    add(path)
                calls.append(("add", path))

            def get_scene_info(self):
                return types.SimpleNamespace(number_of_cells=12, number_of_points=8)

        class Camera:
            position, focal_point, view_up = (0.0, 0.0, 10.0), (0.0, 0.0, 0.0), (0.0, 1.0, 0.0)

            def reset_to_bounds(self):
                pass

            def set_current_as_default(self):
                pass

        class Engine:
            options = types.SimpleNamespace(update=lambda d: calls.append(("options", dict(d))))
            scene = Scene()
            window = types.SimpleNamespace(camera=Camera(), size=(1, 1), render=lambda: None)
            interactor = FakeInteractor()

            @staticmethod
            def get_readers_info():
                return [Reader(["stl", "obj"]), Reader(["step", "stp"]), Reader(["png", "bin"])]

            @staticmethod
            def create_external(_get):
                if create_external is not None:
                    create_external()
                return Engine()

        return types.SimpleNamespace(Engine=Engine, calls=calls)

    td = tempfile.mkdtemp()
    try:
        # 1. f3d not installed: status says so, nothing is offered
        _reset_for_test()
        _import_f3d = lambda: (_ for _ in ()).throw(ImportError("No module named 'f3d'"))
        state, detail = status()
        assert state == "missing" and "f3d" in detail, (state, detail)
        assert readable_extensions() == frozenset() and not can_show("x.stl", 100)
        assert is_candidate("x.STL") and is_candidate("a.step") and not is_candidate("a.png")

        # 2. f3d present: its reader list decides; ambiguous/image types are never used
        _reset_for_test()
        fake = fake_module()
        _import_f3d = lambda: fake
        assert can_show("a.STL", 1000) and can_show("a.obj", 1000) and can_show("a.step", 1000)
        assert not can_show("a.ply", 1000), "not in this f3d's readers"
        assert not can_show("a.png", 1000) and not can_show("a.bin", 1000), "never images or .bin"
        assert not can_show("a.stl", 0), "empty file"
        assert can_show("a.stl", MESH_MAX_BYTES) and not can_show("a.stl", MESH_MAX_BYTES + 1)
        assert not can_show("a.step", CAD_MAX_BYTES + 1), "big CAD files are not opened automatically"
        assert not can_show(os.path.join(td, "gone.stl")), "missing file"

        # 3. a display without OpenGL (the self-tests run on 'offscreen') -> no-gl
        if QGuiApplication.platformName() in NO_GL_PLATFORMS:
            state, detail = status()
            assert state == "no-gl" and "OpenGL" in detail, (state, detail)
        _reset_for_test()
        _import_f3d = lambda: fake
        globals()["_gl_problem"] = ""           # pretend the display is fine
        assert status() == ("ok", "")
        os.environ[DISABLE_ENV] = "1"
        assert status()[0] == "disabled"
        os.environ.pop(DISABLE_ENV)

        # 4. creating the engine fails at runtime -> failed() once, and f3d is off for the session
        def boom():
            raise RuntimeError("cannot create OpenGL window")
        view = ModelView(f3d=fake_module(create_external=boom))
        got = []
        view.failed.connect(got.append)
        view.load(os.path.join(td, "a.stl"))
        view._init_engine(lambda name: 0)
        app.processEvents()
        assert view.is_dead() and got and "could not start" in got[0], got
        assert status()[0] == "no-gl" and "could not start" in status()[1], status()
        view.load(os.path.join(td, "b.stl"))
        assert not view._timer.isActive(), "a dead view loads nothing"

        # 5. the engine works but one file cannot be read -> load_failed for that file only
        _reset_for_test()
        globals()["_gl_problem"] = ""

        def bad_file(_path):
            raise RuntimeError("unreadable")
        view = ModelView(f3d=fake_module(add=bad_file))
        bad = []
        view.load_failed.connect(lambda p, m: bad.append((p, m)))
        view._init_engine(lambda name: 0)
        view.load(os.path.join(td, "broken.stl"))
        view._load_pending()
        assert bad and bad[0][0].endswith("broken.stl") and not view.is_dead(), bad
        assert view.current_path() == "" and status()[0] == "ok", "one bad file does not disable the view"

        # 6. a good load: options, camera, facts; release forgets the model
        fake = fake_module()
        view = ModelView(f3d=fake)
        done = []
        view.loaded.connect(lambda p, f: done.append((p, f)))
        view.load(os.path.join(td, "good.stl"))
        view._init_engine(lambda name: 0)      # loads what was asked before the engine existed
        assert done and done[0][1] == "12 faces, 8 points", done
        assert view.current_path().endswith("good.stl")
        opts = [c[1] for c in fake.calls if c[0] == "options"][-1]
        assert opts["scene.up_direction"] == [0.0, 0.0, 1.0], "STL is z-up"
        assert view_options("a.glb")["scene.up_direction"] == [0.0, 1.0, 0.0]
        assert "model.color.rgb" not in view_options("a.glb"), "glTF keeps its own colours"
        view.release()
        assert view.current_path() == "" and view.pending_path() == ""

        # 7. mouse mapping, wheel, modifiers; the view direction keeps f3d's distance
        it = FakeInteractor()
        assert f3d_button(it, Qt.LeftButton) == "LEFT" and f3d_button(it, Qt.BackButton) is None
        assert f3d_wheel(it, 0, 120) == "FORWARD" and f3d_wheel(it, 0, -120) == "BACKWARD"
        assert f3d_wheel(it, 0, 0) is None
        assert f3d_modifier(it, Qt.ShiftModifier) == "SHIFT"
        assert f3d_modifier(it, Qt.ControlModifier | Qt.ShiftModifier) == "CTRL_SHIFT"
        pos = view_position((1.0, 2.0, 3.0), (1.0, 2.0, 13.0), True)
        assert abs(sum((p - f) ** 2 for p, f in zip(pos, (1.0, 2.0, 3.0))) ** 0.5 - 10.0) < 1e-9
        assert pos[2] > 3.0 and pos[1] < 2.0, "seen from the front-right, above"

        # 8. the preview panel: still picture without f3d, the 3D view with it, and back on failure
        _selftest_panel(app, td, fake_module)
    finally:
        _import_f3d = real_import
        _reset_for_test()
    try:
        print("player with f3d loaded:", selftest_player_with_f3d(td))
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("model_view self-test OK")


def _selftest_panel(app, td: str, fake_module) -> None:
    global _import_f3d
    import preview_panel

    stl = os.path.join(td, "part.stl")
    obj = os.path.join(td, "part.obj")
    import struct
    tri = struct.pack("<12fH", 0, 0, 1, 0, 0, 0, 10, 0, 0, 0, 10, 0, 0)   # one triangle
    with open(stl, "wb") as fh:
        fh.write(b"\0" * 80 + struct.pack("<I", 1) + tri)
    open(obj, "w").write("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")

    # no f3d: today's still picture, plus the install hint
    _reset_for_test()
    _import_f3d = lambda: (_ for _ in ()).throw(ImportError("No module named 'f3d'"))
    panel = preview_panel.PreviewPanel()
    panel.show_file(stl)
    assert panel.showing_widget() is panel._picture, "no f3d -> still picture"
    assert panel._model_view is None, "no OpenGL widget is even created"
    if meshpreview.is_model(stl):
        assert not panel._hint.isHidden() and "requirements-3d.txt" in panel._hint.text()
    panel.show_file(obj)
    assert panel.showing_widget() is panel._picture and panel._hint.isHidden(), \
        "a format only f3d reads keeps its icon, no hint (as before)"

    # f3d installed but no OpenGL here: still picture, a short note, no install hint
    _reset_for_test()
    fake = fake_module()
    _import_f3d = lambda: fake
    globals()["_gl_problem"] = "the 'offscreen' display has no OpenGL"
    panel = preview_panel.PreviewPanel()
    panel.show_file(stl)
    assert panel.showing_widget() is panel._picture and panel._model_view is None
    assert "requirements-3d" not in panel._hint.text()

    # f3d and OpenGL: the 3D view is shown and asked for the file
    _reset_for_test()
    _import_f3d = lambda: fake
    globals()["_gl_problem"] = ""
    panel = preview_panel.PreviewPanel()
    panel.show_file(stl)
    assert panel.showing_widget() is panel._model_view, "f3d -> interactive view"
    assert panel._model_view.pending_path() == stl and panel._hint.isHidden()
    panel.show_file(obj)
    assert panel.showing_widget() is panel._model_view, "f3d reads .obj too"
    # selecting a picture or other file empties the view again
    txt = os.path.join(td, "notes.txt")
    open(txt, "w").write("x")
    panel.show_file(txt)
    assert panel.showing_widget() is panel._picture and panel._model_view.pending_path() == ""

    # one unreadable file: that file falls back, the next model uses the view again
    panel.show_file(stl)
    panel._model_view.load_failed.emit(stl, "unreadable")
    assert panel.showing_widget() is panel._picture
    panel.show_file(obj)
    assert panel.showing_widget() is panel._model_view

    # the view dies (no OpenGL after all): back to the still picture, now and for later files
    panel.show_file(stl)
    panel._model_view._fail("the 3D view could not start: test")
    app.processEvents()
    assert panel.showing_widget() is panel._picture, "failure -> still picture"
    panel.show_file(obj)
    assert panel.showing_widget() is panel._picture
    panel.clear()
    assert panel._hint.isHidden(), "nothing selected -> no hint"
    other = preview_panel.PreviewPanel()
    other.show_file(stl)
    assert other.showing_widget() is other._picture and other._model_view is None, \
        "a new panel (compare view) does not try again"
    _reset_for_test()


if __name__ == "__main__":
    # run it on the imported module, the one preview_panel uses (not a second copy as __main__)
    import model_view
    model_view._selftest()
