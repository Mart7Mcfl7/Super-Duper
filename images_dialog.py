"""Review dialog for near-duplicate pictures. PySide6 only (no numpy needed to show it)."""

from __future__ import annotations

import os

from PySide6.QtCore import QSize, QTimer, QUrl, Qt
from PySide6.QtGui import QDesktopServices, QIcon, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

import images
from compare_dialog import compare_paths, paths_from_selection
from music_dialog import _fmt_size

INTRO = (
    "Each group is the same picture saved more than once: resized, re-saved or "
    "recompressed copies that a byte-for-byte check cannot see. A match is by how the "
    "pictures LOOK, not by bytes, so compare them before removing anything (double-click "
    "opens a picture; the thumbnails are small). The star marks the copy I would keep "
    "(most pixels, then lossless, then the bigger file). Nothing is selected for you, "
    "at least one copy of every picture stays, and removed files go to the Trash and "
    "can be undone. Burst shots and exposure brackets of one scene can match too, so "
    "look before removing. Rotated or heavily cropped copies are not matched."
)
THUMB = 96


class ImagesDialog(QDialog):
    """Lists near-duplicate picture groups; the caller trashes selected_paths() on accept."""

    def __init__(self, groups: list, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Similar pictures")
        self.resize(1200, 720)
        self.groups = list(groups)  # plan_trash-compatible: "files" with folder/name/size/mtime
        layout = QVBoxLayout(self)
        intro = QLabel(INTRO)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        row = QHBoxLayout()
        self._count = QLabel(f"{len(self.groups)} groups")
        row.addWidget(self._count)
        row.addStretch()
        compare = QPushButton("Compare side by side...")
        compare.setToolTip("Look at the highlighted files, or every file of a highlighted group, large and side by side")
        compare.clicked.connect(self._compare_selected)
        pick = QPushButton("Select all but the suggested keepers")
        pick.clicked.connect(self._select_non_keepers)
        clear = QPushButton("Clear selection")
        clear.clicked.connect(self._clear)
        row.addWidget(compare)
        row.addWidget(pick)
        row.addWidget(clear)
        layout.addLayout(row)

        self._tree = QTreeWidget()
        self._tree.setTextElideMode(Qt.ElideMiddle)  # keep the end of long paths visible
        self._tree.setHeaderLabels(["Picture", "Alike", "Dimensions", "Size", "Folder"])
        self._tree.setIconSize(QSize(THUMB, THUMB))
        header = self._tree.header()
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        header.setSectionResizeMode(4, QHeaderView.Stretch)
        self._tree.setColumnWidth(0, 360)
        self._tree.setSelectionMode(QTreeWidget.ExtendedSelection)
        self._tree.itemChanged.connect(lambda *_: self._update_buttons())
        self._tree.itemDoubleClicked.connect(self._on_double_click)
        layout.addWidget(self._tree, stretch=1)

        buttons = QDialogButtonBox()
        self._trash_btn = buttons.addButton("Move selected to Trash...", QDialogButtonBox.AcceptRole)
        buttons.addButton("Close", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._pending: list = []
        self._timer = QTimer(self)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._load_some_thumbs)
        self._rebuild()

    def _rebuild(self) -> None:
        self._tree.blockSignals(True)
        self._tree.clear()
        self._pending = []
        for g in self.groups:
            keeper = g["files"][g["keeper"]]
            top = QTreeWidgetItem([f"{keeper['name']}  -  {len(g['files'])} copies  -  "
                                   f"{g['score']:.0%} alike or better", "", "", "", ""])
            font = top.font(0)
            font.setBold(True)
            top.setFont(0, font)
            for k, f in enumerate(g["files"]):
                star = k == g["keeper"]
                child = QTreeWidgetItem([
                    ("★ " if star else "") + f["name"],
                    f"{1 - f['bits'] / images.HASH_BITS:.0%}",
                    f"{f['width']} x {f['height']}", _fmt_size(f["size"]), f["folder"],
                ])
                child.setFlags(child.flags() | Qt.ItemIsUserCheckable)
                child.setCheckState(0, Qt.Unchecked)           # nothing is selected for the user
                child.setData(0, Qt.UserRole, f["path"])
                child.setData(1, Qt.UserRole, star)
                child.setToolTip(0, f["path"] + ("\nSuggested copy to keep" if star else ""))
                child.setSizeHint(0, QSize(0, THUMB + 4))
                if star:
                    kf = child.font(0)
                    kf.setBold(True)
                    child.setFont(0, kf)
                top.addChild(child)
                self._pending.append(child)
            self._tree.addTopLevelItem(top)
            top.setFirstColumnSpanned(True)  # group title uses the full width
        self._tree.expandAll()
        self._tree.blockSignals(False)
        self._update_buttons()
        self._pending.reverse()
        self._timer.start()

    def _load_some_thumbs(self) -> None:
        """Fill thumbnails a few at a time so a long list never freezes the window."""
        for _ in range(12):
            if not self._pending:
                self._timer.stop()
                return
            item = self._pending.pop()
            reader = QImageReader(item.data(0, Qt.UserRole))
            reader.setAutoTransform(True)
            size = reader.size()
            if size.isValid():
                reader.setScaledSize(size.scaled(THUMB, THUMB, Qt.KeepAspectRatio))
            img = reader.read()
            if not img.isNull():
                item.setIcon(0, QIcon(QPixmap.fromImage(img)))

    def _children(self):
        for i in range(self._tree.topLevelItemCount()):
            top = self._tree.topLevelItem(i)
            for j in range(top.childCount()):
                yield top.child(j)

    def _select_non_keepers(self) -> None:
        self._tree.blockSignals(True)
        for child in self._children():
            child.setCheckState(0, Qt.Unchecked if child.data(1, Qt.UserRole) else Qt.Checked)
        self._tree.blockSignals(False)
        self._update_buttons()

    def _clear(self) -> None:
        self._tree.blockSignals(True)
        for child in self._children():
            child.setCheckState(0, Qt.Unchecked)
        self._tree.blockSignals(False)
        self._update_buttons()

    def selected_paths(self) -> set:
        return {c.data(0, Qt.UserRole) for c in self._children() if c.checkState(0) == Qt.Checked}

    def _update_buttons(self) -> None:
        n = len(self.selected_paths())
        self._trash_btn.setEnabled(n > 0)
        self._trash_btn.setText(f"Move selected to Trash ({n})..." if n else "Move selected to Trash...")

    def _compare_selected(self) -> None:
        compare_paths(self, paths_from_selection(self._tree, Qt.UserRole))

    def _on_double_click(self, item, column) -> None:
        path = item.data(0, Qt.UserRole)
        if path and os.path.isfile(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def done(self, result: int) -> None:
        self._timer.stop()
        super().done(result)
