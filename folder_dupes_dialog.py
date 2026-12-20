"""Review dialog for duplicate folders (folder_dupes.find_folder_matches). PySide6 only.

Tab 1 lists the folders whose every file has an identical copy outside them; a
folder row can be ticked, the rows under it say where the copies are. Tab 2 lists
folders that share files but also hold files of their own: keep both, nothing to
tick. Ticking two folders that would together take the last copy of a file (the
same pack twice, say) is refused on the spot. Nothing is pre-selected.

The caller trashes selected_paths() (every file in the ticked folders) of `groups`
through the usual plan (cleanup.plan_trash checks again that one copy of every
group stays), then removes the folders left empty (selected_folders()).
"""

from __future__ import annotations

import os

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QBrush, QColor, QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

import folder_dupes
from util import format_size

INTRO = (
    "Folders whose every file also exists, byte for byte, somewhere outside them: "
    "moving such a folder to the Trash loses nothing. It uses the verified results, "
    "and the folders were listed again on disk, so files that are in no group "
    "(unique files, empty files, links) count too: a folder holding any of them is "
    "not offered. Nothing is selected for you. The files go to the Trash and can be "
    "restored with Undo; the folders left empty are then removed."
)

PARTIAL_INTRO = (
    "These folders share files with another folder but also hold files of their own. "
    "Keep both: removing either would lose something. For information only."
)

MAX_PARTNERS = 6   # "copies are in" rows shown under a folder


class FolderDupesDialog(QDialog):
    """Review duplicate folders; groups + selected_paths() feed the trash plan."""

    def __init__(self, result: dict, groups: list, roots, parent=None, prefer_remove=None) -> None:
        """prefer_remove(path) -> bool marks folders a "Prefer to remove" rule covers."""
        super().__init__(parent)
        self.setWindowTitle("Duplicate folders")
        self.resize(1150, 680)
        self.result = result
        self.groups = groups
        self._roots = [os.path.normpath(r) for r in roots]
        self._prefer_remove = prefer_remove or (lambda _p: False)

        layout = QVBoxLayout(self)
        intro = QLabel(INTRO)
        intro.setWordWrap(True)
        layout.addWidget(intro)
        complete, partial = result["complete"], result["partial"]
        summary = (f"{result['checked']} folders checked: {len(complete)} are complete copies "
                   f"({format_size(sum(r['size'] for r in complete))}), {len(partial)} only partly "
                   f"shared.")
        if result["problems"]:
            summary += f" {len(result['problems'])} items could not be read (their folders are not offered)."
        layout.addWidget(QLabel(summary))

        tabs = QTabWidget()
        layout.addWidget(tabs, stretch=1)

        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(["Folder", "Files", "Size", "Copies are in"])
        self._tree.setTextElideMode(Qt.ElideMiddle)
        header = self._tree.header()
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        header.setStretchLastSection(True)
        self._tree.setColumnWidth(0, 520)
        self._tree.setColumnWidth(1, 60)
        self._tree.setColumnWidth(2, 90)
        self._tree.itemChanged.connect(lambda *_: self._update_buttons())
        self._tree.itemDoubleClicked.connect(self._open_item)
        tabs.addTab(self._tree, f"Complete copies ({len(complete)})")

        partial_page = QTreeWidget()
        partial_page.setHeaderLabels(["Folder", "Shared", "Own files", "Shares with"])
        partial_page.setTextElideMode(Qt.ElideMiddle)
        partial_page.setColumnWidth(0, 520)
        partial_page.setToolTip(PARTIAL_INTRO)
        partial_page.itemDoubleClicked.connect(self._open_item)
        self._partial = partial_page
        tabs.addTab(partial_page, f"Partly shared - keep both ({len(partial)})")

        self._warning = QLabel()
        self._warning.setWordWrap(True)
        self._warning.setStyleSheet("color: #b00020;")
        self._warning.hide()
        layout.addWidget(self._warning)

        row = QHBoxLayout()
        suggest = QPushButton("Select suggested")
        suggest.setToolTip(
            "Tick every folder that can go, biggest first, never two that would take the last "
            "copy of a file. Of two folders holding the same files the one in a 'Prefer to "
            "remove' folder goes, else the one with the longer path.")
        suggest.clicked.connect(self._select_suggested)
        clear = QPushButton("Clear selection")
        clear.clicked.connect(self._clear)
        row.addWidget(suggest)
        row.addWidget(clear)
        row.addStretch()
        layout.addLayout(row)

        buttons = QDialogButtonBox()
        self._trash_btn = buttons.addButton("Move selected to Trash...", QDialogButtonBox.AcceptRole)
        buttons.addButton("Close", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._build_complete()
        self._build_partial()
        self._update_buttons()

    # --- tree building ---

    def _rel(self, folder: str) -> str:
        """The folder relative to its scan folder (the full path is in the tooltip)."""
        for r in self._roots:
            if folder.startswith(r.rstrip(os.sep) + os.sep):
                return os.path.relpath(folder, r)
        return folder

    def _where(self, row: dict) -> str:
        if row["identical_to"]:
            return "identical folder: " + self._rel(row["identical_to"])
        if len(row["partners"]) == 1:
            return "all in " + self._rel(row["partners"][0][0])
        return f"spread over {len(row['partners'])} folders"

    def _info(self, text: str, path: str, count: str = "") -> QTreeWidgetItem:
        item = QTreeWidgetItem(["", count, "", text])
        item.setFlags(item.flags() & ~Qt.ItemIsUserCheckable)
        item.setData(3, Qt.UserRole, path)
        item.setToolTip(3, path)
        return item

    def _build_complete(self) -> None:
        self._tree.blockSignals(True)
        self._tree.clear()
        for row in self.result["complete"]:
            folder = row["folder"]
            top = QTreeWidgetItem([self._rel(folder), str(row["count"]), format_size(row["size"]),
                                   self._where(row)])
            top.setFlags(top.flags() | Qt.ItemIsUserCheckable)
            top.setCheckState(0, Qt.Unchecked)            # nothing is pre-selected
            top.setData(0, Qt.UserRole, folder)
            top.setData(3, Qt.UserRole, folder)
            top.setToolTip(0, folder)
            top.setTextAlignment(1, Qt.AlignRight)
            top.setTextAlignment(2, Qt.AlignRight)
            for where, n in row["partners"][:MAX_PARTNERS]:
                top.addChild(self._info(where, where, f"{n}"))
            if len(row["partners"]) > MAX_PARTNERS:
                rest = len(row["partners"]) - MAX_PARTNERS
                top.addChild(self._info(f"... and {rest} more folders", ""))
            self._tree.addTopLevelItem(top)
        self._tree.blockSignals(False)

    def _build_partial(self) -> None:
        for row in self.result["partial"]:
            folder = row["folder"]
            top = QTreeWidgetItem([self._rel(folder), str(row["shared"]), str(row["unshared"]),
                                   ", ".join(self._rel(w) for w, _n in row["partners"][:3])
                                   + (" ..." if len(row["partners"]) > 3 else "")])
            top.setToolTip(0, folder)
            top.setData(3, Qt.UserRole, folder)
            for path, why in row["blockers"]:
                child = QTreeWidgetItem([os.path.relpath(path, folder), "", "", why])
                child.setToolTip(0, path)
                child.setData(3, Qt.UserRole, path)
                top.addChild(child)
            self._partial.addTopLevelItem(top)

    # --- selection ---

    def _rows(self):
        for i in range(self._tree.topLevelItemCount()):
            yield self._tree.topLevelItem(i)

    def selected_folders(self) -> list:
        return [t.data(0, Qt.UserRole) for t in self._rows() if t.checkState(0) == Qt.Checked]

    def selected_paths(self) -> set:
        """Every file in the ticked folders (what goes to the Trash)."""
        return folder_dupes.selected_files(self.result, self.selected_folders())

    def conflicts(self) -> dict:
        return folder_dupes.check_selection(self.result, self.selected_folders())

    def _clear(self) -> None:
        self._tree.blockSignals(True)
        for t in self._rows():
            t.setCheckState(0, Qt.Unchecked)
        self._tree.blockSignals(False)
        self._update_buttons()

    def _select_suggested(self) -> None:
        """Biggest first; a folder is added only if the selection stays safe."""
        rows = {r["folder"]: r for r in self.result["complete"]}

        def preference(folder):
            # copies of each other have the same size, so among equals the one in a
            # "Prefer to remove" folder is tried first, then the one with the longer path
            return (-rows[folder]["size"], not self._prefer_remove(folder), -len(folder), folder)

        chosen = []
        for folder in sorted(rows, key=preference):
            if not folder_dupes.check_selection(self.result, chosen + [folder]):
                chosen.append(folder)
        chosen = set(chosen)
        self._tree.blockSignals(True)
        for t in self._rows():
            t.setCheckState(0, Qt.Checked if t.data(0, Qt.UserRole) in chosen else Qt.Unchecked)
        self._tree.blockSignals(False)
        self._update_buttons()

    def _update_buttons(self) -> None:
        bad = self.conflicts()
        red = QBrush(QColor("#b00020"))
        for t in self._rows():
            brush = red if t.data(0, Qt.UserRole) in bad else QBrush()
            for col in range(4):
                t.setForeground(col, brush)
        if bad:
            files = sum(len(v) for v in bad.values())
            names = ", ".join(self._rel(f) for f in sorted(bad)[:4])
            self._warning.setText(
                f"These ticked folders would take the last copy of {files} files with them: "
                f"{names}. Untick one of them.")
            self._warning.show()
        else:
            self._warning.hide()
        folders = self.selected_folders()
        n = len(folders)
        self._trash_btn.setEnabled(n > 0 and not bad)
        size = sum(r["size"] for r in self.result["complete"] if r["folder"] in set(folders))
        self._trash_btn.setText(f"Move {n} folders to Trash ({format_size(size)})..." if n
                                else "Move selected to Trash...")

    def _open_item(self, item, _column=None) -> None:
        """Double-click: open the folder (or file) in the default app."""
        path = item.data(3, Qt.UserRole)
        if path and os.path.exists(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))


if __name__ == "__main__":
    import shutil
    import sys
    import tempfile

    from PySide6.QtWidgets import QApplication

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import cleanup

    app = QApplication.instance() or QApplication(sys.argv)
    td = os.path.realpath(tempfile.mkdtemp())
    try:
        lib = os.path.join(td, "lib")

        def put(rel, data):
            p = os.path.join(lib, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, "wb").write(data)
            return p

        A, B, C, D = (os.urandom(n) for n in (900, 800, 700, 600))
        put("Knight/a.stl", A); put("Knight/b.stl", B)
        put("_to sort/Knight/a.stl", A); put("_to sort/Knight/b.stl", B)   # the same pack twice
        put("Big/c.stl", C); put("Big/d.stl", D); put("Small/c.stl", C)    # Small inside Big
        put("Mixed/c.stl", C); put("Mixed/own.stl", os.urandom(500))      # partly shared
        put("Mixed/d.stl", D)
        put("Big/own.stl", os.urandom(400)); put("_to sort/other.stl", os.urandom(300))
        groups = []
        for data in (A, B, C, D):
            paths = [os.path.join(d, f) for d, _s, fs in os.walk(lib) for f in fs
                     if open(os.path.join(d, f), "rb").read() == data]
            groups.append({"title": "", "size": len(data), "files": [
                {"name": os.path.basename(p), "folder": os.path.dirname(p), "size": len(data),
                 "mtime": os.path.getmtime(p)} for p in paths]})
        result = folder_dupes.find_folder_matches(groups, [lib])
        d = FolderDupesDialog(result, groups, [lib], prefer_remove=lambda p: "_to sort" in p)
        rels = sorted(d._rel(r["folder"]) for r in result["complete"])
        assert rels == ["Knight", "Small", "_to sort/Knight"], rels
        partial = sorted(d._partial.topLevelItem(i).text(0) for i in range(d._partial.topLevelItemCount()))
        assert "Mixed" in partial and "Big" in partial, partial
        assert d.selected_paths() == set() and not d._trash_btn.isEnabled(), "nothing pre-selected"

        # ticking both identical packs is refused on the spot
        for t in d._rows():
            if t.text(0).endswith("Knight"):
                t.setCheckState(0, Qt.Checked)
        assert d.conflicts() and not d._trash_btn.isEnabled() and not d._warning.isHidden()
        d._clear()
        assert not d.conflicts() and d._warning.isHidden()

        # Select suggested: the _to sort copy goes, the other stays; Small goes too
        d._select_suggested()
        chosen = sorted(d._rel(f) for f in d.selected_folders())
        assert chosen == ["Small", "_to sort/Knight"], chosen
        assert d._trash_btn.isEnabled() and "2 folders" in d._trash_btn.text()
        plan, problems = cleanup.plan_trash(groups, d.selected_paths())
        assert problems == [] and len(plan) == 3, (problems, plan)
        print("folder_dupes_dialog self-test OK")
    finally:
        shutil.rmtree(td, ignore_errors=True)
