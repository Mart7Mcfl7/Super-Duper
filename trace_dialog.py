"""Dialogs for the usage trace and the safe list. PySide6 only."""

from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

import tracing

CAVEAT = (
    "No evidence does NOT prove a file is unused: references inside binaries, "
    "databases or archives, names built at run time and other users' programs "
    "cannot be seen."
)

_STRENGTH_TEXT = {
    "hard": "IN USE",
    "fuzzy": "possibly used",
    "info": "info",
    "none": "no evidence",
}


class TraceResultsDialog(QDialog):
    """Shows what was found for each traced file and offers to safe-list it."""

    def __init__(self, results: dict, notes: list, roots: list,
                 protect_folders: bool, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Usage trace")
        self.resize(900, 520)
        self._results = results
        self._roots = roots
        self._protect_folders = protect_folders

        layout = QVBoxLayout(self)
        counts = {"hard": 0, "fuzzy": 0, "info": 0, "none": 0}
        for evidence in results.values():
            counts[tracing.strongest(evidence)] += 1
        self._summary = QLabel(
            f"{len(results)} files traced: {counts['hard']} in use, "
            f"{counts['fuzzy']} possibly used, {counts['none'] + counts['info']} "
            "with no evidence of use."
        )
        layout.addWidget(self._summary)
        how = QLabel(
            "<b>Safe list:</b> files on it are kept and can never be moved to the "
            "Trash. <b>No row highlighted:</b> Add to safe list adds every file "
            "where evidence of use was found. <b>Highlight rows</b> (Ctrl/Shift-click "
            "for several) to add just those files yourself, even when no evidence "
            "was found."
        )
        how.setWordWrap(True)
        layout.addWidget(how)

        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(["File", "Result", "Evidence"])
        header = self._tree.header()
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        self._tree.setColumnWidth(0, 360)
        order = {"hard": 0, "fuzzy": 1, "info": 2, "none": 3}
        for path in sorted(results, key=lambda p: (order[tracing.strongest(results[p])], p)):
            evidence = results[path]
            level = tracing.strongest(evidence)
            top = QTreeWidgetItem(
                [path, _STRENGTH_TEXT[level], tracing.summarize(evidence)]
            )
            top.setToolTip(0, path)
            for e in evidence:
                child = QTreeWidgetItem(
                    ["", _STRENGTH_TEXT.get(e["strength"], e["strength"]), e["detail"]]
                )
                top.addChild(child)
            self._tree.addTopLevelItem(top)
        self._tree.setSelectionMode(QTreeWidget.ExtendedSelection)
        self._tree.itemSelectionChanged.connect(self._refresh_preview)
        layout.addWidget(self._tree, stretch=1)

        for note in notes:
            label = QLabel("Note: " + note)
            label.setWordWrap(True)
            layout.addWidget(label)
        caveat = QLabel(CAVEAT)
        caveat.setWordWrap(True)
        layout.addWidget(caveat)

        self._preview = QLabel()
        layout.addWidget(self._preview)

        buttons = QDialogButtonBox()
        self._add_btn = buttons.addButton("Add to safe list", QDialogButtonBox.AcceptRole)
        buttons.addButton("Close", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._refresh_preview()  # after the Add button exists

    def highlighted_files(self) -> set:
        """Files whose rows are highlighted (a highlighted evidence row = its file)."""
        files = set()
        for item in self._tree.selectedItems():
            top = item.parent() or item
            files.add(top.text(0))
        return files

    def entries(self) -> tuple[set, set]:
        """(files, folders) that 'Add to safe list' would protect.

        Highlighted rows win: exactly those files, whether or not evidence was
        found (the user's own choice). With nothing highlighted, everything with
        evidence of use is added, as before.
        """
        chosen = self.highlighted_files()
        if chosen:
            return chosen, set()
        return tracing.safe_entries(self._results, self._roots, self._protect_folders)

    def _refresh_preview(self) -> None:
        files, folders = self.entries()
        if self.highlighted_files():
            self._preview.setText(
                f"Adding the {len(files)} highlighted file(s) to the safe list "
                "(they can no longer be moved to the Trash)."
            )
            self._add_btn.setText("Add highlighted to safe list")
        else:
            self._preview.setText(
                f"Adding to the safe list protects {len(files)} files and "
                f"{len(folders)} folders (they can no longer be moved to the Trash). "
                "Highlight rows to choose files yourself."
            )
            self._add_btn.setText("Add to safe list")
        self._add_btn.setEnabled(bool(files or folders))


class SafeListDialog(QDialog):
    """View and edit the safe list (auto-added files and folders)."""

    def __init__(self, files, folders, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Safe list")
        self.resize(760, 420)
        layout = QVBoxLayout(self)
        info = QLabel(
            "Files and folders here are PROTECTED: they can never be moved to the "
            "Trash. They were added after a usage trace found evidence of use. "
            "Remove an entry to allow trashing it again."
        )
        info.setWordWrap(True)
        layout.addWidget(info)
        self._list = QListWidget()
        self._list.setSelectionMode(QListWidget.ExtendedSelection)
        for folder in sorted(folders):
            self._add("folder", folder)
        for path in sorted(files):
            self._add("file", path)
        layout.addWidget(self._list, stretch=1)

        row = QHBoxLayout()
        remove = QPushButton("Remove selected")
        remove.clicked.connect(self._remove_selected)
        clear = QPushButton("Clear all")
        clear.clicked.connect(self._list.clear)
        row.addWidget(remove)
        row.addWidget(clear)
        row.addStretch()
        layout.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _add(self, kind: str, path: str) -> None:
        item = QListWidgetItem(f"[{kind}]  {path}")
        item.setData(Qt.UserRole, (kind, path))
        if not os.path.exists(path):
            item.setToolTip("This path no longer exists")
        self._list.addItem(item)

    def _remove_selected(self) -> None:
        for item in self._list.selectedItems():
            self._list.takeItem(self._list.row(item))

    def result(self) -> tuple[set, set]:
        """(files, folders) remaining in the list."""
        files, folders = set(), set()
        for i in range(self._list.count()):
            kind, path = self._list.item(i).data(Qt.UserRole)
            (folders if kind == "folder" else files).add(path)
        return files, folders
