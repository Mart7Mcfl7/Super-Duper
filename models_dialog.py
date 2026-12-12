"""Review dialog for the same 3D model saved more than once. PySide6 only (no numpy to show it).

The search keeps every close pair once; this window groups them live, so moving the
"alike" slider or ticking a box re-groups instantly without scanning again. Nothing
is ever selected for you, and mirror images (left/right pairs) are shown for
information only: they are different parts, so they have no tick boxes.
"""

from __future__ import annotations

from PySide6.QtCore import QSize, QTimer, Qt
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSlider,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

import meshpreview
import models
import renderer
import util
from compare_dialog import compare_paths
from review_base import ReviewDialog

INTRO = (
    "Each group is the same 3D model saved more than once: re-exported, repaired, moved, "
    "rotated or lightly edited copies that a byte-for-byte check cannot see. A match is by "
    "SHAPE, so compare the copies before removing anything: select a group (or two or more "
    "files) and press 'Compare side by side...', or double-click a row. 'Alike' is how much "
    "of one model's surface lies on the other's; a small edit (a hole, a magnet pocket) still "
    "scores high, so check the triangle count, size and volume columns. Nothing is selected "
    "for you, at least one copy of every group stays, and removed files go to the Trash and "
    "can be undone. Mirror images (a left and a right part) are different parts, not copies: "
    "if shown they have no tick boxes."
)
THUMB = 80
SLIDER_RANGE = (80, 100)


def _fmt_dims(dims) -> str:
    return " x ".join(f"{d:.1f}" for d in dims)


def _fmt_volume(v: float) -> str:
    v = abs(v)
    return f"{v / 1000:.1f} cm³" if v >= 1000 else f"{v:.0f} mm³"


def _level_name(value: float) -> str:
    best = min(models.SENSITIVITY.items(), key=lambda kv: abs(kv[1] - value))
    return best[0] if abs(best[1] - value) < 0.0051 else "custom"


class ModelsDialog(ReviewDialog):
    """Lists same-model groups; the caller trashes selected_paths() on accept."""

    def __init__(self, result: dict, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Similar 3D models")
        self.resize(1300, 780)
        self._result = result
        self.groups: list = []          # the trashable groups being shown (mirror pairs are not trashable)
        self._checked: set = set()      # ticked paths, kept while the groups are rebuilt
        self._thumbs: dict = {}         # path -> QIcon
        self._pending: list = []
        layout = QVBoxLayout(self)
        intro = QLabel(INTRO)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        row = QHBoxLayout()
        row.addWidget(QLabel("Alike at least:"))
        self._slider = QSlider(Qt.Horizontal)
        self._slider.setRange(*SLIDER_RANGE)
        self._slider.setValue(round(models.SENSITIVITY[models.DEFAULT_SENSITIVITY] * 100))
        self._slider.setFixedWidth(220)
        self._slider.setToolTip("Lower = more groups, looser matches. Higher = only near-identical shapes.")
        self._slider.valueChanged.connect(self._rebuild)
        row.addWidget(self._slider)
        self._level = QLabel()
        self._level.setMinimumWidth(130)
        row.addWidget(self._level)
        self._scaled = QCheckBox("Allow different sizes")
        self._scaled.setToolTip("Also group the same shape at another scale (50 % and 100 % copies, mm vs inches).")
        self._scaled.toggled.connect(self._rebuild)
        row.addWidget(self._scaled)
        self._mirrors = QCheckBox("Show mirror images")
        self._mirrors.setToolTip("List left/right pairs too. They are different parts, so they cannot be ticked.")
        self._mirrors.toggled.connect(self._rebuild)
        row.addWidget(self._mirrors)
        self._count = QLabel()
        row.addWidget(self._count)
        row.addStretch()
        compare = QPushButton("Compare side by side...")
        compare.setToolTip("Look at the highlighted files, or every file of a highlighted group, large and side by side")
        compare.clicked.connect(self._compare_selected)
        clear = QPushButton("Clear selection")
        clear.clicked.connect(self._clear)
        row.addWidget(compare)
        row.addWidget(clear)
        layout.addLayout(row)

        self._tree = QTreeWidget()
        self._tree.setTextElideMode(Qt.ElideMiddle)
        self._tree.setHeaderLabels(["Model", "Alike", "Triangles", "Size (model units)", "Volume",
                                    "File size", "Folder"])
        self._tree.setIconSize(QSize(THUMB, THUMB))
        self._tree.setSelectionMode(QTreeWidget.ExtendedSelection)
        header = self._tree.header()
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        header.setSectionResizeMode(6, QHeaderView.Stretch)
        self._tree.setColumnWidth(0, 360)
        self._tree.setColumnWidth(3, 190)
        self._tree.itemChanged.connect(self._on_item_changed)
        self._tree.itemDoubleClicked.connect(self._on_double_click)
        layout.addWidget(self._tree, stretch=1)

        buttons = QDialogButtonBox()
        self._trash_btn = buttons.addButton("Move selected to Trash...", QDialogButtonBox.AcceptRole)
        buttons.addButton("Close", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._timer = QTimer(self)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._load_some_thumbs)
        self._rebuild()

    # --- grouping (live) ---

    def _rebuild(self, *_args) -> None:
        min_alike = self._slider.value() / 100.0
        name = _level_name(min_alike)
        self._level.setText(f"{self._slider.value()} %  ({name})")
        built = models.build_groups(self._result, min_alike=min_alike, allow_scaled=self._scaled.isChecked())
        show_mirrors = self._mirrors.isChecked()
        shown = [g for g in built if g["tier"] != "mirror" or show_mirrors]
        self.groups = [g for g in built if g["tier"] != "mirror"]
        self._tree.blockSignals(True)
        self._tree.clear()
        self._pending = []
        last_tier = None
        for g in shown:
            if g["tier"] != last_tier:
                last_tier = g["tier"]
                head = QTreeWidgetItem([models.TIER_TITLES[last_tier]] + [""] * 6)
                hf = head.font(0)
                hf.setBold(True)
                head.setFont(0, hf)
                head.setFlags(head.flags() & ~Qt.ItemIsSelectable)
                head.setData(0, Qt.UserRole + 1, "tier")
                self._tree.addTopLevelItem(head)
                head.setFirstColumnSpanned(True)
            top = QTreeWidgetItem([f"{g['title']}  -  {len(g['files'])} files  -  "
                                   f"{g['score']:.0%} alike or better"] + [""] * 6)
            tf = top.font(0)
            tf.setBold(True)
            top.setFont(0, tf)
            top.setData(0, Qt.UserRole + 1, "group")
            for f in g["files"]:
                child = QTreeWidgetItem([
                    f["name"], f"{f['alike']:.1%}", f"{f['tris']:,}", _fmt_dims(f["dims"]),
                    _fmt_volume(f["volume"]), util.format_size(f["size"]), f["folder"],
                ])
                child.setData(0, Qt.UserRole, f["path"])
                child.setToolTip(0, f["path"])
                child.setSizeHint(0, QSize(0, THUMB + 4))
                icon = self._thumbs.get(f["path"])
                if icon is not None:
                    child.setIcon(0, icon)
                else:
                    self._pending.append(child)
                if g["tier"] != "mirror":
                    child.setFlags(child.flags() | Qt.ItemIsUserCheckable)
                    child.setCheckState(0, Qt.Checked if f["path"] in self._checked else Qt.Unchecked)
                else:
                    # Qt rows are tickable by default; mirror images are different parts, never copies.
                    child.setFlags(child.flags() & ~Qt.ItemIsUserCheckable)
                top.addChild(child)
            self._tree.addTopLevelItem(top)
            top.setFirstColumnSpanned(True)
        self._tree.expandAll()
        self._tree.blockSignals(False)
        in_groups = {f["path"] for g in self.groups for f in g["files"]}
        self._checked &= in_groups          # a file that left every group is no longer ticked
        self._count.setText(f"  {len(self.groups)} groups of copies"
                            + (f", {len(shown) - len([g for g in shown if g['tier'] != 'mirror'])} mirror pairs"
                               if show_mirrors else ""))
        self._update_buttons()
        self._pending.reverse()
        self._timer.start()

    def _load_some_thumbs(self) -> None:
        """Draw a few thumbnails at a time so a long list never freezes the window.

        Through renderer.service("thumb") - the SAME draw process and disk cache the
        main window's list thumbnails use, so a model drawn once here is instant
        everywhere else (and vice versa); the old direct meshpreview.render_file call
        bypassed both and redrew on every open. A big model on a network share is only
        drawn from the cache, the same politeness as the list lane in thumbs.py.
        """
        service = renderer.service("thumb")
        for _ in range(3):
            if not self._pending:
                self._timer.stop()
                return
            item = self._pending.pop()
            try:
                path = item.data(0, Qt.UserRole)
                drawn = service.render(path, THUMB * 2, meshpreview.THUMB_BUDGET,
                                       cache_only=renderer.is_big_network_model(path))
                if drawn is None:
                    continue
                icon = QIcon(QPixmap.fromImage(QImage.fromData(drawn[0], "PNG")).scaled(
                    THUMB, THUMB, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                self._thumbs[path] = icon
                item.setIcon(0, icon)
            except RuntimeError:
                pass  # the row was removed by a re-group

    # --- selection ---
    # (the base class provides _children, _select_non_keepers, _clear, selected_paths,
    #  _update_buttons and _compare_selected; this dialog keeps its ticks in _checked
    #  so they survive a re-group, hence the two overrides below)

    def _on_item_changed(self, item, _column) -> None:
        path = item.data(0, Qt.UserRole)
        if path:
            (self._checked.add if item.checkState(0) == Qt.Checked else self._checked.discard)(path)
        self._update_buttons()

    def _clear(self) -> None:
        """Also forget the ticks kept across rebuilds (the base only unchecks rows)."""
        self._checked.clear()
        super()._clear()

    def selected_paths(self) -> set:
        return set(self._checked)

    def _on_double_click(self, item, column) -> None:
        """Double-click compares the row's whole group side by side."""
        kind = item.data(0, Qt.UserRole + 1)
        if kind == "tier":
            return
        group = item if item.parent() is None else item.parent()
        compare_paths(self, [group.child(i).data(0, Qt.UserRole) for i in range(group.childCount())])

    def done(self, result: int) -> None:
        self._timer.stop()
        super().done(result)
