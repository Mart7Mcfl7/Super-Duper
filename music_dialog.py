"""Review dialog for duplicate music. PySide6 only (no audio packages needed)."""

from __future__ import annotations

import os

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox,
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

import audio

INTRO = (
    "Each group is the same music in several files. 'Identical audio' means the sound "
    "data is byte-for-byte the same (only tags or names differ). 'Same tune' means the "
    "files sound the same (different encoding, bitrate or format) - that is a match by "
    "ear, not by bytes, so listen if you are unsure (double-click plays a file). The "
    "star marks the copy I would keep (lossless first, then higher bitrate, then tagged). "
    "Nothing is selected for you; removed files go to the Trash and can be undone. "
    "Check the album: the same recording on a compilation and on its own album is "
    "normal, and removing one may break an album."
)


def distinct_folder_labels(folders: list[str]) -> list[str]:
    """Folder texts for one group with the shared start removed, so the part that
    differs ("... (2009)" vs "... (2009) - Copy", or a "- Copy" higher up) is what
    you see. A leading "..." marks the removed shared start; a single folder is
    shown in full. The tooltip always holds the full path."""
    if len(set(folders)) < 2:
        return list(folders)
    try:
        common = os.path.commonpath(folders)
    except ValueError:
        return list(folders)
    if common in ("", os.sep):
        return list(folders)
    rels = []
    for f in folders:
        rel = os.path.relpath(f, common)
        rels.append(rel if rel != "." else os.path.basename(common) + " (this level)")
    # Long folder names that share a long start ("Live_Europe" vs "Live_Europe - Copy"):
    # drop the shared characters but keep a little context before the first difference.
    same = 0
    while same < min(len(r) for r in rels) and len({r[same] for r in rels}) == 1:
        same += 1
    cut = same - 10 if same > 14 else 0
    return ["..." + os.sep + ("..." + r[cut:] if cut else r) for r in rels]


def _fmt_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{n} B"


def _fmt_length(seconds: float) -> str:
    seconds = int(round(seconds or 0))
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds else ""


def _fmt_rate(info: dict) -> str:
    if info.get("lossless"):
        return "lossless"
    return f"{info['bitrate']} kbps" if info.get("bitrate") else ""


class MusicDialog(QDialog):
    """Lists duplicate-music groups; the caller trashes selected_paths() on accept."""

    def __init__(self, groups: list, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Duplicate music")
        self.resize(1250, 680)
        self.groups = list(groups)       # plan_trash-compatible: each has "files" with folder/name/size/mtime
        layout = QVBoxLayout(self)
        intro = QLabel(INTRO)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        row = QHBoxLayout()
        row.addWidget(QLabel("Show:"))
        self._filter = QComboBox()
        self._filter.addItems(["All groups", "Identical audio only", "Same tune only"])
        self._filter.currentIndexChanged.connect(self._rebuild)
        row.addWidget(self._filter)
        self._count = QLabel()
        row.addWidget(self._count)
        row.addStretch()
        pick = QPushButton("Select all but the suggested keepers")
        pick.clicked.connect(self._select_non_keepers)
        clear = QPushButton("Clear selection")
        clear.clicked.connect(self._clear)
        row.addWidget(pick)
        row.addWidget(clear)
        layout.addLayout(row)

        self._tree = QTreeWidget()
        self._tree.setTextElideMode(Qt.ElideMiddle)  # keep the end of long paths visible
        self._tree.setHeaderLabels(
            ["File", "Format", "Quality", "Length", "Artist - Title", "Album", "Size", "Folder"]
        )
        header = self._tree.header()
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        header.setSectionResizeMode(7, QHeaderView.Stretch)
        self._tree.setColumnWidth(0, 330)
        self._tree.setColumnWidth(4, 240)
        self._tree.setColumnWidth(5, 170)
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

    def _shown(self) -> list:
        mode = self._filter.currentIndex()
        return [g for g in self.groups
                if mode == 0 or (mode == 1 and g["kind"] == "exact") or (mode == 2 and g["kind"] == "tune")]

    def _rebuild(self) -> None:
        shown = self._shown()
        self._tree.blockSignals(True)
        self._tree.clear()
        for g in shown:
            kind = "identical audio" if g["kind"] == "exact" else f"same tune ({g['score']:.0%} match)"
            top = QTreeWidgetItem([f"{g['title']}  -  {len(g['files'])} files  -  {kind}"] + [""] * 7)
            font = top.font(0)
            font.setBold(True)
            top.setFont(0, font)
            labels = distinct_folder_labels([f["folder"] for f in g["files"]])
            for k, f in enumerate(g["files"]):
                info = f["info"]
                star = "★ " if k == g["keeper"] else ""
                child = QTreeWidgetItem([
                    star + f["name"], info.get("format", ""), _fmt_rate(info),
                    _fmt_length(info.get("duration", 0)),
                    " - ".join(x for x in (info.get("artist"), info.get("title")) if x),
                    info.get("album", ""), _fmt_size(f["size"]), labels[k],
                ])
                child.setFlags(child.flags() | Qt.ItemIsUserCheckable)
                child.setCheckState(0, Qt.Unchecked)          # nothing is selected for the user
                child.setData(0, Qt.UserRole, f["path"])
                child.setData(1, Qt.UserRole, k == g["keeper"])
                child.setToolTip(0, f["path"] + ("\nSuggested copy to keep" if k == g["keeper"] else ""))
                if k == g["keeper"]:
                    kf = child.font(0)
                    kf.setBold(True)
                    child.setFont(0, kf)
                top.addChild(child)
            self._tree.addTopLevelItem(top)
            top.setFirstColumnSpanned(True)  # group title uses the full width
        self._tree.expandAll()
        self._tree.blockSignals(False)
        self._count.setText(f"  {len(shown)} of {len(self.groups)} groups")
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
        """Paths of the ticked rows (only groups currently shown)."""
        return {c.data(0, Qt.UserRole) for c in self._children() if c.checkState(0) == Qt.Checked}

    def selected_has_tune_groups(self) -> bool:
        """True if any ticked file belongs to a 'same tune' (by ear) group."""
        selected = self.selected_paths()
        return any(g["kind"] == "tune" and any(f["path"] in selected for f in g["files"])
                   for g in self.groups)

    def _update_buttons(self) -> None:
        n = len(self.selected_paths())
        self._trash_btn.setEnabled(n > 0)
        self._trash_btn.setText(f"Move selected to Trash ({n})..." if n else "Move selected to Trash...")

    def _on_double_click(self, item, column) -> None:
        """Play the file in the default player (audio files only, never programs)."""
        path = item.data(0, Qt.UserRole)
        if path and audio.is_audio(path) and os.path.isfile(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
