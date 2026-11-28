"""Review dialog for damaged image copies. PySide6 only."""

from __future__ import annotations

import os
from datetime import datetime

from PySide6.QtCore import QSize, QUrl, Qt
from PySide6.QtGui import QDesktopServices, QIcon, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

import thumbs

MAX_THUMB_ROWS = 150  # twin thumbnails are decoded in the GUI thread: keep it small
DEFAULT_TOLERANCE = 5  # percent

INTRO = (
    "These images cannot be opened, and a readable file with the same name and a "
    "similar size exists. They are probably damaged copies, but that is a guess: "
    "the twin may be a different (e.g. edited or compressed) picture. Compare the "
    "twin's thumbnail and double-click either file to open it before you decide. "
    "Nothing is selected for you; removed files go to the Trash and can be undone."
)


def _fmt_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{n} B"


def _twin_icon(path: str):
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid():
        size.scale(QSize(thumbs.THUMB_SIZE, thumbs.THUMB_SIZE), Qt.KeepAspectRatio)
        reader.setScaledSize(size)
    image = reader.read()
    return QIcon(QPixmap.fromImage(image)) if not image.isNull() else None


class DamagedDialog(QDialog):
    """Lists damaged copies; the caller trashes what selected() returns on accept."""

    def __init__(self, findings: list, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Damaged copies")
        self.resize(1150, 620)
        self._all = list(findings)
        self._shown: list = []

        layout = QVBoxLayout(self)
        intro = QLabel(INTRO)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        row = QHBoxLayout()
        row.addWidget(QLabel("Show twins whose size is within"))
        self._tolerance = QSpinBox()
        self._tolerance.setRange(1, 100)
        self._tolerance.setSuffix(" %")
        self._tolerance.setValue(DEFAULT_TOLERANCE)
        self._tolerance.valueChanged.connect(self._rebuild)
        row.addWidget(self._tolerance)
        self._count = QLabel()
        row.addWidget(self._count)
        row.addStretch()
        select_all = QPushButton("Select all shown")
        select_all.clicked.connect(lambda: self._set_all(Qt.Checked))
        clear = QPushButton("Clear selection")
        clear.clicked.connect(lambda: self._set_all(Qt.Unchecked))
        row.addWidget(select_all)
        row.addWidget(clear)
        layout.addLayout(row)

        self._table = QTableWidget(0, 7)
        self._table.setTextElideMode(Qt.ElideMiddle)  # keep the end of long paths visible
        self._table.setHorizontalHeaderLabels(
            ["", "Damaged file (cannot be opened)", "Size", "Modified",
             "Readable twin", "Twin size", "Size gap"]
        )
        self._table.setIconSize(QSize(thumbs.THUMB_SIZE, thumbs.THUMB_SIZE))
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(4, QHeaderView.Stretch)
        self._table.setColumnWidth(0, 30)
        self._table.cellDoubleClicked.connect(self._on_double_click)
        self._table.itemChanged.connect(lambda _i: self._update_buttons())
        layout.addWidget(self._table, stretch=1)

        buttons = QDialogButtonBox()
        self._trash_btn = buttons.addButton(
            "Move selected to Trash...", QDialogButtonBox.AcceptRole
        )
        buttons.addButton("Close", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._rebuild()

    def _rebuild(self) -> None:
        limit = self._tolerance.value() / 100.0
        self._shown = [f for f in self._all if f.gap <= limit]
        self._table.blockSignals(True)
        self._table.setRowCount(0)
        self._table.setRowCount(len(self._shown))
        for r, f in enumerate(self._shown):
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            check.setCheckState(Qt.Unchecked)  # nothing is selected for the user
            self._table.setItem(r, 0, check)
            cells = [
                (1, f.path, Qt.AlignLeft),
                (2, _fmt_size(f.size), Qt.AlignRight),
                (3, datetime.fromtimestamp(f.mtime).strftime("%Y-%m-%d %H:%M"), Qt.AlignLeft),
                (4, f.twin_path, Qt.AlignLeft),
                (5, _fmt_size(f.twin_size), Qt.AlignRight),
                (6, f"{f.gap:.1%}", Qt.AlignRight),
            ]
            for col, text, align in cells:
                item = QTableWidgetItem(text)
                item.setToolTip(text if col in (1, 4) else "")
                item.setTextAlignment(int(align | Qt.AlignVCenter))
                self._table.setItem(r, col, item)
            if r < MAX_THUMB_ROWS:
                icon = _twin_icon(f.twin_path)
                if icon is not None:
                    self._table.item(r, 4).setIcon(icon)
            self._table.setRowHeight(r, thumbs.THUMB_SIZE + 6 if r < MAX_THUMB_ROWS else 28)
        self._table.blockSignals(False)
        self._count.setText(f"  {len(self._shown)} shown of {len(self._all)} found")
        self._update_buttons()

    def _set_all(self, state) -> None:
        self._table.blockSignals(True)
        for r in range(self._table.rowCount()):
            self._table.item(r, 0).setCheckState(state)
        self._table.blockSignals(False)
        self._update_buttons()

    def selected(self) -> list:
        """The findings whose checkbox is ticked (only rows currently shown)."""
        return [
            f for r, f in enumerate(self._shown)
            if self._table.item(r, 0).checkState() == Qt.Checked
        ]

    def _update_buttons(self) -> None:
        n = len(self.selected())
        self._trash_btn.setEnabled(n > 0)
        self._trash_btn.setText(f"Move selected to Trash ({n})..." if n else "Move selected to Trash...")

    def _on_double_click(self, row: int, column: int) -> None:
        """Open the damaged file (column 1) or its twin (column 4) to compare them."""
        if not 0 <= row < len(self._shown) or column not in (1, 4):
            return
        f = self._shown[row]
        path = f.path if column == 1 else f.twin_path
        if os.path.isfile(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
