"""GUI for the duplicate file finder.

PySide6 + standard library. Scans folders in a worker thread, groups
duplicate files, verifies groups by hashing, exports results to CSV and
persists its state (geometry, folder list, options, last export folder)
via QSettings.
"""

from __future__ import annotations

import csv
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime

from collections import OrderedDict

try:  # a friendly message instead of a bare traceback when the basics are missing
    import PySide6  # noqa: F401
    import PySide6.QtMultimedia  # noqa: F401  (PySide6-Addons: the preview player)
    import blake3  # noqa: F401
except ImportError as _exc:
    sys.exit(
        f"Super Duper cannot start: {_exc}.\n"
        "Install the required packages with:  pip install -r requirements.txt\n"
        "(or just run ./run.sh, which sets everything up)."
    )

from PySide6.QtCore import (
    Qt,
    QEventLoop,
    QFile,
    QSize,
    QThreadPool,
    QSettings,
    QStandardPaths,
    QThread,
    QTimer,
    QUrl,
)
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSplitter,
    QStatusBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

import audio
import cleanup
import export
import meshpreview
import netfolders
import renderer
import thumbs
import timing
import tracing
from damaged_dialog import DamagedDialog
from compare_dialog import compare_paths
from images_dialog import ImagesDialog
from models_dialog import ModelsDialog
from music_dialog import MusicDialog
from preview_panel import PreviewPanel
from trace_dialog import SafeListDialog, TraceResultsDialog
from videos_dialog import VideosDialog
from worker import (
    DamagedWorker, HashWorker, ImageWorker, MusicWorker, ScanWorker, TraceWorker, TrashWorker,
    ModelWorker, VideoWorker,
)

WINDOW_TITLE = "Super Duper"
WINDOW_SIZE = (1100, 700)
DEFAULT_COLUMN_WIDTHS = (560, 90, 380, 150)  # Name, Size, Folder, Modified

# At most this many groups (largest first) are drawn in the tree. Huge result
# sets froze the window; the full list stays in memory for Verify and Export.
MAX_DISPLAY_GROUPS = 2000

# Background thumbnails (network models): check this often, and wait this long after the
# last click or other work before starting the next one, so previews and scans come first.
BACKGROUND_TICK_MS = 700
BACKGROUND_IDLE_SECONDS = 2.0


# Extensions that run something when "opened" (scripts, installers, launchers).
_PROGRAM_EXTS = {
    ".sh", ".bash", ".run", ".appimage", ".desktop", ".bat", ".cmd", ".exe",
    ".com", ".msi", ".scr", ".ps1", ".jar", ".vbs", ".command",
}


def looks_like_program(path: str) -> bool:
    """True if opening the file would RUN something rather than show it.

    Decided by extension and by the file's first bytes (ELF binary, "#!" script,
    Windows "MZ" executable), NOT by the executable permission bit: NTFS / exFAT /
    FAT drives report every file as executable, so that bit says nothing there.
    """
    if os.path.splitext(path)[1].lower() in _PROGRAM_EXTS:
        return True
    try:
        with open(path, "rb") as f:
            head = f.read(4)
    except OSError:
        return False
    return head.startswith((b"\x7fELF", b"#!", b"MZ"))


def format_size(n: int) -> str:
    """Format a byte count: "0 B", "1.5 KB", "6.0 MB", "2.3 GB"."""
    if n < 1024:
        return f"{n} B"
    units = ["KB", "MB", "GB", "TB"]
    u = -1
    v = float(n)
    while v >= 1024 and u < len(units) - 1:
        v /= 1024.0
        u += 1
    return f"{v:.1f} {units[u]}"


def format_mtime(ts: float) -> str:
    """Format a timestamp as "YYYY-MM-DD HH:MM" local time."""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def make_fake_groups() -> list[dict]:
    """Return 5 fake duplicate groups with realistic names, folders and mtimes."""
    now = time.time()
    day = 86400.0
    return [
        {
            "title": "report.pdf",
            "size": 80 * 1024,
            "files": [
                {"name": "report.pdf", "size": 80 * 1024, "folder": "reports/kappa", "mtime": now - 3 * day},
                {"name": "report (1).pdf", "size": 80 * 1024, "folder": "reports/lambda", "mtime": now - 2 * day},
                {"name": "Copy of report.pdf", "size": 80 * 1024, "folder": "reports", "mtime": now - 1 * day},
                {"name": "report - Copy.pdf", "size": 80 * 1024, "folder": "reports/mu/nu", "mtime": now - 5 * day},
            ],
        },
        {
            "title": "big_file.bin",
            "size": 6 * 1024 * 1024,
            "files": [
                {"name": "big_file.bin", "size": 6 * 1024 * 1024, "folder": "docs/xi/found", "mtime": now - 10 * day},
                {"name": "big_file.bin", "size": 6 * 1024 * 1024, "folder": "media/backup", "mtime": now - 7 * day},
            ],
        },
        {
            "title": "dup_a.txt",
            "size": 51200,
            "files": [
                {"name": "dup_a.txt", "size": 51200, "folder": "docs/alpha", "mtime": now - 2 * day},
                {"name": "dup_a.txt", "size": 51200, "folder": "docs/beta/gamma", "mtime": now - 4 * day},
            ],
        },
        {
            "title": "empty.txt",
            "size": 0,
            "files": [
                {"name": "empty.txt", "size": 0, "folder": "docs/alpha", "mtime": now - 6 * day},
                {"name": "empty.txt", "size": 0, "folder": "media/eta", "mtime": now - 8 * day},
            ],
        },
        {
            "title": "large_pair.bin",
            "size": 153600,
            "files": [
                {"name": "large_pair.bin", "size": 153600, "folder": "media/eta", "mtime": now - 5 * day},
                {"name": "large_pair.bin", "size": 153600, "folder": "media/theta/iota", "mtime": now - 9 * day},
            ],
        },
    ]


class MainWindow(QMainWindow):
    """Main window for the duplicate file finder.

    Scans folders, groups duplicate files by name/size/content, verifies
    groups by hashing, exports results to CSV, and persists its state
    (geometry, folder list, options, last export folder) via QSettings.
    """

    def __init__(self, settings: QSettings | None = None) -> None:
        super().__init__()
        self._settings = (
            settings if settings is not None
            else QSettings("SuperDuper", "SuperDuper")
        )
        self.setWindowTitle(WINDOW_TITLE)
        self.resize(*WINDOW_SIZE)
        self._thread: QThread | None = None
        self._worker: ScanWorker | None = None
        self._scan_done = False
        self._hash_thread: QThread | None = None
        self._hash_worker: HashWorker | None = None
        self._verify_done = False
        self._groups: list[dict] = []
        self._retired: list = []
        self._cancel_requested = False
        self._last_export_folder = ""
        self._verified = False
        self._trash_thread: QThread | None = None
        self._trash_worker: TrashWorker | None = None
        self._trash_done = False
        self._trash_fn = self._default_trash_fn
        self._last_trash_result = None
        self._scan_roots: list[str] = []
        self._thumb_cache: "OrderedDict[str, object]" = OrderedDict()  # path -> QPixmap | False
        self._thumb_items: dict[str, list] = {}
        self._thumb_pending: set[str] = set()
        self._thumbs_loaded = 0
        self._thumb_pool = QThreadPool(self)
        self._thumb_pool.setMaxThreadCount(2)  # gentle on spinning / NTFS drives
        self._thumb_emitter = thumbs.ThumbEmitter(self)
        self._thumb_emitter.done.connect(self._on_thumb_ready)
        self._thumb_emitter.skipped.connect(lambda p: self._thumb_pending.discard(p))
        self._thumb_emitter.deferred.connect(self._on_thumb_deferred)
        self._thumb_emitter.skipped.connect(lambda p: setattr(self, "_bg_current", None) if p == self._bg_current else None)
        self._thumb_wanted: set = set()   # rows on screen now; queued thumbnails for others are skipped
        # Slow lane: thumbnails of 3D models on network shares are drawn in the background,
        # one at a time, and only while the app is otherwise idle (see _background_tick).
        self._bg_queue: list = []
        self._bg_current: str | None = None
        self._bg_pool = QThreadPool(self)
        self._bg_pool.setMaxThreadCount(1)
        self._last_click = 0.0
        self._bg_timer = QTimer(self)
        self._bg_timer.setInterval(BACKGROUND_TICK_MS)
        self._bg_timer.timeout.connect(self._background_tick)
        self._bg_timer.start()
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setSingleShot(True)
        self._thumb_timer.timeout.connect(self._request_visible_thumbnails)
        self._thumb_placeholder = QPixmap(thumbs.THUMB_SIZE, thumbs.THUMB_SIZE)
        self._thumb_placeholder.fill(Qt.transparent)
        self._thumb_broken = QPixmap(thumbs.THUMB_SIZE, thumbs.THUMB_SIZE)
        self._thumb_broken.fill(QColor(70, 70, 70))
        painter = QPainter(self._thumb_broken)
        painter.setPen(QColor(225, 90, 90))
        font = painter.font()
        font.setPointSize(26)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(self._thumb_broken.rect(), Qt.AlignCenter, "?")
        painter.end()
        # A big 3D model on a network share is not read just for a list icon: this tile stands in
        # until it has been selected once (the preview then caches its thumbnail).
        self._thumb_deferred = QPixmap(thumbs.THUMB_SIZE, thumbs.THUMB_SIZE)
        self._thumb_deferred.fill(QColor(52, 58, 68))
        painter = QPainter(self._thumb_deferred)
        painter.setPen(QColor(150, 190, 235))
        font = painter.font()
        font.setPointSize(16)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(self._thumb_deferred.rect(), Qt.AlignCenter, "3D")
        painter.end()
        self._damaged_thread: QThread | None = None
        self._damaged_worker: DamagedWorker | None = None
        self._damaged_done = False
        self._damaged_roots: list[str] = []
        self._music_thread: QThread | None = None
        self._music_worker: MusicWorker | None = None
        self._images_thread: QThread | None = None
        self._images_worker: ImageWorker | None = None
        self._images_done = False
        self._images_roots: list[str] = []
        self._videos_thread: QThread | None = None
        self._videos_worker: VideoWorker | None = None
        self._videos_done = False
        self._videos_roots: list[str] = []
        self._models_thread: QThread | None = None
        self._models_worker: ModelWorker | None = None
        self._models_done = False
        self._models_roots: list[str] = []
        self._music_done = False
        self._music_roots: list[str] = []
        self._safe_files: set[str] = set()
        self._safe_dirs: set[str] = set()
        self._trace_thread: QThread | None = None
        self._trace_worker: TraceWorker | None = None
        self._trace_done = False
        self._trace_safe_delete = False
        self._log_path = os.path.join(
            QStandardPaths.writableLocation(QStandardPaths.AppDataLocation),
            "trash-log.txt",
        )
        data_dir = os.path.dirname(self._log_path)
        timing.set_path(os.path.join(data_dir, "timing.log"))   # only written when SUPERDUPER_TIMING=1
        renderer.configure(os.path.join(data_dir, "previews-cache.sqlite"),
                           use_processes=not os.environ.get("SUPERDUPER_NO_RENDER_PROCESS"))
        self._start_stall_watch()
        self._build_ui()
        self._load_settings()
        self._refresh_undo_button()

    def _start_stall_watch(self) -> None:
        """With SUPERDUPER_TIMING=1: log every moment the window froze for over 120 ms."""
        if not timing.enabled():
            return
        import faulthandler

        self._stall_last = time.perf_counter()
        self._stall_timer = QTimer(self)
        self._stall_timer.setInterval(40)
        # If the window stays frozen for 3 s, Python writes what EVERY thread is doing into the
        # timing log (that is what shows where it is stuck). The timer re-arms it on every beat.
        try:
            os.makedirs(os.path.dirname(timing.path()), exist_ok=True)
            self._stall_dump_file = open(timing.path(), "a", encoding="utf-8")
        except OSError:
            self._stall_dump_file = None

        def beat() -> None:
            now = time.perf_counter()
            late = (now - self._stall_last) * 1000.0 - 40.0
            self._stall_last = now
            if self._stall_dump_file is not None:
                faulthandler.cancel_dump_traceback_later()
                faulthandler.dump_traceback_later(3, file=self._stall_dump_file)
            if late > 120.0:
                timing.log("ui_stall", ms=late)

        self._stall_timer.timeout.connect(beat)
        self._stall_timer.start()

    def _build_ui(self) -> None:
        """Build the layout: top bar, options, action row, tree, progress, status."""
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        # 1. Top bar: folders list + add/remove buttons.
        top = QWidget()
        top_layout = QHBoxLayout(top)
        self._folder_list = QListWidget()
        self._folder_list.setMaximumHeight(80)
        self._folder_list.setSelectionMode(QListWidget.ExtendedSelection)
        top_layout.addWidget(self._folder_list, stretch=1)
        self._add_btn = QPushButton("Add Folder...")
        self._add_btn.clicked.connect(self._on_add_folder)
        self._net_btn = QPushButton("Add network folder...")
        self._net_btn.setToolTip(
            "Add a folder on a network share (NAS) by its address, e.g. "
            "smb://nas.local/share/Folder. The share must be mounted by your desktop "
            "(open it once in the file manager); this finds where it is mounted."
        )
        self._net_btn.clicked.connect(self._on_add_network_folder)
        self._remove_btn = QPushButton("Remove Selected")
        self._remove_btn.clicked.connect(self._on_remove_folder)
        top_layout.addWidget(self._add_btn)
        top_layout.addWidget(self._net_btn)
        top_layout.addWidget(self._remove_btn)
        layout.addWidget(top)

        # 1b. Keep folders: never trashed, and preferred as the copy to keep.
        keep_row = QWidget()
        keep_layout = QHBoxLayout(keep_row)
        keep_label = QLabel("Keep folders:")
        keep_label.setToolTip(
            "Files in these folders are PROTECTED: they can never be moved to the "
            "Trash, and when Select... picks duplicates, the copy in a keep folder "
            "is the one that survives."
        )
        keep_layout.addWidget(keep_label)
        self._keep_list = QListWidget()
        self._keep_list.setMaximumHeight(56)
        self._keep_list.setSelectionMode(QListWidget.ExtendedSelection)
        self._keep_list.setToolTip(keep_label.toolTip())
        keep_layout.addWidget(self._keep_list, stretch=1)
        self._keep_add_btn = QPushButton("Add Keep Folder...")
        self._keep_add_btn.clicked.connect(self._on_add_keep_folder)
        self._keep_remove_btn = QPushButton("Remove Keep Folder")
        self._keep_remove_btn.clicked.connect(self._on_remove_keep_folder)
        keep_layout.addWidget(self._keep_add_btn)
        keep_layout.addWidget(self._keep_remove_btn)
        layout.addWidget(keep_row)

        # 2. Options row: mode radios + checkboxes.
        options = QWidget()
        options_layout = QHBoxLayout(options)
        self._mode_group = QButtonGroup(self)
        self._mode_exact = QRadioButton("Exact name")
        self._mode_similar = QRadioButton("Similar name")
        self._mode_content = QRadioButton("Content only (any name)")
        self._mode_group.addButton(self._mode_exact)
        self._mode_group.addButton(self._mode_similar)
        self._mode_group.addButton(self._mode_content)
        self._mode_exact.setChecked(True)
        options_layout.addWidget(self._mode_exact)
        options_layout.addWidget(self._mode_similar)
        options_layout.addWidget(self._mode_content)
        options_layout.addStretch()
        self._case_sensitive = QCheckBox("Case sensitive")
        self._include_empty = QCheckBox("Include empty files")
        self._skip_hidden = QCheckBox("Skip hidden && app-data folders")
        self._skip_hidden.setChecked(True)
        self._skip_hidden.setToolTip(
            "Do not look inside hidden folders (names starting with '.', such as "
            ".cache, .config, .var, .mozilla) or app/package folders (snap, "
            "node_modules, __pycache__, site-packages, AppData). Duplicates there "
            "usually belong to installed programs, and removing them can break "
            "those programs. Folders you add yourself are always scanned."
        )
        self._protect_projects = QCheckBox("Skip && protect project folders")
        self._protect_projects.setChecked(True)
        self._protect_projects.setToolTip(
            "Do not look inside project folders or unpacked apps (any folder that "
            "contains .git, .hg, .svn, package.json, pyproject.toml, Cargo.toml or "
            "CMakeLists.txt, or is a Firefox profile) and never trash files in them. Identical files in "
            "different projects (LICENSE, __init__.py, icons...) are usually "
            "needed by each one. A folder you add yourself is still scanned, "
            "but nested projects inside it are not. Database files (.sqlite, "
            ".db, -wal, -shm) are always protected."
        )
        self._protect_projects.toggled.connect(lambda _checked: self._refresh_protection())
        self._include_empty.setToolTip(
            "Empty (0-byte) files all look identical, but are often placeholders a "
            "program needs (.gitkeep, __init__.py, lock files). They are never "
            "auto-selected, and the Trash confirmation warns if you include any. "
            "This box always starts unticked; it is not remembered between runs."
        )
        options_layout.addWidget(self._case_sensitive)
        options_layout.addWidget(self._include_empty)
        options_layout.addWidget(self._skip_hidden)
        options_layout.addWidget(self._protect_projects)
        self._show_thumbs = QCheckBox("Thumbnails")
        self._show_thumbs.setChecked(True)
        self._show_thumbs.setToolTip(
            "Show a small preview next to image files so you can compare copies "
            "at a glance. Loaded in the background for the rows you can see."
        )
        self._show_thumbs.toggled.connect(lambda _c: self._on_thumbs_toggled())
        options_layout.addWidget(self._show_thumbs)
        self._show_preview = QCheckBox("Preview panel")
        self._show_preview.setChecked(True)
        self._show_preview.setToolTip(
            "Show a larger picture and the details (type, size, dates, location) of "
            "the file selected in the list, on the right."
        )
        self._show_preview.toggled.connect(self._on_preview_toggled)
        options_layout.addWidget(self._show_preview)
        self._autoplay = QCheckBox("Autoplay")
        self._autoplay.setChecked(True)
        self._autoplay.setToolTip(
            "Start playing music and video as soon as you select the file. "
            "Off = it waits for you to press play."
        )
        self._autoplay.toggled.connect(lambda c: setattr(self._preview, "autoplay", c))
        options_layout.addWidget(self._autoplay)
        layout.addWidget(options)

        # 3. Action row: Scan / Cancel / status text.
        action = QWidget()
        action_layout = QHBoxLayout(action)
        self._scan_btn = QPushButton("Scan")
        self._scan_btn.clicked.connect(lambda: self._on_scan())
        self._verify_btn = QPushButton("Verify by content")
        self._verify_btn.setToolTip(
            "A scan only finds candidates (same name or size). This reads the file "
            "contents and keeps only groups that are truly identical."
        )
        self._verify_btn.setEnabled(False)
        self._verify_btn.clicked.connect(lambda: self._on_verify())
        self._export_btn = QPushButton("Export CSV...")
        self._export_btn.setEnabled(False)
        self._export_btn.clicked.connect(self._on_export)
        self._trash_btn = QPushButton("Move selected to Trash...")
        self._trash_btn.setEnabled(False)
        self._trash_btn.clicked.connect(self._on_trash)
        self._undo_btn = QPushButton("Undo last Trash")
        self._undo_btn.setToolTip(
            "Put the files of the most recent 'Move to Trash' run back where they "
            "came from. Nothing is overwritten, and files you already emptied from "
            "the Trash cannot be restored."
        )
        self._undo_btn.setEnabled(False)
        self._undo_btn.clicked.connect(self._on_undo)
        self._select_btn = QPushButton("Select...")
        self._select_btn.setMenu(self._make_select_menu())
        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setEnabled(False)
        self._cancel_btn.clicked.connect(self._on_cancel)
        self._status_label = QLabel("Ready")
        self._status_label.setMinimumWidth(120)
        action_layout.addWidget(self._scan_btn)
        action_layout.addWidget(self._verify_btn)
        action_layout.addWidget(self._export_btn)
        action_layout.addWidget(self._trash_btn)
        action_layout.addWidget(self._select_btn)
        action_layout.addWidget(self._undo_btn)
        action_layout.addWidget(self._cancel_btn)
        action_layout.addStretch()
        action_layout.addWidget(self._status_label)
        layout.addWidget(action)

        # 3b. Usage trace / safe list row.
        trace_row = QWidget()
        trace_layout = QHBoxLayout(trace_row)
        self._trace_btn = QPushButton("Trace usage...")
        self._trace_btn.setToolTip(
            "Look for evidence that something depends on the ticked files (or the "
            "clicked file / group): programs that have them open, symlinks, system "
            "packages, git, and files that mention their name. Shows what was found "
            "and offers to add those files to the safe list."
        )
        self._trace_btn.setEnabled(False)
        self._trace_btn.clicked.connect(self._on_trace)
        self._safe_delete_btn = QPushButton("Safe delete...")
        self._safe_delete_btn.setToolTip(
            "Trace the TICKED files first (after Verify by content), add everything with evidence of use "
            "(certain or possible) to the safe list so it is kept, then offer to "
            "move only the rest to the Trash."
        )
        self._safe_delete_btn.setEnabled(False)
        self._safe_delete_btn.clicked.connect(self._on_safe_delete)
        self._safe_add_btn = QPushButton("Add to safe list")
        self._safe_add_btn.setToolTip(
            "Protect the highlighted files (or every file of a highlighted group) "
            "so they can never be trashed. No ticking or tracing needed: click a "
            "row, or Ctrl/Shift-click several."
        )
        self._safe_add_btn.setEnabled(False)
        self._safe_add_btn.clicked.connect(self._on_add_highlighted_to_safe)
        self._safe_list_btn = QPushButton("Safe list (0)...")
        self._safe_list_btn.setToolTip(
            "Files and folders protected after a trace. View them or remove entries."
        )
        self._safe_list_btn.clicked.connect(self._on_safe_list)
        self._damaged_btn = QPushButton("Find damaged copies...")
        self._damaged_btn.setToolTip(
            "Look in the scan folders for images that cannot be opened but have a "
            "readable file of the same name and a similar size. You review the "
            "list (with thumbnails of the readable twin) and decide what to remove."
        )
        self._damaged_btn.setEnabled(False)
        self._damaged_btn.clicked.connect(self._on_find_damaged)
        self._music_btn = QPushButton("Find music duplicates...")
        self._music_btn.setToolTip(
            "Find the same music in different files: identical audio with different "
            "tags or names, and the same tune in a different encoding (a 128 kbps MP3 "
            "and a FLAC of one track). Needs the optional audio packages "
            "(pip install -r requirements-audio.txt). The first search fingerprints "
            "every track (a big library takes several minutes); results are cached."
        )
        self._music_btn.setEnabled(False)
        self._music_btn.clicked.connect(self._on_find_music)
        self._music_sens = QComboBox()
        self._music_sens.addItems(["Strict", "Normal", "Loose"])
        self._music_sens.setCurrentText("Normal")
        self._music_sens.setToolTip(
            "How alike two tracks must sound. Strict = nearly identical sound only. "
            "Normal = the same recording in another encoding. Loose = also close "
            "versions (e.g. slightly different edits); expect some false matches."
        )
        self._images_btn = QPushButton("Find similar pictures...")
        self._images_btn.setToolTip(
            "Find the same picture saved more than once: resized, re-saved or "
            "recompressed copies that a byte-for-byte check cannot see. Matches are "
            "by look, so you review them with thumbnails. Needs numpy "
            "(pip install -r requirements-images.txt). Results are cached."
        )
        self._images_btn.setEnabled(False)
        self._images_btn.clicked.connect(self._on_find_images)
        self._images_sens = QComboBox()
        self._images_sens.addItems(["Strict", "Normal", "Loose"])
        self._images_sens.setCurrentText("Normal")
        self._images_sens.setToolTip(
            "How alike two pictures must look. Strict = nearly identical (recompressed "
            "or resized copies). Normal = also small edits. Loose = more edits; "
            "expect some false matches."
        )
        self._videos_btn = QPushButton("Find similar videos...")
        self._videos_btn.setToolTip(
            "Find the same video saved more than once: re-encoded, resized, recompressed or "
            "watermarked copies that a byte-for-byte check cannot see. A few frames of each "
            "video are compared, so it is quick; matches are by look, so you review them "
            "(and can play them side by side). Whole-file copies only, not clips cut from a "
            "longer video. Needs av and numpy (pip install -r requirements-video.txt). "
            "Results are cached."
        )
        self._videos_btn.setEnabled(False)
        self._videos_btn.clicked.connect(self._on_find_videos)
        self._videos_sens = QComboBox()
        self._videos_sens.addItems(["Strict", "Normal", "Loose"])
        self._videos_sens.setCurrentText("Normal")
        self._videos_sens.setToolTip(
            "How alike two videos must look. Strict = nearly identical (same quality). "
            "Normal = re-encoded, resized, watermarked copies. Loose = heavier edits; "
            "expect some false matches."
        )
        self._models_btn = QPushButton("Find similar 3D models...")
        self._models_btn.setToolTip(
            "Find the same 3D model (STL) saved more than once: re-exported, repaired, moved, "
            "rotated or lightly edited copies that a byte-for-byte check cannot see. Models "
            "are compared by shape; mirror images (left/right parts) are told apart from "
            "copies. The review window re-groups live as you move its 'alike' slider. "
            "Needs numpy (pip install -r requirements-images.txt). Results are cached."
        )
        self._models_btn.setEnabled(False)
        self._models_btn.clicked.connect(self._on_find_models)
        self._safe_whole_folders = QCheckBox("Safe-list whole folders for 'possibly used' files")
        self._safe_whole_folders.setChecked(True)
        self._safe_whole_folders.setToolTip(
            "When a file is only POSSIBLY used (its name is mentioned somewhere), "
            "protect its whole folder, since its look-alike neighbours are almost "
            "always needed by the same program. Certain evidence (open file, "
            "symlink, package, git) always protects just the file."
        )
        trace_layout.addWidget(self._trace_btn)
        trace_layout.addWidget(self._safe_delete_btn)
        trace_layout.addWidget(self._safe_add_btn)
        trace_layout.addWidget(self._safe_list_btn)
        trace_layout.addWidget(self._damaged_btn)
        trace_layout.addWidget(self._music_btn)
        trace_layout.addWidget(self._music_sens)
        trace_layout.addWidget(self._images_btn)
        trace_layout.addWidget(self._images_sens)
        trace_layout.addWidget(self._videos_btn)
        trace_layout.addWidget(self._videos_sens)
        trace_layout.addWidget(self._models_btn)
        trace_layout.addWidget(self._safe_whole_folders)
        trace_layout.addStretch()
        layout.addWidget(trace_row)

        # 4. Results tree.
        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(["Name", "Size", "Folder", "Modified"])
        header = self._tree.header()
        # Columns are draggable (drag a divider; double-click it to fit the contents)
        # and the widths are remembered between runs.
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(True)
        header.setMinimumSectionSize(40)
        for col, width in enumerate(DEFAULT_COLUMN_WIDTHS):
            self._tree.setColumnWidth(col, width)
        # Folder paths are the longest text, so Folder is the last column: it takes
        # all the room that is left and shows more of the path as the window or
        # the column grows (a narrow column cuts the middle of the path, not the end).
        header.moveSection(header.visualIndex(2), 3)
        # Long folder names differ at the END ("... (2009)" vs "... (2009) - Copy"),
        # so cut the middle of a long path, never its tail.
        self._tree.setTextElideMode(Qt.ElideMiddle)
        self._tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._on_tree_context_menu)
        self._tree.itemDoubleClicked.connect(self._on_tree_item_double_clicked)
        self._tree.itemChanged.connect(self._on_tree_item_changed)
        self._tree.setSelectionMode(QTreeWidget.ExtendedSelection)
        self._tree.itemSelectionChanged.connect(self._refresh_trace_buttons)
        self._preview = PreviewPanel()
        self._splitter = QSplitter(Qt.Horizontal)
        self._splitter.addWidget(self._tree)
        self._splitter.addWidget(self._preview)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setStretchFactor(0, 1)
        self._splitter.setStretchFactor(1, 0)
        self._splitter.setSizes([780, 320])
        self._tree.currentItemChanged.connect(self._on_current_item_changed)
        self._preview.model_cached.connect(lambda _p: self._schedule_thumbnails())
        layout.addWidget(self._splitter, stretch=1)
        self._tree.verticalScrollBar().valueChanged.connect(lambda _v: self._schedule_thumbnails())
        self._tree.expanded.connect(lambda _i: self._schedule_thumbnails())
        self._tree.collapsed.connect(lambda _i: self._schedule_thumbnails())

        # 5. Progress bar (hidden until needed).
        self._progress = QProgressBar()
        self._progress.setMaximum(0)
        self._progress.hide()
        layout.addWidget(self._progress)

        # 6. Status bar.
        self._status_bar = self.statusBar()
        self._status_bar.showMessage("No results yet - add a folder and click Scan")

    def _on_add_folder(self) -> None:
        """Add a folder to the list via a folder picker."""
        folder = self._choose_folder("Select Folder to Scan")
        if folder:
            self._folder_list.addItem(folder)

    def _choose_folder(self, title: str) -> str:
        """Folder picker with shortcuts to mounted network shares and drives in its sidebar."""
        dialog = QFileDialog(self, title)
        dialog.setFileMode(QFileDialog.Directory)
        dialog.setOption(QFileDialog.ShowDirsOnly, True)
        known = {u.toLocalFile() for u in dialog.sidebarUrls()}
        dialog.setSidebarUrls(dialog.sidebarUrls() + [
            QUrl.fromLocalFile(p) for p in netfolders.shortcut_paths() if p not in known])
        if dialog.exec() == QDialog.Accepted and dialog.selectedFiles():
            return dialog.selectedFiles()[0]
        return ""

    def _on_add_network_folder(self) -> None:
        """Add a network folder from the address a file manager shows (smb://host/share/folder)."""
        text, ok = QInputDialog.getText(
            self, "Add network folder",
            "Address of the folder on the network share, as shown in your file manager:\n"
            "for example  smb://nas.local/share/Folder   (no password is needed or stored here)",
        )
        if not ok or not text.strip():
            return
        path, message = netfolders.resolve_location(text)
        if path is None and "not mounted" in message:
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                mounted = netfolders.try_mount(text)
            finally:
                QApplication.restoreOverrideCursor()
            if mounted:
                path, message = netfolders.resolve_location(text)
        if path is None:
            QMessageBox.information(self, "Add network folder", message)
            return
        existing = [self._folder_list.item(i).text() for i in range(self._folder_list.count())]
        if path not in existing:
            self._folder_list.addItem(path)
            self._refresh_trace_buttons()

    def _on_add_keep_folder(self) -> None:
        """Add a protected "keep" folder via a folder picker."""
        folder = self._choose_folder("Select Folder to Keep")
        if folder and folder not in self._keep_folders():
            self._keep_list.addItem(folder)
            self._refresh_protection()

    def _on_remove_keep_folder(self) -> None:
        """Remove the selected keep folders."""
        for item in self._keep_list.selectedItems():
            self._keep_list.takeItem(self._keep_list.row(item))
        self._refresh_protection()

    def _keep_folders(self) -> list[str]:
        return [self._keep_list.item(i).text() for i in range(self._keep_list.count())]

    def _build_protection(self, roots=None) -> cleanup.Protection:
        """Protection rules from the current keep folders / project option.

        The roots are the ones of the scan that produced the results, so editing
        the folder list afterwards cannot weaken the protection.
        """
        return cleanup.Protection(
            keep_dirs=self._keep_folders(),
            roots=self._scan_roots if roots is None else roots,
            protect_projects=self._protect_projects.isChecked(),
            safe_files=self._safe_files,
            safe_dirs=self._safe_dirs,
        )

    def _refresh_protection(self) -> None:
        """Redraw the results after the protection rules changed."""
        if not self._groups or self._is_busy():
            return
        self._populate(self._groups, verified=self._verified,
                       checked=self._selected_paths())
        self._update_trash_ui()

    def _on_remove_folder(self) -> None:
        """Remove the currently selected folders from the list."""
        for item in self._folder_list.selectedItems():
            self._folder_list.takeItem(self._folder_list.row(item))

    def _on_scan(self) -> None:
        """Start a real scan in a worker thread."""
        if self._folder_list.count() == 0:
            QMessageBox.warning(self, "No folders", "Add at least one folder")
            return

        for i in range(self._folder_list.count()):
            folder = self._folder_list.item(i).text()
            if not os.path.isdir(folder):
                QMessageBox.warning(
                    self, "Folder missing", f"Folder no longer exists: {folder}"
                )
                return

        roots = [
            self._folder_list.item(i).text()
            for i in range(self._folder_list.count())
        ]
        home = os.path.realpath(os.path.expanduser("~"))
        broad = []
        for r in roots:
            rp = os.path.realpath(r)
            if home == rp or home.startswith(rp.rstrip(os.sep) + os.sep):
                broad.append(r)
        if broad:
            reply = QMessageBox.question(
                self,
                "Scan a very large area?",
                "You are about to scan your whole home folder (or the whole disk):\n\n"
                + "\n".join(broad)
                + "\n\nThat includes documents, projects and settings. Duplicates "
                "there are often needed by the program or project they belong to. "
                "Consider scanning specific folders (Pictures, Downloads, ...) and "
                "adding your master copies as Keep folders.\n\nScan anyway?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        if self._mode_similar.isChecked():
            mode = "similar"
        elif self._mode_content.isChecked():
            mode = "content"
        else:
            mode = "exact"
        case_sensitive = self._case_sensitive.isChecked()
        include_empty = self._include_empty.isChecked()
        skip_hidden = self._skip_hidden.isChecked()
        skip_projects = self._protect_projects.isChecked()

        self._scan_roots = list(roots)
        self._groups = []
        self._verify_done = False
        self._verified = False
        self._cancel_requested = False
        self._set_scanning_ui(True)
        self._status_label.setText("Scanning... 0 files")
        self._scan_done = False

        self._thread = QThread(self)
        self._worker = ScanWorker(
            roots, mode, case_sensitive, include_empty, skip_hidden, skip_projects
        )
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._thread.start()

    def _on_cancel(self) -> None:
        """Request the running scan, verification or trash operation to stop."""
        self._cancel_requested = True
        if self._worker is not None:
            self._worker.cancel()
        if self._hash_worker is not None:
            self._hash_worker.cancel()
        if self._trash_worker is not None:
            self._trash_worker.cancel()
        if self._trace_worker is not None:
            self._trace_worker.cancel()
        if self._damaged_worker is not None:
            self._damaged_worker.cancel()
        if self._music_worker is not None:
            self._music_worker.cancel()
        if self._images_worker is not None:
            self._images_worker.cancel()
        if self._videos_worker is not None:
            self._videos_worker.cancel()
        if self._models_worker is not None:
            self._models_worker.cancel()

    def _on_progress(self, files_found: int, current_dir: str) -> None:
        """Update the status label from the worker's progress signal."""
        self._status_label.setText(f"Scanning... {files_found} files")

    def _on_finished(self, groups: list, total_files: int, skipped: int) -> None:
        """Handle a finished scan: re-enable the UI, populate the tree."""
        self._groups = groups
        self._cleanup_scan()
        self._populate(groups)
        if self._cancel_requested:
            label = f"Scan cancelled: {total_files} files scanned (partial results)"
        else:
            label = f"Scanned {total_files} files ({skipped} skipped) - candidates only"
        self._verify_btn.setEnabled(len(groups) >= 1)
        self._update_trash_ui()
        self._status_label.setText(label)

    def _on_failed(self, message: str) -> None:
        """Handle a failed scan: re-enable the UI and show the error."""
        self._groups = []
        self._cleanup_scan()
        QMessageBox.critical(self, "Scan failed", message)

    def _on_verify(self) -> None:
        """Start a content verification of the currently shown groups."""
        if len(self._groups) < 1:
            return

        self._verify_done = False
        self._verified = False
        self._cancel_requested = False
        self._set_scanning_ui(True)
        total = sum(len(g["files"]) for g in self._groups)
        self._progress.setMaximum(total)
        self._progress.setValue(0)
        self._status_label.setText(f"Verifying... 0/{total} files")

        self._hash_thread = QThread(self)
        self._hash_worker = HashWorker(self._groups)
        self._hash_worker.moveToThread(self._hash_thread)
        self._hash_thread.started.connect(self._hash_worker.run)
        self._hash_worker.progress.connect(self._on_verify_progress)
        self._hash_worker.finished.connect(self._on_verify_finished)
        self._hash_worker.failed.connect(self._on_verify_failed)
        self._hash_thread.start()

    def _on_verify_progress(self, done: int, total: int, path: str) -> None:
        """Update the progress bar and status label from the hash worker."""
        self._progress.setMaximum(total)
        self._progress.setValue(done)
        self._status_label.setText(f"Verifying... {done}/{total} files")

    def _on_verify_finished(self, groups: list, stats: dict, cancelled: bool) -> None:
        """Handle a finished verification: re-enable the UI and update the tree."""
        self._cleanup_hash()
        if cancelled:
            self._verified = False
            self._verify_btn.setEnabled(len(self._groups) >= 1)
            self._export_btn.setEnabled(len(self._groups) > 0)
            self._update_trash_ui()
            self._status_label.setText("Verification cancelled")
            return
        candidates = len(self._groups)
        self._populate(groups, verified=True)
        self._groups = groups
        self._verified = True
        label = (
            f"Verified: {len(groups)} of {candidates} candidate groups are identical "
            f"({stats['full_hashed']} files hashed, {stats['errors']} errors, "
            f"{stats['backend']})"
        )
        self._verify_btn.setEnabled(False)
        self._export_btn.setEnabled(len(self._groups) > 0)
        self._update_trash_ui()
        self._status_label.setText(label)

    def _on_verify_failed(self, message: str) -> None:
        """Handle a failed verification: re-enable the UI and show the error."""
        self._cleanup_hash()
        self._verified = False
        self._verify_btn.setEnabled(len(self._groups) >= 1)
        self._export_btn.setEnabled(len(self._groups) > 0)
        self._update_trash_ui()
        QMessageBox.critical(self, "Verification failed", message)

    def _retire_thread(self, thread: QThread, worker) -> None:
        """Ask a worker thread to stop and release it only once it has finished.

        Dropping the last Python reference (or calling deleteLater) while the
        thread is still winding down destroys it mid-run and aborts the program
        ("QThread: Destroyed while thread is still running"). So the pair is
        kept here until the thread reports finished, then released.
        """
        self._retired.append((thread, worker))
        thread.finished.connect(self._reap_threads)
        thread.quit()

    def _reap_threads(self) -> None:
        """Release every retired thread that has really finished."""
        alive = []
        for thread, worker in self._retired:
            if thread.isFinished():
                thread.deleteLater()  # a thread is parented to the window
                # worker: last reference dropped here, on the main thread,
                # after its own thread has stopped, so it is safe to destroy.
            else:
                alive.append((thread, worker))
        self._retired = alive

    def _cleanup_hash(self) -> None:
        """Tear down the hash worker thread after a finished/failed verification."""
        self._verify_done = True
        self._set_scanning_ui(False)
        thread = self._hash_thread
        worker = self._hash_worker
        self._hash_thread = None
        self._hash_worker = None
        if thread is not None:
            self._retire_thread(thread, worker)

    def _cleanup_scan(self) -> None:
        """Tear down the worker thread after a finished/failed scan."""
        self._scan_done = True
        self._set_scanning_ui(False)
        thread = self._thread
        worker = self._worker
        self._thread = None
        self._worker = None
        if thread is not None:
            self._retire_thread(thread, worker)

    def _set_scanning_ui(self, scanning: bool) -> None:
        """Disable/enable the scan-related widgets and the progress bar."""
        self._scan_btn.setEnabled(not scanning)
        self._add_btn.setEnabled(not scanning)
        self._net_btn.setEnabled(not scanning)
        self._remove_btn.setEnabled(not scanning)
        self._mode_exact.setEnabled(not scanning)
        self._mode_similar.setEnabled(not scanning)
        self._mode_content.setEnabled(not scanning)
        self._case_sensitive.setEnabled(not scanning)
        self._include_empty.setEnabled(not scanning)
        self._skip_hidden.setEnabled(not scanning)
        self._verify_btn.setEnabled(False)
        self._export_btn.setEnabled(not scanning and len(self._groups) > 0)
        self._select_btn.setEnabled(not scanning)
        if scanning:
            self._trash_btn.setEnabled(False)
        self._cancel_btn.setEnabled(scanning)
        if scanning:
            for btn in (self._trace_btn, self._safe_delete_btn, self._safe_add_btn, self._safe_list_btn,
                        self._damaged_btn, self._music_btn, self._images_btn, self._videos_btn,
                        self._models_btn):
                btn.setEnabled(False)
        if scanning:
            self._progress.show()
        else:
            self._progress.hide()
            self._progress.setMaximum(0)
            self._progress.setValue(0)

    def closeEvent(self, event) -> None:
        """Save settings, cancel any running scan or verification and wait for the threads."""
        self._preview.release_media()
        self._save_settings()
        self._bg_queue = []
        self._bg_timer.stop()
        self._bg_pool.clear()
        self._bg_pool.waitForDone(3000)
        self._thumb_pool.clear()
        self._thumb_pool.waitForDone(3000)
        renderer.shutdown()
        for thread_attr, worker_attr in (
            ("_thread", "_worker"),
            ("_hash_thread", "_hash_worker"),
            ("_trash_thread", "_trash_worker"),
            ("_trace_thread", "_trace_worker"),
            ("_damaged_thread", "_damaged_worker"),
            ("_music_thread", "_music_worker"),
            ("_images_thread", "_images_worker"),
            ("_videos_thread", "_videos_worker"),
            ("_models_thread", "_models_worker"),
        ):
            thread = getattr(self, thread_attr)
            worker = getattr(self, worker_attr)
            if thread is not None:
                if worker is not None:
                    worker.cancel()
                thread.quit()
                thread.wait()
                if worker is not None:
                    worker.deleteLater()
                thread.deleteLater()
                setattr(self, thread_attr, None)
                setattr(self, worker_attr, None)
        super().closeEvent(event)

    def _populate(
        self, groups: list[dict], verified: bool = False, checked: set | None = None
    ) -> None:
        """Clear the tree and rebuild it from the given groups.

        verified=False means the groups are only CANDIDATES (same name/size,
        contents not compared); verified=True means their contents were hashed
        and are identical. The tree header, group rows and status bar say which.

        Every file checkbox starts UNCHECKED (S2) unless its full path is in
        `checked` (used by the selection helpers: rebuilding the tree with the
        ticks already set is far faster than ticking attached rows one by one).
        The tree's signals are blocked while building so rebuilding does not
        fire itemChanged.
        """
        state = "verified identical" if verified else "candidate, not verified"
        self._tree.headerItem().setText(
            0, "Name  (verified identical)" if verified else "Name  (candidates - not verified)"
        )
        # Big result sets (hundreds of thousands of rows) froze the window when
        # rows were added and expanded one group at a time. Build every item
        # first, add them in ONE batch with repainting off, expand once at the end.
        self._thumb_items = {}
        self._tree.setIconSize(
            QSize(thumbs.THUMB_SIZE, thumbs.THUMB_SIZE)
            if self._show_thumbs.isChecked() else QSize(16, 16)
        )
        protection = self._build_protection()
        protected_count = 0
        different_name_groups = 0
        self._tree.setUpdatesEnabled(False)
        self._tree.blockSignals(True)
        try:
            # Clearing a big EXPANDED tree is extremely slow (minutes at ~100k
            # rows); collapsing first makes a rebuild ~10x faster.
            self._tree.collapseAll()
            self._tree.clear()
            self._preview.clear()  # signals are blocked, so the old row's preview would linger
            total_files = 0
            wasted = 0
            items: list[QTreeWidgetItem] = []
            for index, g in enumerate(groups):
                files = g["files"]
                n = len(files)
                total_files += n
                if files:
                    wasted += sum(f["size"] for f in files[1:])
                if index >= MAX_DISPLAY_GROUPS:
                    continue  # counted in the totals above, but not drawn
                different_names = len({f["name"] for f in files}) > 1
                if different_names:
                    different_name_groups += 1
                title = (
                    f"{g['title']}  -  {n} files  -  {format_size(g['size'])} each"
                    f"  -  {state}"
                    + ("  -  DIFFERENT NAMES (check before deleting)" if different_names else "")
                )
                item = QTreeWidgetItem([title, "", "", ""])
                for f in files:
                    child = QTreeWidgetItem([
                        f["name"],
                        format_size(f["size"]),
                        f["folder"],
                        format_mtime(f["mtime"]),
                    ])
                    full = os.path.join(f["folder"], f["name"])
                    for col in range(4):
                        child.setToolTip(col, full)  # full path on hover
                    why = protection.reason(full)
                    if why:
                        # Protected: no checkbox, shown in italics, never trashable.
                        protected_count += 1
                        child.setFlags(child.flags() & ~Qt.ItemIsUserCheckable)
                        font = child.font(0)
                        font.setItalic(True)
                        for col in range(4):
                            child.setFont(col, font)
                            child.setToolTip(col, f"{full}\nProtected - cannot be trashed ({why})")
                    else:
                        child.setFlags(child.flags() | Qt.ItemIsUserCheckable)
                        is_checked = bool(checked) and full in checked
                        child.setCheckState(0, Qt.Checked if is_checked else Qt.Unchecked)
                    child.setData(0, Qt.UserRole, f["folder"])
                    self._attach_thumbnail(child, full)
                    item.addChild(child)
                items.append(item)
            self._tree.addTopLevelItems(items)
            for top in items:
                top.setFirstColumnSpanned(True)  # group title uses the full width, never cut off
            self._tree.expandAll()
        finally:
            self._tree.blockSignals(False)
            self._tree.setUpdatesEnabled(True)

        self._schedule_thumbnails()
        self._queue_background_thumbs()
        shown = len(items)
        protected_note = (
            f" - {protected_count} protected (italic, cannot be trashed)"
            if protected_count else ""
        )
        protected_note += (
            f" - {different_name_groups} group(s) have DIFFERENT file names: "
            "programs often load identical files by name, check these"
            if different_name_groups else ""
        )
        cap_note = protected_note + (
            f" - showing the {shown} largest of {len(groups)} groups "
            "(Export CSV has all of them)"
            if len(groups) > shown
            else ""
        )
        if verified:
            self._status_bar.showMessage(
                f"{len(groups)} verified duplicate groups, {total_files} files, "
                f"{format_size(wasted)} wasted{cap_note}"
            )
        else:
            self._status_bar.showMessage(
                f"{len(groups)} candidate groups, {total_files} files - "
                f"NOT verified yet: click 'Verify by content' to confirm{cap_note}"
            )

    # --- trash selection helpers ---

    def _is_busy(self) -> bool:
        """True while a scan, verification or trash operation is running."""
        return (
            self._thread is not None
            or self._hash_thread is not None
            or self._trash_thread is not None
            or self._trace_thread is not None
            or self._damaged_thread is not None
            or self._music_thread is not None
            or self._images_thread is not None
            or self._videos_thread is not None
            or self._models_thread is not None
        )

    def _selected_paths(self) -> set:
        """Return the set of full paths of checked file rows."""
        paths = set()
        for i in range(self._tree.topLevelItemCount()):
            top = self._tree.topLevelItem(i)
            for j in range(top.childCount()):
                child = top.child(j)
                if child.checkState(0) == Qt.Checked:
                    folder = child.data(0, Qt.UserRole)
                    name = child.text(0)
                    if folder and name:
                        paths.add(os.path.join(folder, name))
        return paths

    def _selected_size(self) -> int:
        """Return the total size of the currently checked files."""
        selected = self._selected_paths()
        total = 0
        for g in self._groups:
            for f in g.get("files") or []:
                if os.path.join(f["folder"], f["name"]) in selected:
                    total += f["size"]
        return total

    def _refresh_trash_button(self) -> None:
        """Enable the Trash button only when verified, idle and something is selected."""
        selected = self._selected_paths()
        self._trash_btn.setEnabled(
            self._verified and not self._is_busy() and len(selected) > 0
        )
        self._refresh_undo_button()
        self._refresh_trace_buttons()

    def _refresh_trace_buttons(self) -> None:
        """Enable the trace / safe-delete / safe-list buttons when idle and useful."""
        idle = not self._is_busy()
        self._trace_btn.setEnabled(idle and bool(self._groups))
        self._safe_delete_btn.setEnabled(
            idle and self._verified and len(self._selected_paths()) > 0
        )
        self._safe_add_btn.setEnabled(idle and bool(self._highlighted_paths()))
        self._safe_list_btn.setEnabled(idle)
        self._damaged_btn.setEnabled(idle and self._folder_list.count() > 0)
        self._music_btn.setEnabled(idle and self._folder_list.count() > 0)
        self._images_btn.setEnabled(idle and self._folder_list.count() > 0)
        self._videos_btn.setEnabled(idle and self._folder_list.count() > 0)
        self._models_btn.setEnabled(idle and self._folder_list.count() > 0)
        self._safe_list_btn.setText(
            f"Safe list ({len(self._safe_files) + len(self._safe_dirs)})..."
        )

    # --- usage trace / safe delete / safe list ---

    def _trace_targets(self) -> list[str]:
        """Ticked files, else the clicked file, else every file of the clicked group."""
        selected = sorted(self._selected_paths())
        if selected:
            return selected
        item = self._tree.currentItem()
        if item is None:
            return []
        if item.parent() is None:
            return [
                os.path.join(item.child(i).data(0, Qt.UserRole), item.child(i).text(0))
                for i in range(item.childCount())
            ]
        return [os.path.join(item.data(0, Qt.UserRole), item.text(0))]

    def _on_trace(self) -> None:
        targets = self._trace_targets()
        if not targets:
            QMessageBox.information(
                self, "Trace usage", "Tick some files, or click a file or a group first."
            )
            return
        self._start_trace(targets, safe_delete=False)

    def _on_safe_delete(self) -> None:
        if not self._verified or self._is_busy():
            return
        paths = sorted(self._selected_paths())
        if paths:
            self._start_trace(paths, safe_delete=True)

    def _start_trace(self, paths: list, safe_delete: bool) -> None:
        """Run the usage trace for the given files in a worker thread."""
        if self._is_busy() or not paths:
            return
        self._trace_safe_delete = safe_delete
        self._trace_done = False
        self._set_scanning_ui(True)
        self._progress.setMaximum(len(paths))
        self._progress.setValue(0)
        self._status_label.setText(f"Tracing... 0/{len(paths)} files")
        self._trace_thread = QThread(self)
        self._trace_worker = TraceWorker(paths, self._scan_roots)
        self._trace_worker.moveToThread(self._trace_thread)
        self._trace_thread.started.connect(self._trace_worker.run)
        self._trace_worker.progress.connect(self._on_trace_progress)
        self._trace_worker.finished.connect(self._on_trace_finished)
        self._trace_worker.failed.connect(self._on_trace_failed)
        self._trace_thread.start()

    def _on_trace_progress(self, done: int, total: int, path: str) -> None:
        self._progress.setMaximum(total)
        self._progress.setValue(done)
        self._status_label.setText(f"Tracing... {done}/{total} files")

    def _cleanup_trace(self) -> None:
        """Tear down the trace worker thread and restore the idle UI."""
        self._trace_done = True
        self._set_scanning_ui(False)
        thread = self._trace_thread
        worker = self._trace_worker
        self._trace_thread = None
        self._trace_worker = None
        if thread is not None:
            self._retire_thread(thread, worker)
        self._verify_btn.setEnabled(len(self._groups) >= 1 and not self._verified)
        self._update_trash_ui()

    def _on_trace_failed(self, message: str) -> None:
        self._cleanup_trace()
        QMessageBox.critical(self, "Trace failed", message)

    def _on_trace_finished(self, results, notes, cancelled: bool) -> None:
        safe_delete = self._trace_safe_delete
        self._cleanup_trace()
        if cancelled:
            self._status_label.setText("Trace cancelled")
            return
        if safe_delete:
            self._finish_safe_delete(results, notes)
            return
        dialog = TraceResultsDialog(
            results, notes, self._scan_roots, self._safe_whole_folders.isChecked(), self
        )
        if dialog.exec() == QDialog.Accepted:
            files, folders = dialog.entries()
            self._add_to_safe_list(files, folders)
            self._status_label.setText(
                f"Safe list: {len(self._safe_files)} files, {len(self._safe_dirs)} folders protected"
            )

    def _add_to_safe_list(self, files: set, folders: set) -> None:
        """Protect the given files / folders and redraw the results."""
        self._safe_files |= set(files)
        self._safe_dirs |= set(folders)
        self._save_settings()
        self._refresh_protection()
        self._refresh_trace_buttons()

    def _finish_safe_delete(self, results: dict, notes: list) -> None:
        """Safe-list everything with evidence, then offer to trash the rest."""
        files, folders = tracing.safe_entries(
            results, self._scan_roots, self._safe_whole_folders.isChecked()
        )
        before = self._selected_paths()
        self._add_to_safe_list(files, folders)
        after = self._selected_paths()
        kept = len(before) - len(after)
        note_text = ("\n\nNote: " + "\nNote: ".join(notes)) if notes else ""
        if not after:
            self._status_label.setText(f"Safe delete: all {len(before)} files showed evidence of use")
            QMessageBox.information(
                self,
                "Safe delete",
                f"Traced {len(results)} files. {kept} showed evidence of use (or sit "
                "next to files that do) and were added to the safe list, so nothing "
                "is left to delete." + note_text,
            )
            return
        if kept:
            QMessageBox.information(
                self,
                "Safe delete",
                f"{kept} of {len(before)} selected files showed evidence of use (or "
                "sit next to files that do) and were added to the safe list: they "
                f"stay where they are. {len(after)} files remain selected; you can "
                "review and confirm them next." + note_text,
            )
        self._on_trash()

    # --- damaged copies ---

    def _on_find_damaged(self) -> None:
        """Search the scan folders for unreadable images that have a readable twin."""
        if self._is_busy():
            return
        roots = [self._folder_list.item(i).text() for i in range(self._folder_list.count())]
        if not roots:
            return
        for folder in roots:
            if not os.path.isdir(folder):
                QMessageBox.warning(self, "Folder missing", f"Folder no longer exists: {folder}")
                return
        self._damaged_roots = roots
        self._damaged_done = False
        self._set_scanning_ui(True)
        self._progress.setMaximum(0)  # busy bar until the image count is known
        self._status_label.setText("Looking for damaged copies... scanning folders")
        self._damaged_thread = QThread(self)
        self._damaged_worker = DamagedWorker(
            roots, self._skip_hidden.isChecked(), self._protect_projects.isChecked()
        )
        self._damaged_worker.moveToThread(self._damaged_thread)
        self._damaged_thread.started.connect(self._damaged_worker.run)
        self._damaged_worker.progress.connect(self._on_damaged_progress)
        self._damaged_worker.finished.connect(self._on_damaged_finished)
        self._damaged_worker.failed.connect(self._on_damaged_failed)
        self._damaged_thread.start()

    def _on_damaged_progress(self, done: int, total: int, path: str) -> None:
        self._progress.setMaximum(total)
        self._progress.setValue(done)
        self._status_label.setText(f"Checking images... {done}/{total}")

    def _cleanup_damaged(self) -> None:
        self._damaged_done = True
        self._set_scanning_ui(False)
        thread = self._damaged_thread
        worker = self._damaged_worker
        self._damaged_thread = None
        self._damaged_worker = None
        if thread is not None:
            self._retire_thread(thread, worker)
        self._verify_btn.setEnabled(len(self._groups) >= 1 and not self._verified)
        self._update_trash_ui()

    def _on_damaged_failed(self, message: str) -> None:
        self._cleanup_damaged()
        QMessageBox.critical(self, "Search failed", message)

    def _on_damaged_finished(self, findings: list, cancelled: bool) -> None:
        self._cleanup_damaged()
        if cancelled:
            self._status_label.setText("Search cancelled")
            return
        if not findings:
            self._status_label.setText("No damaged copies with a readable twin found")
            QMessageBox.information(
                self, "Damaged copies",
                "No unreadable images with a readable same-name twin were found.",
            )
            return
        self._status_label.setText(f"{len(findings)} possible damaged copies found")
        dialog = DamagedDialog(findings, self)
        if dialog.exec() == QDialog.Accepted:
            self._trash_damaged(dialog.selected())

    def _trash_damaged(self, findings: list) -> None:
        """Move the chosen damaged files to the Trash (twins stay), after confirming."""
        if not findings:
            return
        groups, selected = [], set()
        for f in findings:
            groups.append({
                "title": os.path.basename(f.path),
                "size": f.size,
                "files": [
                    {"name": os.path.basename(f.path), "size": f.size,
                     "folder": os.path.dirname(f.path), "mtime": f.mtime},
                    {"name": os.path.basename(f.twin_path), "size": f.twin_size,
                     "folder": os.path.dirname(f.twin_path), "mtime": f.twin_mtime},
                ],
            })
            selected.add(f.path)
        self._run_trash_plan(
            groups, selected, self._damaged_roots,
            "Move damaged copies to Trash", "files that cannot be opened",
            "Each has a readable file of the same name that stays where it is. "
            "These files cannot be verified by content, so check the twins first if "
            "you have not.",
            "damaged files",
        )

    def _run_trash_plan(self, groups: list, selected: set, roots: list, title: str,
                        noun: str, warning: str, done_noun: str) -> None:
        """Plan, confirm and run a trash for `selected` files of `groups`.

        Applies the usual protections (keep folders, safe list, at least one
        file of every group stays), asks once, logs for Undo and reports.
        """
        self._preview.release_media()  # never trash a file the player still holds open
        protection = self._build_protection(roots)
        plan, problems = cleanup.plan_trash(groups, selected, protection=protection)
        if problems:
            QMessageBox.warning(self, "Cannot move to Trash", "\n".join(problems[:15]))
            return
        if not plan:
            return
        total = sum(p["size"] for p in plan)
        examples = [p["path"] for p in plan[:8]]
        reply = QMessageBox.question(
            self,
            title,
            f"{len(plan)} {noun} ({format_size(total)}).\n\n"
            + "\n".join(examples)
            + (f"\n... and {len(plan) - 8} more\n" if len(plan) > 8 else "")
            + f"\n\n{warning} They go to the Trash and can be restored with Undo.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            result = cleanup.execute_trash(
                groups, plan, self._trash_fn, protection=protection
            )
        finally:
            QApplication.restoreOverrideCursor()
        log_failed = False
        try:
            cleanup.append_log(self._log_path, result["moved"], result.get("destinations"))
        except OSError:
            log_failed = True
        label = (
            f"Moved {len(result['moved'])} {done_noun} ({format_size(result['bytes_moved'])}) "
            f"to Trash, {len(result['skipped'])} skipped, {len(result['failed'])} failed"
        )
        if log_failed:
            label += " - WARNING: could not write the undo log, Undo is unavailable"
        self._status_label.setText(label)
        self._refresh_undo_button()
        issues = [f"{p}: {r}" for p, r in result["skipped"] + result["failed"]]
        if issues:
            QMessageBox.warning(self, "Some files could not be moved", "\n".join(issues[:10]))

    # --- music duplicates ---

    def _on_find_music(self) -> None:
        """Search the scan folders for duplicate music (identical audio / same tune)."""
        if self._is_busy():
            return
        ok, missing = audio.audio_support()
        if not ok:
            QMessageBox.information(
                self,
                "Audio packages needed",
                "Finding duplicate music needs optional packages that are not installed: "
                + ", ".join(missing)
                + f".\n\nInstall them with:\n\n    {audio.INSTALL_HINT}\n\n"
                "(run it with the same Python environment that starts this app; no "
                "other tools are needed).",
            )
            return
        roots = [self._folder_list.item(i).text() for i in range(self._folder_list.count())]
        if not roots:
            return
        for folder in roots:
            if not os.path.isdir(folder):
                QMessageBox.warning(self, "Folder missing", f"Folder no longer exists: {folder}")
                return
        import music  # needs numpy: only after audio_support() said it is installed

        self._music_roots = roots
        self._music_done = False
        self._set_scanning_ui(True)
        self._progress.setMaximum(0)
        self._status_label.setText("Looking for duplicate music... scanning folders")
        cache_path = os.path.join(os.path.dirname(self._log_path), "audio-cache.sqlite")
        threshold = music.SENSITIVITY[self._music_sens.currentText()]
        self._music_thread = QThread(self)
        self._music_worker = MusicWorker(
            roots, threshold, cache_path, self._skip_hidden.isChecked(),
            self._protect_projects.isChecked(),
        )
        self._music_worker.moveToThread(self._music_thread)
        self._music_thread.started.connect(self._music_worker.run)
        self._music_worker.progress.connect(self._on_music_progress)
        self._music_worker.finished.connect(self._on_music_finished)
        self._music_worker.failed.connect(self._on_music_failed)
        self._music_thread.start()

    def _on_music_progress(self, phase: str, done: int, total: int) -> None:
        self._progress.setMaximum(max(total, 1))
        self._progress.setValue(min(done, max(total, 1)))
        self._status_label.setText(f"{phase}... {done}/{total}")

    def _cleanup_music(self) -> None:
        self._music_done = True
        self._set_scanning_ui(False)
        thread = self._music_thread
        worker = self._music_worker
        self._music_thread = None
        self._music_worker = None
        if thread is not None:
            self._retire_thread(thread, worker)
        self._verify_btn.setEnabled(len(self._groups) >= 1 and not self._verified)
        self._update_trash_ui()

    def _on_music_failed(self, message: str) -> None:
        self._cleanup_music()
        QMessageBox.critical(self, "Music search failed", message)

    def _on_music_finished(self, groups: list, cancelled: bool) -> None:
        self._cleanup_music()
        if cancelled:
            self._status_label.setText("Music search cancelled")
            return
        if not groups:
            self._status_label.setText("No duplicate music found")
            QMessageBox.information(self, "Duplicate music", "No duplicate music was found.")
            return
        self._status_label.setText(f"{len(groups)} groups of duplicate music found")
        dialog = MusicDialog(groups, self)
        if dialog.exec() == QDialog.Accepted:
            selected = dialog.selected_paths()
            self._run_trash_plan(
                dialog.groups, selected, self._music_roots,
                "Move duplicate music to Trash", "music files",
                "At least one copy of every track stays. "
                + ("Some of these match by sound, not by bytes: listen to them first if you "
                   "have not. " if dialog.selected_has_tune_groups() else ""),
                "music files",
            )

    # --- similar pictures ---

    def _on_find_images(self) -> None:
        """Search the scan folders for near-duplicate pictures (same picture, resized/re-saved)."""
        if self._is_busy():
            return
        try:
            import numpy  # noqa: F401  (the comparison needs it; everything else is Qt)
        except Exception:
            QMessageBox.information(
                self,
                "numpy needed",
                "Finding similar pictures needs the optional package numpy, which is not "
                "installed.\n\nInstall it with:\n\n    pip install -r requirements-images.txt\n\n"
                "(run it with the same Python environment that starts this app).",
            )
            return
        roots = [self._folder_list.item(i).text() for i in range(self._folder_list.count())]
        if not roots:
            return
        for folder in roots:
            if not os.path.isdir(folder):
                QMessageBox.warning(self, "Folder missing", f"Folder no longer exists: {folder}")
                return
        import images

        self._images_roots = roots
        self._images_done = False
        self._set_scanning_ui(True)
        self._progress.setMaximum(0)
        self._status_label.setText("Looking for similar pictures... scanning folders")
        cache_path = os.path.join(os.path.dirname(self._log_path), "images-cache.sqlite")
        max_bits = images.SENSITIVITY[self._images_sens.currentText()]
        self._images_thread = QThread(self)
        self._images_worker = ImageWorker(
            roots, max_bits, cache_path, self._skip_hidden.isChecked(),
            self._protect_projects.isChecked(),
        )
        self._images_worker.moveToThread(self._images_thread)
        self._images_thread.started.connect(self._images_worker.run)
        self._images_worker.progress.connect(self._on_music_progress)
        self._images_worker.finished.connect(self._on_images_finished)
        self._images_worker.failed.connect(self._on_images_failed)
        self._images_thread.start()

    def _cleanup_images(self) -> None:
        self._images_done = True
        self._set_scanning_ui(False)
        thread = self._images_thread
        worker = self._images_worker
        self._images_thread = None
        self._images_worker = None
        if thread is not None:
            self._retire_thread(thread, worker)
        self._verify_btn.setEnabled(len(self._groups) >= 1 and not self._verified)
        self._update_trash_ui()

    def _on_images_failed(self, message: str) -> None:
        self._cleanup_images()
        QMessageBox.critical(self, "Picture search failed", message)

    def _on_images_finished(self, groups: list, cancelled: bool) -> None:
        self._cleanup_images()
        if cancelled:
            self._status_label.setText("Picture search cancelled")
            return
        if not groups:
            self._status_label.setText("No similar pictures found")
            QMessageBox.information(self, "Similar pictures", "No similar pictures were found.")
            return
        self._status_label.setText(f"{len(groups)} groups of similar pictures found")
        dialog = ImagesDialog(groups, self)
        if dialog.exec() == QDialog.Accepted:
            selected = dialog.selected_paths()
            self._run_trash_plan(
                dialog.groups, selected, self._images_roots,
                "Move similar pictures to Trash", "pictures",
                "At least one copy of every picture stays. These match by how they look, "
                "not by bytes: compare them first if you have not. ",
                "pictures",
            )

    # --- similar 3D models ---

    def _on_find_models(self) -> None:
        """Search the scan folders for the same 3D model (STL) saved more than once."""
        if self._is_busy():
            return
        try:
            import numpy  # noqa: F401  (the shape comparison needs it; everything else is Qt)
        except Exception:
            QMessageBox.information(
                self,
                "numpy needed",
                "Finding similar 3D models needs the optional package numpy, which is not "
                "installed.\n\nInstall it with:\n\n    pip install -r requirements-images.txt\n\n"
                "(run it with the same Python environment that starts this app).",
            )
            return
        roots = [self._folder_list.item(i).text() for i in range(self._folder_list.count())]
        if not roots:
            return
        for folder in roots:
            if not os.path.isdir(folder):
                QMessageBox.warning(self, "Folder missing", f"Folder no longer exists: {folder}")
                return
        self._models_roots = roots
        self._models_done = False
        self._set_scanning_ui(True)
        self._progress.setMaximum(0)
        self._status_label.setText("Looking for similar 3D models... scanning folders")
        cache_path = os.path.join(os.path.dirname(self._log_path), "models-cache.sqlite")
        self._models_thread = QThread(self)
        self._models_worker = ModelWorker(
            roots, cache_path, self._skip_hidden.isChecked(), self._protect_projects.isChecked(),
        )
        self._models_worker.moveToThread(self._models_thread)
        self._models_thread.started.connect(self._models_worker.run)
        self._models_worker.progress.connect(self._on_music_progress)
        self._models_worker.finished.connect(self._on_models_finished)
        self._models_worker.failed.connect(self._on_models_failed)
        self._models_thread.start()

    def _cleanup_models(self) -> None:
        self._models_done = True
        self._set_scanning_ui(False)
        thread = self._models_thread
        worker = self._models_worker
        self._models_thread = None
        self._models_worker = None
        if thread is not None:
            self._retire_thread(thread, worker)
        self._verify_btn.setEnabled(len(self._groups) >= 1 and not self._verified)
        self._update_trash_ui()

    def _on_models_failed(self, message: str) -> None:
        self._cleanup_models()
        QMessageBox.critical(self, "3D model search failed", message)

    def _on_models_finished(self, result: dict, cancelled: bool) -> None:
        self._cleanup_models()
        if cancelled:
            self._status_label.setText("3D model search cancelled")
            return
        if not result["files"]:
            self._status_label.setText("No 3D models found")
            QMessageBox.information(self, "Similar 3D models", "Fewer than two 3D models (STL) were found.")
            return
        self._status_label.setText(f"{len(result['files'])} 3D models read; review the matches")
        dialog = ModelsDialog(result, self)
        if dialog.exec() == QDialog.Accepted:
            selected = dialog.selected_paths()
            self._run_trash_plan(
                dialog.groups, selected, self._models_roots,
                "Move similar 3D models to Trash", "models",
                "At least one copy of every group stays. These match by shape, not by bytes: "
                "compare them first if you have not. ",
                "models",
            )

    # --- similar videos ---

    def _on_find_videos(self) -> None:
        """Search the scan folders for the same video saved more than once."""
        if self._is_busy():
            return
        try:
            import av  # noqa: F401  (frame sampling needs PyAV and numpy; everything else is Qt)
            import numpy  # noqa: F401
        except Exception:
            QMessageBox.information(
                self,
                "av and numpy needed",
                "Finding similar videos needs the optional packages av (PyAV, which bundles "
                "FFmpeg) and numpy, which are not installed.\n\nInstall them with:\n\n"
                "    pip install -r requirements-video.txt\n\n"
                "(run it with the same Python environment that starts this app).",
            )
            return
        roots = [self._folder_list.item(i).text() for i in range(self._folder_list.count())]
        if not roots:
            return
        for folder in roots:
            if not os.path.isdir(folder):
                QMessageBox.warning(self, "Folder missing", f"Folder no longer exists: {folder}")
                return
        import videos

        self._videos_roots = roots
        self._videos_done = False
        self._set_scanning_ui(True)
        self._progress.setMaximum(0)
        self._status_label.setText("Looking for similar videos... scanning folders")
        cache_path = os.path.join(os.path.dirname(self._log_path), "videos-cache.sqlite")
        max_bits = videos.SENSITIVITY[self._videos_sens.currentText()]
        self._videos_thread = QThread(self)
        self._videos_worker = VideoWorker(
            roots, max_bits, cache_path, self._skip_hidden.isChecked(),
            self._protect_projects.isChecked(),
        )
        self._videos_worker.moveToThread(self._videos_thread)
        self._videos_thread.started.connect(self._videos_worker.run)
        self._videos_worker.progress.connect(self._on_music_progress)
        self._videos_worker.finished.connect(self._on_videos_finished)
        self._videos_worker.failed.connect(self._on_videos_failed)
        self._videos_thread.start()

    def _cleanup_videos(self) -> None:
        self._videos_done = True
        self._set_scanning_ui(False)
        thread = self._videos_thread
        worker = self._videos_worker
        self._videos_thread = None
        self._videos_worker = None
        if thread is not None:
            self._retire_thread(thread, worker)
        self._verify_btn.setEnabled(len(self._groups) >= 1 and not self._verified)
        self._update_trash_ui()

    def _on_videos_failed(self, message: str) -> None:
        self._cleanup_videos()
        QMessageBox.critical(self, "Video search failed", message)

    def _on_videos_finished(self, groups: list, cancelled: bool) -> None:
        self._cleanup_videos()
        if cancelled:
            self._status_label.setText("Video search cancelled")
            return
        if not groups:
            self._status_label.setText("No similar videos found")
            QMessageBox.information(self, "Similar videos", "No similar videos were found.")
            return
        self._status_label.setText(f"{len(groups)} groups of similar videos found")
        dialog = VideosDialog(groups, self)
        if dialog.exec() == QDialog.Accepted:
            selected = dialog.selected_paths()
            self._run_trash_plan(
                dialog.groups, selected, self._videos_roots,
                "Move similar videos to Trash", "videos",
                "At least one copy of every video stays. These match by how they look, "
                "not by bytes: compare them first if you have not. ",
                "videos",
            )

    def _compare_highlighted(self, extra=None) -> None:
        """Open the side-by-side compare view for the highlighted rows (or a group)."""
        compare_paths(self, self._highlighted_paths(extra))

    def _highlighted_paths(self, extra=None) -> list[str]:
        """Paths of the highlighted file rows (a highlighted group row = all its files)."""
        items = list(self._tree.selectedItems())
        if extra is not None and extra not in items:
            items = [extra]
        paths: list[str] = []
        for item in items:
            rows = [item.child(i) for i in range(item.childCount())] if item.parent() is None else [item]
            for row in rows:
                folder = row.data(0, Qt.UserRole)
                if folder:
                    p = os.path.join(folder, row.text(0))
                    if p not in paths:
                        paths.append(p)
        return paths

    def _on_add_highlighted_to_safe(self, extra=None) -> None:
        """Put the highlighted files on the safe list (kept, never trashable)."""
        if self._is_busy():
            return
        paths = self._highlighted_paths(extra if not isinstance(extra, bool) else None)
        if not paths:
            return
        new = [p for p in paths if p not in self._safe_files]
        self._add_to_safe_list(set(paths), set())
        self._status_label.setText(
            f"Safe list: added {len(new)} file(s), {len(self._safe_files)} files, "
            f"{len(self._safe_dirs)} folders protected"
        )

    def _on_safe_list(self) -> None:
        if self._is_busy():
            return
        dialog = SafeListDialog(self._safe_files, self._safe_dirs, self)
        if dialog.exec() == QDialog.Accepted:
            self._safe_files, self._safe_dirs = dialog.result()
            self._save_settings()
            self._refresh_protection()
            self._refresh_trace_buttons()

    def _refresh_undo_button(self) -> None:
        """Enable Undo only when idle and the last Trash run can be restored."""
        entries = cleanup.pending_undo(self._log_path)
        self._undo_btn.setEnabled(bool(entries) and not self._is_busy())
        if entries:
            last = max(e["time"] for e in entries)
            count = sum(1 for e in entries if e["time"] == last)
            self._undo_btn.setText(f"Undo last Trash ({count})")
        else:
            self._undo_btn.setText("Undo last Trash")

    def _on_undo(self) -> None:
        """Restore the files of the most recent Trash run, after confirmation."""
        if self._is_busy():
            return
        entries = cleanup.pending_undo(self._log_path)
        if not entries:
            self._refresh_undo_button()
            return
        last = max(e["time"] for e in entries)
        batch = [e for e in entries if e["time"] == last]
        examples = [e["path"] for e in batch[:10]]
        reply = QMessageBox.question(
            self,
            "Undo last Trash",
            f"Restore {len(batch)} files moved to the Trash on {last[:19]}?\n\n"
            + "\n".join(examples)
            + (f"\n... and {len(batch) - 10} more\n" if len(batch) > 10 else "")
            + "\n\nNothing is overwritten: a file is only restored if its original "
            "location is free.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        result = cleanup.undo_last(self._log_path, entries)
        self._refresh_undo_button()
        self._status_label.setText(
            f"Restored {len(result['restored'])} files, "
            f"{len(result['skipped'])} skipped - scan again to see them in results"
        )
        if result["skipped"]:
            items = [f"{p}: {r}" for p, r in result["skipped"]]
            text = "\n".join(items[:10])
            if len(items) > 10:
                text += f"\n... and {len(items) - 10} more"
            QMessageBox.warning(self, "Some files were not restored", text)

    def _update_trash_ui(self) -> None:
        """Update the Trash button and the status label from the current selection."""
        self._refresh_trash_button()
        if not self._is_busy():
            selected = self._selected_paths()
            self._status_label.setText(
                f"{len(selected)} files selected ({format_size(self._selected_size())})"
            )

    def _on_preview_toggled(self, shown: bool) -> None:
        self._preview.setVisible(shown)
        self._autoplay.setEnabled(shown)
        if shown:
            self._on_current_item_changed(self._tree.currentItem())
        else:
            self._preview.clear()  # a hidden panel must not keep playing

    def _on_current_item_changed(self, current, _previous=None) -> None:
        """Show the newly selected file row in the preview panel."""
        self._last_click = time.monotonic()   # a click pauses the background thumbnails for a moment
        if not self._show_preview.isChecked():
            return  # hidden: do no work and never start playback
        if current is None or current.parent() is None:  # nothing, or a group title row
            self._preview.clear()
            return
        folder = current.data(0, Qt.UserRole)
        if folder and current.text(0):
            self._preview.show_file(os.path.join(folder, current.text(0)))
        else:
            self._preview.clear()

    def _on_tree_item_changed(self, item, column=None) -> None:
        """Update the Trash button and the status label on selection changes."""
        if item is None or item.parent() is None:
            return
        self._update_trash_ui()

    def _make_select_menu(self) -> QMenu:
        """Build the selection menu (fresh instance per use)."""
        menu = QMenu(self)
        keep_oldest = menu.addAction("Select duplicates, keep oldest")
        keep_newest = menu.addAction("Select duplicates, keep newest")
        keep_shortest = menu.addAction("Select duplicates, keep shortest path")
        clear = menu.addAction("Clear selection")
        keep_oldest.triggered.connect(lambda: self._apply_auto_select("oldest"))
        keep_newest.triggered.connect(lambda: self._apply_auto_select("newest"))
        keep_shortest.triggered.connect(lambda: self._apply_auto_select("shortest"))
        clear.triggered.connect(self._clear_selection)
        return menu

    def _apply_auto_select(self, keep: str) -> None:
        """Select the duplicates to remove, keeping exactly one file per group."""
        if self._is_busy():
            return
        self._set_selection(
            cleanup.auto_select(
                self._groups, keep=keep, protection=self._build_protection()
            )
        )

    def _clear_selection(self) -> None:
        """Uncheck every file row."""
        if self._is_busy():
            return
        self._set_selection(set())

    def _set_selection(self, selected) -> None:
        """Set the check state of every file row from a set of full paths.

        Ticking attached rows one at a time is superlinear (about 100 s at
        275,000 rows), so the tree is rebuilt with the ticks already set.
        """
        self._populate(self._groups, verified=self._verified, checked=set(selected))
        self._update_trash_ui()

    def _default_trash_fn(self, path: str) -> bool:
        """Move a file to the system Trash.

        Returns False on failure, otherwise the path the file now has in the
        Trash (so the move can be undone), or True if Qt does not report it.
        """
        f = QFile(path)
        if not f.moveToTrash():
            return False
        return f.fileName() or True

    # --- trash flow ---

    def _on_trash(self) -> None:
        """Build the plan and, if safe, ask for confirmation before trashing."""
        # S1 enforced here too, not only by the button's enabled state.
        if not self._verified or self._is_busy():
            return
        plan, problems = cleanup.plan_trash(
            self._groups, self._selected_paths(), protection=self._build_protection()
        )
        if problems:
            QMessageBox.warning(
                self, "Cannot move to Trash", "\n".join(problems)
            )
            return
        if not plan:
            return
        total = len(plan)
        size = sum(p["size"] for p in plan)
        examples = [p["path"] for p in plan[:10]]
        empties = sum(1 for p in plan if p["size"] == 0)
        empty_warning = (
            f"WARNING: {empties} of these are EMPTY files. Programs often need "
            "empty files (placeholders, markers, locks).\n\n"
            if empties else ""
        )
        renamed = sum(
            1 for p in plan
            if len({f["name"] for f in self._groups[p["group_index"]]["files"]}) > 1
        )
        renamed_warning = (
            f"WARNING: {renamed} of these have a DIFFERENT NAME than another copy in "
            "their group. Programs often load such files by name (app resources, "
            "icons, data files), so removing one can break them.\n\n"
            if renamed else ""
        )
        text = (
            empty_warning
            + renamed_warning
            + f"{total} files ({format_size(size)})\n\n"
            + "\n".join(examples)
            + (f"\n... and {total - 10} more\n" if total > 10 else "")
            + "\nFiles will be moved to the Trash and can be restored from there."
        )
        reply = QMessageBox.question(
            self,
            "Move to Trash",
            text,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply == QMessageBox.Yes:
            self._start_trash(plan)

    def _start_trash(self, plan: list) -> None:
        """Start the trash worker thread for the given plan."""
        # S1 enforced here too: never trash from unverified results or while busy.
        if not self._verified or self._is_busy():
            return
        self._preview.release_media()  # a playing file must not be held open while it is trashed
        self._trash_done = False
        self._set_trashing_ui(True)
        total = len(plan)
        self._progress.setMaximum(total)
        self._progress.setValue(0)
        self._status_label.setText(f"Moving to Trash... 0/{total}")

        self._trash_thread = QThread(self)
        self._trash_worker = TrashWorker(
            self._groups, plan, self._trash_fn, protection=self._build_protection()
        )
        self._trash_worker.moveToThread(self._trash_thread)
        self._trash_thread.started.connect(self._trash_worker.run)
        self._trash_worker.progress.connect(self._on_trash_progress)
        self._trash_worker.finished.connect(self._on_trash_finished)
        self._trash_worker.failed.connect(self._on_trash_failed)
        self._trash_thread.start()

    def _on_trash_progress(self, done: int, total: int, path: str) -> None:
        """Update the progress bar and status label from the trash worker."""
        self._progress.setMaximum(total)
        self._progress.setValue(done)
        self._status_label.setText(f"Moving to Trash... {done}/{total}")

    def _on_trash_finished(self, result: dict) -> None:
        """Handle a finished trash run: update groups, tree, log and status."""
        moved = result.get("moved", [])
        skipped = result.get("skipped", [])
        failed = result.get("failed", [])
        cancelled = result.get("cancelled", False)
        bytes_moved = result.get("bytes_moved", 0)
        self._last_trash_result = result

        moved_set = set(moved)
        new_groups = []
        for g in self._groups:
            files = [
                f for f in g.get("files") or []
                if os.path.join(f["folder"], f["name"]) not in moved_set
            ]
            if len(files) >= 2:
                g2 = dict(g)
                g2["files"] = files
                new_groups.append(g2)
        self._groups = new_groups

        self._cleanup_trash()
        self._populate(new_groups, verified=True)

        log_failed = False
        try:
            cleanup.append_log(self._log_path, moved, result.get("destinations"))
        except OSError:
            log_failed = True

        label = (
            f"Moved {len(moved)} files ({format_size(bytes_moved)}) to Trash, "
            f"{len(skipped)} skipped, {len(failed)} failed"
        )
        if cancelled:
            label += " (cancelled)"
        if log_failed:
            label += " - WARNING: could not write the undo log, Undo is unavailable"
        self._verified = True
        self._refresh_trash_button()
        self._status_label.setText(label)

        if skipped or failed:
            items = [f"{p}: {r}" for p, r in (skipped + failed)]
            text = "\n".join(items[:10])
            if len(items) > 10:
                text += f"\n... and {len(items) - 10} more"
            QMessageBox.warning(self, "Some files could not be moved", text)

    def _on_trash_failed(self, message: str) -> None:
        """Handle a failed trash run: re-enable the UI and show the error."""
        self._cleanup_trash()
        self._status_label.setText("Trash failed")
        QMessageBox.critical(self, "Trash failed", message)

    def _cleanup_trash(self) -> None:
        """Tear down the trash worker thread after a finished/failed run."""
        self._trash_done = True
        self._set_trashing_ui(False)
        thread = self._trash_thread
        worker = self._trash_worker
        self._trash_thread = None
        self._trash_worker = None
        if thread is not None:
            self._retire_thread(thread, worker)

    def _set_trashing_ui(self, trashing: bool) -> None:
        """Disable the rest of the UI while trashing and show the progress bar."""
        self._scan_btn.setEnabled(not trashing)
        self._add_btn.setEnabled(not trashing)
        self._remove_btn.setEnabled(not trashing)
        self._mode_exact.setEnabled(not trashing)
        self._mode_similar.setEnabled(not trashing)
        self._mode_content.setEnabled(not trashing)
        self._case_sensitive.setEnabled(not trashing)
        self._include_empty.setEnabled(not trashing)
        self._skip_hidden.setEnabled(not trashing)
        self._verify_btn.setEnabled(False)
        self._export_btn.setEnabled(not trashing and len(self._groups) > 0)
        self._trash_btn.setEnabled(False)
        self._select_btn.setEnabled(not trashing)
        self._cancel_btn.setEnabled(trashing)
        if trashing:
            for btn in (self._trace_btn, self._safe_delete_btn, self._safe_add_btn, self._safe_list_btn,
                        self._damaged_btn, self._music_btn, self._images_btn, self._videos_btn,
                        self._models_btn):
                btn.setEnabled(False)
        if trashing:
            self._progress.show()
        else:
            self._progress.hide()
            self._progress.setMaximum(0)
            self._progress.setValue(0)

    # --- context menu / double-click actions ---

    def _on_tree_context_menu(self, pos) -> None:
        """Show the context menu for a file row, or the selection menu for a group row."""
        item = self._tree.itemAt(pos)
        if item is None:
            return
        if item.parent() is None:
            # Group row: offer selection actions.
            menu = self._make_select_menu()
            menu.addSeparator()
            menu.addAction("Compare this group side by side...").triggered.connect(
                lambda: self._compare_highlighted(item))
            menu.exec(self._tree.viewport().mapToGlobal(pos))
            return
        menu = QMenu(self)
        open_file_action = menu.addAction("Open file")
        open_folder_action = menu.addAction("Open containing folder")
        copy_path_action = menu.addAction("Copy full path")
        trace_action = menu.addAction("Trace usage of this file")
        safe_action = menu.addAction("Add to safe list")
        compare_action = menu.addAction("Compare highlighted files side by side...")
        chosen = menu.exec(self._tree.viewport().mapToGlobal(pos))
        if chosen == open_file_action:
            self._open_file(item)
        elif chosen == open_folder_action:
            self._open_containing_folder(item)
        elif chosen == copy_path_action:
            self._copy_full_path(item)
        elif chosen == safe_action:
            self._on_add_highlighted_to_safe(item)
        elif chosen == compare_action:
            self._compare_highlighted(item)
        elif chosen == trace_action:
            self._start_trace(
                [os.path.join(item.data(0, Qt.UserRole), item.text(0))], safe_delete=False
            )

    def _on_tree_item_double_clicked(self, item, column) -> None:
        """Double-clicking a file row opens the file in its default application."""
        if item is None or item.parent() is None:
            return
        self._open_file(item)

    # --- thumbnails ---

    def _attach_thumbnail(self, item, path: str) -> None:
        """Give an image row its cached thumbnail, or a placeholder to be filled in."""
        if not self._show_thumbs.isChecked() or not thumbs.has_thumbnail(path):
            return
        cached = self._thumb_cache.get(path)
        self._thumb_items.setdefault(path, []).append(item)
        if cached is False:
            if thumbs.is_image(path):
                self._mark_broken(item)  # could not be decoded
            # a 3D model that cannot be drawn just keeps its plain row
        else:
            item.setIcon(0, QIcon(cached if cached is not None else self._thumb_placeholder))

    def _mark_broken(self, item) -> None:
        """Show that an image cannot be opened, instead of a blank row."""
        item.setIcon(0, QIcon(self._thumb_broken))
        note = "Cannot be opened as an image - it may be damaged"
        existing = item.toolTip(0)
        if note not in existing:
            item.setToolTip(0, f"{existing}\n{note}" if existing else note)

    def _on_thumbs_toggled(self) -> None:
        if self._groups and not self._is_busy():
            self._populate(self._groups, verified=self._verified,
                           checked=self._selected_paths())
        else:
            self._tree.setIconSize(
                QSize(thumbs.THUMB_SIZE, thumbs.THUMB_SIZE)
                if self._show_thumbs.isChecked() else QSize(16, 16)
            )

    def _schedule_thumbnails(self) -> None:
        self._thumb_timer.start(60)  # debounce scrolling

    def _request_visible_thumbnails(self) -> None:
        """Queue thumbnail loading for the image rows on screen (plus half a screen)."""
        if not self._show_thumbs.isChecked():
            return
        tree = self._tree
        limit = tree.viewport().rect().bottom() + tree.viewport().height() // 2
        item = tree.itemAt(0, 0)
        steps = 0
        wanted: set = set()
        while item is not None and steps < 400:
            if tree.visualItemRect(item).top() > limit:
                break
            if item.parent() is not None:
                path = os.path.join(item.data(0, Qt.UserRole) or "", item.text(0))
                wanted.add(path)
                if (
                    path in self._thumb_items
                    and path not in self._thumb_cache
                    and path not in self._thumb_pending
                ):
                    self._thumb_pending.add(path)
                    self._thumb_pool.start(thumbs.ThumbTask(
                        path, self._thumb_emitter, wanted=lambda p: p in self._thumb_wanted))
            item = tree.itemBelow(item)
            steps += 1
        self._thumb_wanted = wanted

    def _queue_background_thumbs(self) -> None:
        """After the list is drawn: queue the 3D models that live on a network share."""
        self._bg_queue = []
        if not self._show_thumbs.isChecked():
            return
        for i in range(self._tree.topLevelItemCount()):
            top = self._tree.topLevelItem(i)
            for j in range(top.childCount()):
                child = top.child(j)
                path = os.path.join(child.data(0, Qt.UserRole) or "", child.text(0))
                if (meshpreview.is_model(path) and netfolders.is_network_path(path)
                        and path not in self._thumb_cache and path not in self._bg_queue):
                    self._bg_queue.append(path)

    def _background_tick(self) -> None:
        """Start the next background thumbnail when nothing else is going on."""
        if (not self._bg_queue or self._bg_current is not None or self._is_busy()
                or time.monotonic() - self._last_click < BACKGROUND_IDLE_SECONDS
                or not self._show_thumbs.isChecked()):
            return
        path = self._bg_queue.pop(0)
        if path in self._thumb_cache or path not in self._thumb_items:
            return
        self._bg_current = path
        self._bg_pool.start(thumbs.ThumbTask(path, self._thumb_emitter, background=True))

    def _on_thumb_deferred(self, path: str) -> None:
        """A big model on a network share: show a 3D tile now; its picture appears after it is selected."""
        self._thumb_pending.discard(path)
        for item in self._thumb_items.get(path, ()):
            try:
                if item.icon(0).isNull():
                    item.setIcon(0, QIcon(self._thumb_deferred))
                    item.setToolTip(0, f"{item.toolTip(0)}\nLarge file on the network: its thumbnail "
                                       "appears once you select it" if "thumbnail appears" not in item.toolTip(0)
                                    else item.toolTip(0))
            except RuntimeError:
                pass  # the row was deleted by a redraw

    def _on_thumb_ready(self, path: str, image) -> None:
        self._thumb_pending.discard(path)
        if path == self._bg_current:
            self._bg_current = None
        self._thumbs_loaded += 1
        if image.isNull():
            self._thumb_cache[path] = False
            icon = None
            if not thumbs.is_image(path):
                return  # a model we cannot draw is not "damaged"; leave the row as it is
        else:
            pixmap = QPixmap.fromImage(image)
            self._thumb_cache[path] = pixmap
            icon = QIcon(pixmap)
        while len(self._thumb_cache) > 800:
            self._thumb_cache.popitem(last=False)
        for item in self._thumb_items.get(path, ()):
            try:
                if icon is None:
                    self._mark_broken(item)
                else:
                    item.setIcon(0, icon)
            except RuntimeError:
                pass  # the row was deleted by a redraw

    def _open_file(self, item) -> None:
        """Open the file of the given row in the default app, to inspect it.

        Programs and scripts are never launched (a double-click must not run
        anything): their folder is shown instead. If there is no default app for
        the file type, the folder is shown as well.
        """
        folder = item.data(0, Qt.UserRole)
        name = item.text(0)
        if not folder or not name:
            return
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            self._status_bar.showMessage(f"File no longer exists: {path}", 8000)
            return
        if looks_like_program(path):
            self._status_bar.showMessage(
                "Program or script not opened (showing its folder instead)", 8000
            )
            self._open_containing_folder(item)
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            self._status_bar.showMessage(
                "No default application for this file (showing its folder instead)", 8000
            )
            self._open_containing_folder(item)

    def _open_containing_folder(self, item) -> None:
        """Open the folder containing the given file-row item."""
        folder = item.data(0, Qt.UserRole)
        if folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _copy_full_path(self, item) -> None:
        """Copy the full path of the given file-row item to the clipboard."""
        folder = item.data(0, Qt.UserRole)
        name = item.text(0)
        if folder and name:
            QApplication.clipboard().setText(os.path.join(folder, name))

    # --- CSV export ---

    def _on_export(self) -> None:
        """Ask the user where to save the CSV, then export to the chosen path."""
        folder = self._last_export_folder or os.path.expanduser("~")
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export CSV",
            os.path.join(folder, "duplicates.csv"),
            "CSV files (*.csv)",
        )
        if path:
            self._export_to(path)

    def _export_to(self, path: str) -> None:
        """Export the current groups to path and report the result."""
        try:
            n = export.export_csv(self._groups, path)
        except OSError as e:
            QMessageBox.critical(self, "Export failed", str(e))
            return
        self._last_export_folder = os.path.dirname(path)
        self._status_label.setText(f"Exported {n} rows to {path}")

    # --- settings persistence ---

    def _save_settings(self) -> None:
        """Persist geometry, folder list, mode, checkboxes and last export folder."""
        self._settings.setValue("geometry", self.saveGeometry())
        self._settings.setValue("tree_header", self._tree.header().saveState())
        folders = [
            self._folder_list.item(i).text()
            for i in range(self._folder_list.count())
        ]
        self._settings.setValue("folders", folders)
        self._settings.setValue("keep_folders", self._keep_folders())
        self._settings.setValue("show_thumbnails", self._show_thumbs.isChecked())
        self._settings.setValue("show_preview", self._show_preview.isChecked())
        self._settings.setValue("autoplay", self._autoplay.isChecked())
        self._settings.setValue("splitter", self._splitter.saveState())
        self._settings.setValue("music_sensitivity", self._music_sens.currentText())
        self._settings.setValue("images_sensitivity", self._images_sens.currentText())
        self._settings.setValue("videos_sensitivity", self._videos_sens.currentText())
        self._settings.setValue("safe_files", sorted(self._safe_files))
        self._settings.setValue("safe_dirs", sorted(self._safe_dirs))
        self._settings.setValue("safe_whole_folders", self._safe_whole_folders.isChecked())
        self._settings.setValue("protect_projects", self._protect_projects.isChecked())
        if self._mode_similar.isChecked():
            mode = "similar"
        elif self._mode_content.isChecked():
            mode = "content"
        else:
            mode = "exact"
        self._settings.setValue("mode", mode)
        self._settings.setValue("case_sensitive", self._case_sensitive.isChecked())
        self._settings.setValue("skip_hidden", self._skip_hidden.isChecked())
        self._settings.setValue("last_export_folder", self._last_export_folder)
        self._settings.sync()

    def _load_settings(self) -> None:
        """Restore persisted state. Folders that no longer exist are dropped."""
        geometry = self._settings.value("geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        state = self._settings.value("tree_header", None)
        if state:
            try:
                self._tree.header().restoreState(state)
            except Exception:
                pass  # a bad saved layout must never stop the app starting
        # Qt hands back None (stored as @Invalid()) for an empty saved list.
        folders = self._settings.value("folders", []) or []
        if isinstance(folders, str):
            folders = [folders]
        for folder in folders:
            if os.path.isdir(folder):
                self._folder_list.addItem(folder)
        keep_folders = self._settings.value("keep_folders", []) or []
        if isinstance(keep_folders, str):
            keep_folders = [keep_folders]
        for folder in keep_folders:
            if os.path.isdir(folder):
                self._keep_list.addItem(folder)
        for key, attr, exists in (
            ("safe_files", "_safe_files", os.path.exists),
            ("safe_dirs", "_safe_dirs", os.path.isdir),
        ):
            stored = self._settings.value(key, []) or []
            if isinstance(stored, str):
                stored = [stored]
            setattr(self, attr, {p for p in stored if exists(p)})  # prune vanished paths
        self._safe_whole_folders.setChecked(
            bool(self._settings.value("safe_whole_folders", True, type=bool))
        )
        self._show_thumbs.setChecked(
            bool(self._settings.value("show_thumbnails", True, type=bool))
        )
        self._show_preview.setChecked(
            bool(self._settings.value("show_preview", True, type=bool))
        )
        self._autoplay.setChecked(bool(self._settings.value("autoplay", True, type=bool)))
        split = self._settings.value("splitter", None)
        if split:
            try:
                self._splitter.restoreState(split)
            except Exception:
                pass  # a bad saved layout must never stop the app starting
        sens = self._settings.value("music_sensitivity", "Normal", type=str)
        if sens in ("Strict", "Normal", "Loose"):
            self._music_sens.setCurrentText(sens)
        vid_sens = self._settings.value("videos_sensitivity", "Normal", type=str)
        if vid_sens in ("Strict", "Normal", "Loose"):
            self._videos_sens.setCurrentText(vid_sens)
        img_sens = self._settings.value("images_sensitivity", "Normal", type=str)
        if img_sens in ("Strict", "Normal", "Loose"):
            self._images_sens.setCurrentText(img_sens)
        self._protect_projects.setChecked(
            bool(self._settings.value("protect_projects", True, type=bool))
        )
        mode = self._settings.value("mode", "exact", type=str)
        if mode == "similar":
            self._mode_similar.setChecked(True)
        elif mode == "content":
            self._mode_content.setChecked(True)
        else:
            self._mode_exact.setChecked(True)
        self._case_sensitive.setChecked(
            bool(self._settings.value("case_sensitive", False, type=bool))
        )
        # "Include empty files" is deliberately NOT restored: empty files all
        # look identical, so it must be an explicit choice for every session.
        self._include_empty.setChecked(False)
        self._settings.remove("include_empty")
        self._skip_hidden.setChecked(
            bool(self._settings.value("skip_hidden", True, type=bool))
        )
        self._last_export_folder = self._settings.value(
            "last_export_folder", "", type=str
        )


def _wait_for(window: MainWindow, flag_attr: str, timeout_ms: int = 10000) -> None:
    """Wait until window.<flag_attr> becomes True (or timeout)."""
    loop = QEventLoop()
    poll = QTimer(window)
    poll.setInterval(20)
    poll.timeout.connect(lambda: loop.quit() if getattr(window, flag_attr) else None)
    poll.start()
    timeout = QTimer(window)
    timeout.setSingleShot(True)
    timeout.setInterval(timeout_ms)
    timeout.timeout.connect(loop.quit)
    timeout.start()

    loop.exec()
    poll.stop()
    timeout.stop()


def run_selftest(window: MainWindow, testdata: str) -> None:
    """Run the GUI selftest assertions on the files in `testdata`. Raises AssertionError on failure."""
    window._folder_list.addItem(testdata)
    window._scan_done = False
    window._scan_btn.click()

    _wait_for(window, "_scan_done")

    assert window._scan_done, "scan did not finish within 10 s"
    assert window._tree.topLevelItemCount() == 3, (
        f"expected 3 groups, got {window._tree.topLevelItemCount()}"
    )
    assert window._scan_btn.isEnabled(), "Scan should be enabled after scan"
    assert not window._cancel_btn.isEnabled(), "Cancel should be disabled after scan"

    for i in range(window._tree.topLevelItemCount()):
        top = window._tree.topLevelItem(i)
        assert top.isExpanded(), "top-level item is not expanded"
        for j in range(top.childCount()):
            child = top.child(j)
            assert child.flags() & Qt.ItemIsUserCheckable, (
                "child is missing a checkbox state"
            )
            assert child.checkState(0) == Qt.Unchecked, (
                "child checkbox should start unchecked (S2)"
            )

    # Preview panel: a file row fills it in, a group title row empties it.
    first_group = window._tree.topLevelItem(0)
    window._tree.setCurrentItem(first_group.child(0))
    shown = os.path.join(first_group.child(0).data(0, Qt.UserRole), first_group.child(0).text(0))
    assert window._preview._path == shown, "preview did not follow the selected row"
    assert window._preview._fields["Size"].text().endswith("bytes)") or \
        window._preview._fields["Size"].text().endswith("bytes"), "preview shows no size"
    assert window._preview._fields["Extension"].text(), "preview shows no extension"
    window._tree.setCurrentItem(first_group)
    assert window._preview._path == "", "preview should empty on a group title row"
    assert window._preview._controls.isHidden(), "player controls must hide for non-media rows"
    assert not window._preview._controls.is_playing(), "nothing may play after selection moves"

    assert "3 candidate groups" in window._status_bar.currentMessage(), (
        "status bar missing '3 candidate groups'"
    )
    assert "NOT verified" in window._status_bar.currentMessage()
    assert "not verified" in window._tree.headerItem().text(0)
    assert "candidate" in window._tree.topLevelItem(0).text(0)
    assert not window._trash_btn.isEnabled(), "Trash button should be disabled before verification (S1)"

    # S1 must also hold when the methods are called directly (not just via the
    # disabled button): with a selection but no verification nothing may start,
    # and no dialog may open.
    window._set_selection(cleanup.auto_select(window._groups, keep="oldest"))
    assert window._selected_paths(), "selection should be non-empty for this check"
    _real_question = QMessageBox.question

    def _no_dialog(*args, **kwargs):
        raise AssertionError("a confirmation dialog opened without verification (S1)")

    QMessageBox.question = staticmethod(_no_dialog)
    try:
        window._on_trash()
        window._start_trash([{"path": "/nonexistent/x", "name": "x", "size": 0,
                              "mtime": 0.0, "group_index": 0}])
    finally:
        QMessageBox.question = _real_question
    assert window._trash_thread is None, "trash thread started without verification (S1)"
    window._clear_selection()

    assert format_size(0) == "0 B"
    assert format_size(1536) == "1.5 KB"
    assert format_size(6 * 1024 * 1024) == "6.0 MB"

    # Verify the exact-scan results by content.
    assert window._verify_btn.isEnabled(), "Verify should be enabled after scan"
    window._verify_btn.click()
    _wait_for(window, "_verify_done")
    assert window._verify_done, "verification did not finish within 10 s"
    assert window._tree.topLevelItemCount() == 2, (
        f"expected 2 groups after verify, got {window._tree.topLevelItemCount()}"
    )
    assert "2 verified duplicate groups" in window._status_bar.currentMessage()
    assert "verified identical" in window._tree.headerItem().text(0)
    assert "verified identical" in window._tree.topLevelItem(0).text(0)
    assert "2 of 3 candidate groups" in window._status_label.text()
    assert window._scan_btn.isEnabled(), "Scan should be enabled after verify"
    assert not window._cancel_btn.isEnabled(), "Cancel should be disabled after verify"
    assert not window._verify_btn.isEnabled(), "Verify should be disabled after verify"
    assert not window._trash_btn.isEnabled(), (
        "Trash button should stay disabled with nothing selected"
    )
    for i in range(window._tree.topLevelItemCount()):
        top = window._tree.topLevelItem(i)
        for j in range(top.childCount()):
            child = top.child(j)
            assert child.checkState(0) == Qt.Unchecked, (
                "child checkbox should start unchecked (S2)"
            )

    # Switch to similar mode, scan again, verify, assert 3 groups.
    window._mode_similar.setChecked(True)
    window._scan_done = False
    window._scan_btn.click()
    _wait_for(window, "_scan_done")
    assert window._scan_done, "similar scan did not finish within 10 s"
    assert window._tree.topLevelItemCount() == 4, (
        f"expected 4 groups after similar scan, got {window._tree.topLevelItemCount()}"
    )
    assert window._verify_btn.isEnabled(), "Verify should be enabled after similar scan"
    window._verify_btn.click()
    _wait_for(window, "_verify_done")
    assert window._verify_done, "similar verification did not finish within 10 s"
    assert window._tree.topLevelItemCount() == 3, (
        f"expected 3 groups after similar verify, got {window._tree.topLevelItemCount()}"
    )

    # Export: the button is enabled after verify, and _export_to writes a CSV
    # whose data rows equal the number of files in window._groups.
    assert window._export_btn.isEnabled(), "Export should be enabled after verify"
    tmpdir = tempfile.mkdtemp()
    try:
        csv_path = os.path.join(tmpdir, "export_test.csv")
        window._export_to(csv_path)
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        expected_rows = sum(len(g["files"]) for g in window._groups)
        assert len(rows) - 1 == expected_rows, (
            f"expected {expected_rows} data rows, got {len(rows) - 1}"
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    # Settings persistence: save, reload in a second window, assert match.
    window._save_settings()
    second = MainWindow(settings=window._settings)
    try:
        assert second._folder_list.count() == window._folder_list.count(), (
            "folder list did not persist"
        )
        for i in range(window._folder_list.count()):
            assert second._folder_list.item(i).text() == window._folder_list.item(i).text(), (
                "folder list mismatch"
            )
        assert second._mode_exact.isChecked() == window._mode_exact.isChecked()
        assert second._mode_similar.isChecked() == window._mode_similar.isChecked()
        assert second._mode_content.isChecked() == window._mode_content.isChecked()
        assert second._case_sensitive.isChecked() == window._case_sensitive.isChecked()
        assert second._include_empty.isChecked() == window._include_empty.isChecked()
        assert second._skip_hidden.isChecked() == window._skip_hidden.isChecked()
    finally:
        second.close()

    # Context-menu code path: no real menu is opened here (that would be a
    # modal dialog); only verify the item/role lookup works.
    top = window._tree.topLevelItem(0)
    assert top is not None and top.parent() is None
    child = top.child(0) if top.childCount() else None
    if child is not None:
        folder = child.data(0, Qt.UserRole)
        assert isinstance(folder, str) and folder, "file row missing folder role"

    # Delete flow (S8): on a COPY of testdata, with a fake trash function.
    # This runs last because it empties the tree and the folder list.
    trash_tmpdir = tempfile.mkdtemp()
    try:
        copy_dir = os.path.join(trash_tmpdir, "testdata_copy")
        trash_dir = os.path.join(trash_tmpdir, "trash")
        os.makedirs(trash_dir)
        shutil.copytree(testdata, copy_dir)

        def fake_trash(path):
            dest = os.path.join(trash_dir, os.path.basename(path))
            counter = 1
            while os.path.exists(dest):
                stem, ext = os.path.splitext(os.path.basename(path))
                dest = os.path.join(trash_dir, f"{stem}_{counter}{ext}")
                counter += 1
            shutil.move(path, dest)
            return True

        window._folder_list.clear()
        window._folder_list.addItem(copy_dir)
        window._mode_exact.setChecked(True)
        window._scan_done = False
        window._scan_btn.click()
        _wait_for(window, "_scan_done")
        assert window._scan_done, "copy scan did not finish within 10 s"
        assert window._tree.topLevelItemCount() == 3, (
            f"expected 3 groups in the copy, got {window._tree.topLevelItemCount()}"
        )
        window._verify_btn.click()
        _wait_for(window, "_verify_done")
        assert window._verify_done, "copy verification did not finish within 10 s"
        assert window._tree.topLevelItemCount() == 2, (
            f"expected 2 groups after copy verify, got {window._tree.topLevelItemCount()}"
        )
        assert not window._trash_btn.isEnabled(), (
            "Trash button should be disabled with nothing selected"
        )

        window._trash_fn = fake_trash
        window._log_path = os.path.join(trash_tmpdir, "trash-log.txt")

        window._apply_auto_select("oldest")
        expected_selected = sum(len(g["files"]) - 1 for g in window._groups)
        keeper_paths = set()
        for g in window._groups:
            for f in g["files"]:
                keeper_paths.add(os.path.join(f["folder"], f["name"]))
        keeper_paths -= window._selected_paths()
        checked = 0
        for i in range(window._tree.topLevelItemCount()):
            top = window._tree.topLevelItem(i)
            for j in range(top.childCount()):
                if top.child(j).checkState(0) == Qt.Checked:
                    checked += 1
        assert checked == expected_selected, (
            f"expected {expected_selected} checked boxes, got {checked}"
        )
        assert len(keeper_paths) == len(window._groups), (
            f"expected one keeper per group, got {len(keeper_paths)}"
        )
        assert window._trash_btn.isEnabled(), (
            "Trash button should be enabled after auto-select"
        )

        # S3: checking every file in one group makes plan_trash refuse it.
        first_top = window._tree.topLevelItem(0)
        for j in range(first_top.childCount()):
            first_top.child(j).setCheckState(0, Qt.Checked)
        plan2, problems2 = cleanup.plan_trash(window._groups, window._selected_paths())
        assert problems2, "expected S3 problem when every file of a group is selected"
        assert any("every file is selected" in p for p in problems2), (
            f"problem should name the S3 rule: {problems2}"
        )
        group0_paths = {
            os.path.join(f["folder"], f["name"])
            for f in window._groups[0]["files"]
        }
        assert not any(p["path"] in group0_paths for p in plan2), (
            "S3: files of the fully-selected group must be left out of the plan"
        )

        # Restore the auto-selected selection and build the real plan.
        window._apply_auto_select("oldest")
        selected_paths = window._selected_paths()
        plan, problems = cleanup.plan_trash(window._groups, selected_paths)
        assert problems == [], f"unexpected plan problems: {problems}"
        assert len(plan) == expected_selected

        window._trash_done = False
        window._start_trash(plan)
        _wait_for(window, "_trash_done")
        assert window._trash_done, "trash did not finish within 10 s"

        assert window._tree.topLevelItemCount() == 0, (
            f"expected 0 top-level groups after trash, got "
            f"{window._tree.topLevelItemCount()}"
        )
        trash_files = os.listdir(trash_dir)
        assert len(trash_files) == expected_selected, (
            f"expected {expected_selected} files in the trash dir, got {len(trash_files)}"
        )
        for path in keeper_paths:
            assert os.path.isfile(path), f"keeper {path} should still exist"
            assert path.startswith(copy_dir), "keeper should be in the copy"
        for path in selected_paths:
            assert not os.path.exists(path), f"moved file {path} should be gone"

        with open(window._log_path, "r", encoding="utf-8") as lf:
            log_lines = lf.read().splitlines()
        assert len(log_lines) == expected_selected, (
            f"expected {expected_selected} log lines, got {len(log_lines)}"
        )
    finally:
        shutil.rmtree(trash_tmpdir, ignore_errors=True)

    # --- hidden / app-data folder exclusion (on by default) ---
    assert window._skip_hidden.isChecked(), "Skip hidden folders should be on by default"
    hidden_tmp = tempfile.mkdtemp()
    try:
        for rel in ("normal/a.txt", "normal2/a.txt", ".hidden/b.txt", ".hidden2/b.txt",
                    "node_modules/c.txt", "snap/c.txt"):
            full = os.path.join(hidden_tmp, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(b"same bytes")
        window._folder_list.clear()
        window._folder_list.addItem(hidden_tmp)
        window._mode_exact.setChecked(True)
        window._case_sensitive.setChecked(False)
        window._include_empty.setChecked(False)

        window._skip_hidden.setChecked(True)
        window._scan_btn.click()
        _wait_for(window, "_scan_done")
        assert window._tree.topLevelItemCount() == 1, (
            f"skip on: expected only the normal group, got {window._tree.topLevelItemCount()}"
        )
        shown = {
            window._tree.topLevelItem(0).child(j).data(0, Qt.UserRole)
            for j in range(window._tree.topLevelItem(0).childCount())
        }
        assert all(".hidden" not in d and "node_modules" not in d and "snap" not in d
                   for d in shown), shown

        window._skip_hidden.setChecked(False)
        window._scan_btn.click()
        _wait_for(window, "_scan_done")
        assert window._tree.topLevelItemCount() == 3, (
            f"skip off: expected 3 groups (normal, hidden, app-data), got "
            f"{window._tree.topLevelItemCount()}"
        )
        window._skip_hidden.setChecked(True)
    finally:
        shutil.rmtree(hidden_tmp, ignore_errors=True)
        window._folder_list.clear()

    # --- display cap: only the largest MAX_DISPLAY_GROUPS groups are drawn ---
    cap_groups = [
        {
            "title": f"g{i}",
            "size": 10_000 - i,  # already largest first
            "files": [
                {"name": f"f{i}.bin", "size": 10_000 - i, "folder": f"/fake/a{i}", "mtime": 1000.0},
                {"name": f"f{i}.bin", "size": 10_000 - i, "folder": f"/fake/b{i}", "mtime": 2000.0},
            ],
        }
        for i in range(MAX_DISPLAY_GROUPS + 100)
    ]
    window._groups = cap_groups
    window._verified = False
    window._populate(cap_groups)
    assert window._tree.topLevelItemCount() == MAX_DISPLAY_GROUPS, (
        f"tree should show {MAX_DISPLAY_GROUPS} groups, shows {window._tree.topLevelItemCount()}"
    )
    msg = window._status_bar.currentMessage()
    assert f"{MAX_DISPLAY_GROUPS + 100} candidate groups" in msg, msg
    assert f"showing the {MAX_DISPLAY_GROUPS} largest of {MAX_DISPLAY_GROUPS + 100}" in msg, msg
    assert "g0" in window._tree.topLevelItem(0).text(0), "largest group must come first"
    # Selection only ever applies to the rows that are drawn.
    window._apply_auto_select("oldest")
    assert len(window._selected_paths()) == MAX_DISPLAY_GROUPS, (
        f"selection should cover only the drawn groups, got {len(window._selected_paths())}"
    )
    window._clear_selection()

    # --- long paths: the tail stays visible and every row has its full path as a tooltip ---
    assert window._tree.textElideMode() == Qt.ElideMiddle
    lp = [{"title": "t", "size": 5, "files": [
        {"name": "a.mp3", "size": 5, "folder": "/fake/Album (2009)", "mtime": 1000.0},
        {"name": "a.mp3", "size": 5, "folder": "/fake/Album (2009) - Copy", "mtime": 1000.0}]}]
    window._groups = lp
    window._populate(lp)
    kids = [window._tree.topLevelItem(0).child(i) for i in range(2)]
    assert [k.toolTip(2) for k in kids] == ["/fake/Album (2009)/a.mp3", "/fake/Album (2009) - Copy/a.mp3"]
    assert [k.text(2) for k in kids] == ["/fake/Album (2009)", "/fake/Album (2009) - Copy"], "Folder shows the full path"
    assert window._tree.header().visualIndex(2) == window._tree.header().count() - 1, "Folder is the stretching last column"
    window._groups = []
    window._populate([])


    # --- columns: draggable, remembered, group titles span the full width ---
    hdr = window._tree.header()
    assert all(hdr.sectionResizeMode(i) == QHeaderView.Interactive for i in range(3)), "columns must be draggable"
    window._groups = lp
    window._populate(lp)
    assert window._tree.topLevelItem(0).isFirstColumnSpanned(), "group row should span all columns"
    window._tree.setColumnWidth(1, 123)
    window._save_settings()
    window._tree.setColumnWidth(1, 50)
    window._load_settings()
    assert window._tree.columnWidth(1) == 123, window._tree.columnWidth(1)
    window._groups = []
    window._populate([])

    # --- overlapping scan folders (a folder listed twice, or inside another) never double-list files ---
    import scanner as _scanner
    _sub = [os.path.join(testdata, d) for d in sorted(os.listdir(testdata))
            if os.path.isdir(os.path.join(testdata, d))][:1]
    _once, _ = _scanner.scan([testdata], [])
    for _roots in ([testdata, testdata], [testdata] + _sub, _sub + [testdata]):
        _got, _ = _scanner.scan(_roots, [])
        assert sorted(e.path for e in _got) == sorted(e.path for e in _once), (
            f"overlapping roots {_roots} listed files twice or lost some"
        )

    # --- similar pictures dialog: nothing pre-selected, keepers never auto-ticked ---
    ig = [{"title": "a.jpg", "score": 0.95, "keeper": 1, "files": [
        {"path": "/fake/a/small.jpg", "name": "small.jpg", "folder": "/fake/a", "size": 10,
         "mtime": 1.0, "width": 100, "height": 80, "bits": 4},
        {"path": "/fake/a/big.png", "name": "big.png", "folder": "/fake/a", "size": 99,
         "mtime": 2.0, "width": 400, "height": 320, "bits": 0}]}]
    idlg = ImagesDialog(ig)
    assert idlg.selected_paths() == set() and not idlg._trash_btn.isEnabled()
    idlg._select_non_keepers()
    assert idlg.selected_paths() == {"/fake/a/small.jpg"}, idlg.selected_paths()
    assert idlg._trash_btn.isEnabled()
    idlg._clear()
    assert idlg.selected_paths() == set()
    idlg.deleteLater()
    assert window._images_btn is not None and window._images_sens.currentText() == "Normal"
    assert window._videos_btn is not None and window._videos_sens.currentText() == "Normal"
    assert thumbs.has_thumbnail("a.png") and not thumbs.has_thumbnail("a.txt"), "thumbnail types"
    # "Add network folder..." resolves an address to a real folder and adds it once.
    _real_get = QInputDialog.getText
    QInputDialog.getText = staticmethod(lambda *a, **k: (testdata, True))
    try:
        n_before = window._folder_list.count()
        window._on_add_network_folder()
        window._on_add_network_folder()
        assert window._folder_list.count() == n_before + 1, "a network/mounted folder is added once"
    finally:
        QInputDialog.getText = _real_get
    # Similar-3D-models review window: groups live, copies tickable, mirror pairs not.
    import models as _models
    from models_dialog import ModelsDialog
    mf = [{"path": f"/m/{n}", "name": n, "folder": "/m", "size": 1000 + k, "mtime": 0.0, "tris": 500,
           "dims": (10.0, 20.0, 30.0), "volume": 1234.0} for k, n in enumerate(("a.stl", "a copy.stl", "l.stl", "r.stl"))]
    mres = {"files": mf, "edges": [(0, 1, 0.995, 0.5, 1.0, False), (2, 3, 0.80, 0.999, 1.0, False)]}
    mdialog = ModelsDialog(mres, window)
    assert [sorted(f["name"] for f in g["files"]) for g in mdialog.groups] == [["a copy.stl", "a.stl"]], "copy group"
    assert not mdialog.selected_paths(), "nothing may be pre-selected"
    mdialog._mirrors.setChecked(True)
    kids = [c for c in mdialog._children()]
    assert sum(1 for c in kids if c.flags() & Qt.ItemIsUserCheckable) == 2, "mirror rows must not be tickable"
    mdialog._slider.setValue(100)
    assert not mdialog.groups, "slider at 100 % must drop the 99.5 % pair"
    mdialog.close()
    # Compare view: opens with one pane per file (max 4), starts nothing playing, closes cleanly.
    from compare_dialog import CompareDialog
    pair = sorted(os.path.join(r, n) for r, _d, names in os.walk(testdata) for n in names)[:2]
    cmp_dialog = CompareDialog(pair, window)
    assert len(cmp_dialog.panes) == 2, "compare view needs one pane per file"
    assert not any(p.controls().is_playing() for p in cmp_dialog.panes), "compare must not autoplay"
    cmp_dialog.close()
    # Similar-videos review window builds from a group and lists the star on the keeper.
    from videos_dialog import VideosDialog
    vfiles = [{"path": f"/x/{n}", "name": n, "folder": "/x", "size": sz, "mtime": 0.0,
               "width": 640, "height": 360, "duration": 12.0, "bits": b}
              for n, sz, b in (("a.mp4", 900, 0.0), ("a copy.mp4", 400, 4.5))]
    vdialog = VideosDialog([{"title": "a.mp4", "files": vfiles, "keeper": 0, "score": 0.93}], window)
    assert vdialog._tree.topLevelItemCount() == 1 and vdialog._tree.topLevelItem(0).childCount() == 2
    assert not vdialog.selected_paths(), "nothing may be pre-selected"
    vdialog._select_non_keepers()
    assert vdialog.selected_paths() == {"/x/a copy.mp4"}, "keeper must stay unselected"
    vdialog.close()

    # --- trace results dialog: highlighted rows can be added even with no evidence ---
    from trace_dialog import TraceResultsDialog
    res = {"/fake/p/one.bin": [], "/fake/p/two.bin": []}
    dlg = TraceResultsDialog(res, [], ["/fake"], False)
    assert not dlg._add_btn.isEnabled(), "no evidence and nothing highlighted: button off"
    dlg._tree.topLevelItem(0).setSelected(True)
    assert dlg._add_btn.isEnabled(), "highlighting a no-evidence row must enable the button"
    assert dlg.entries() == ({dlg._tree.topLevelItem(0).text(0)}, set()), dlg.entries()
    dlg._tree.selectAll()
    assert dlg.entries()[0] == set(res), dlg.entries()
    dlg._tree.clearSelection()
    assert not dlg._add_btn.isEnabled()
    dlg.deleteLater()

    # --- highlighted rows can be put on the safe list without ticking/verifying ---
    sg = [{
        "title": "s", "size": 5,
        "files": [
            {"name": "a.bin", "size": 5, "folder": "/fake/x", "mtime": 1000.0},
            {"name": "a.bin", "size": 5, "folder": "/fake/y", "mtime": 2000.0},
        ],
    }]
    window._groups = sg
    window._verified = False
    window._safe_files = set()
    window._populate(sg)
    window._tree.clearSelection()
    window._refresh_trace_buttons()
    assert not window._safe_add_btn.isEnabled(), "nothing highlighted: button must be off"
    assert not window._safe_delete_btn.isEnabled(), "Safe delete still needs ticked+verified"
    window._tree.topLevelItem(0).child(0).setSelected(True)
    assert window._safe_add_btn.isEnabled(), "a highlighted file row must enable Add to safe list"
    window._safe_add_btn.click()
    assert window._safe_files == {"/fake/x/a.bin"}, window._safe_files
    window._tree.clearSelection()
    window._tree.topLevelItem(0).setSelected(True)  # highlighted group row = all its files
    assert window._safe_add_btn.isEnabled()
    window._safe_add_btn.click()
    assert window._safe_files == {"/fake/x/a.bin", "/fake/y/a.bin"}, window._safe_files
    window._safe_files = set()
    window._groups = []
    window._populate([])


def _install_crash_handler() -> None:
    """Show uncaught errors in a dialog and log them, instead of dying silently.

    Launched from a menu or run.sh there is no terminal, so a traceback would
    otherwise vanish and the app would just not appear.
    """
    import traceback

    def hook(exc_type, exc, tb) -> None:
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        sys.stderr.write(text)
        path = os.path.join(
            QStandardPaths.writableLocation(QStandardPaths.AppDataLocation), "crash.log"
        )
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S}\n{text}\n")
        except OSError:
            pass
        try:
            QMessageBox.critical(
                None, "Unexpected error", f"{text[-1500:]}\nSaved to {path}"
            )
        except Exception:
            pass

    sys.excepthook = hook


def main() -> int:
    """Entry point. Runs selftest or the normal window."""
    # FFmpeg (inside Qt Multimedia) prints a long description of every file it opens.
    os.environ.setdefault("QT_LOGGING_RULES", "qt.multimedia.ffmpeg*=false")
    app = QApplication.instance() or QApplication(sys.argv)
    # Name the app explicitly: the data folder is ~/.local/share/super-duper/.
    # (Before the rename it was left unset and fell back to "gui.py".)
    app.setApplicationName("super-duper")
    app.setApplicationDisplayName(WINDOW_TITLE)

    if "--selftest-workers" in sys.argv:
        import selftest_workers
        return selftest_workers.run()

    if "--selftest" in sys.argv:
        tmpdir = tempfile.mkdtemp()
        try:
            settings_path = os.path.join(tmpdir, "test.ini")
            settings = QSettings(settings_path, QSettings.IniFormat)
            # Regression: empty saved lists come back from Qt as None and must
            # not crash startup (an existing settings file triggered this).
            for key in ("folders", "keep_folders", "safe_files", "safe_dirs"):
                settings.setValue(key, [])
            settings.setValue("include_empty", True)
            settings.sync()
            probe = MainWindow(settings=settings)
            assert not probe._include_empty.isChecked(), "include_empty must never be restored"
            probe.close()
            window = MainWindow(settings=QSettings(settings_path, QSettings.IniFormat))
            testdata = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata")
            if not os.path.isdir(testdata):
                # The portable app ships no test files: make them, inside tmpdir (removed below).
                import make_test_data
                testdata = os.path.join(tmpdir, "testdata")
                make_test_data.write_tree(testdata)
            run_selftest(window, testdata)
            print("GUI SELFTEST OK")
            return 0
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    _install_crash_handler()
    # Bring Undo history, music cache and settings over from the old
    # "Duplicate File Finder" locations (copy only, old files are kept).
    from migrate import migrate_legacy
    try:
        migrate_legacy()
    except OSError as exc:
        sys.stderr.write(f"Could not migrate old data: {exc}\n")
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    # Needed in the bundled app: worker processes (music, pictures, videos, 3D) start
    # the app executable again, and this turns them into workers instead of new windows.
    import multiprocessing
    multiprocessing.freeze_support()
    sys.exit(main())
