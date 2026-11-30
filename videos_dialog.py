"""Review dialog for the same video saved more than once. PySide6 only (no av/numpy needed to show it)."""

from __future__ import annotations

from PySide6.QtCore import Qt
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

import videos
from compare_dialog import compare_paths, paths_from_selection
from music_dialog import _fmt_length, _fmt_size

INTRO = (
    "Each group is the same video saved more than once: re-encoded, resized, recompressed "
    "or watermarked copies that a byte-for-byte check cannot see. A match is by how a few "
    "sampled frames LOOK, not by bytes, so compare the copies before removing anything: "
    "select a group (or two or more files) and press 'Compare side by side...', or "
    "double-click a row. The star marks the copy I would keep (most pixels, then the "
    "bigger file). Nothing is selected for you, at least one copy of every video stays, "
    "and removed files go to the Trash and can be undone. Only whole-file copies are "
    "found, not a clip cut out of a longer video, and a mirrored or heavily cropped copy "
    "is not matched."
)


def _fmt_resolution(f: dict) -> str:
    return f"{f['width']} x {f['height']}" if f.get("width") else ""


class VideosDialog(QDialog):
    """Lists same-video groups; the caller trashes selected_paths() on accept."""

    def __init__(self, groups: list, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Similar videos")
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
        compare.setToolTip("Play and compare the highlighted files, or every file of a highlighted group")
        compare.clicked.connect(self._compare_selected)
        pick = QPushButton("Select all but the suggested keepers")
        pick.clicked.connect(self._select_non_keepers)
        clear = QPushButton("Clear selection")
        clear.clicked.connect(self._clear)
        for w in (compare, pick, clear):
            row.addWidget(w)
        layout.addLayout(row)

        self._tree = QTreeWidget()
        self._tree.setTextElideMode(Qt.ElideMiddle)  # keep the end of long paths visible
        self._tree.setHeaderLabels(["Video", "Alike", "Length", "Resolution", "Size", "Folder"])
        self._tree.setSelectionMode(QTreeWidget.ExtendedSelection)
        header = self._tree.header()
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        header.setSectionResizeMode(5, QHeaderView.Stretch)
        self._tree.setColumnWidth(0, 380)
        self._tree.itemChanged.connect(lambda *_: self._update_buttons())
        self._tree.itemDoubleClicked.connect(self._on_double_click)
        layout.addWidget(self._tree, stretch=1)

        buttons = QDialogButtonBox()
        self._trash_btn = buttons.addButton("Move selected to Trash...", QDialogButtonBox.AcceptRole)
        buttons.addButton("Close", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._rebuild()

    def _rebuild(self) -> None:
        self._tree.blockSignals(True)
        self._tree.clear()
        for g in self.groups:
            keeper = g["files"][g["keeper"]]
            top = QTreeWidgetItem([f"{keeper['name']}  -  {len(g['files'])} copies  -  "
                                   f"{g['score']:.0%} alike or better", "", "", "", "", ""])
            font = top.font(0)
            font.setBold(True)
            top.setFont(0, font)
            for k, f in enumerate(g["files"]):
                star = k == g["keeper"]
                child = QTreeWidgetItem([
                    ("★ " if star else "") + f["name"],
                    f"{1 - f['bits'] / videos.HASH_BITS:.0%}",
                    _fmt_length(f["duration"]), _fmt_resolution(f), _fmt_size(f["size"]), f["folder"],
                ])
                child.setFlags(child.flags() | Qt.ItemIsUserCheckable)
                child.setCheckState(0, Qt.Unchecked)           # nothing is selected for the user
                child.setData(0, Qt.UserRole, f["path"])
                child.setData(1, Qt.UserRole, star)
                child.setToolTip(0, f["path"] + ("\nSuggested copy to keep" if star else ""))
                if star:
                    kf = child.font(0)
                    kf.setBold(True)
                    child.setFont(0, kf)
                top.addChild(child)
            self._tree.addTopLevelItem(top)
            top.setFirstColumnSpanned(True)  # group title uses the full width
        self._tree.expandAll()
        self._tree.blockSignals(False)
        self._update_buttons()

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
        """Double-click compares the row's whole group side by side."""
        group = item if item.parent() is None else item.parent()
        compare_paths(self, [group.child(i).data(0, Qt.UserRole) for i in range(group.childCount())])
