"""Review dialog for archive matches (archives.find_archive_matches). PySide6 only.

Tab 1 lists what can be trashed, every match checked byte for byte:
  * "Already unpacked": the archive row can be ticked; the rows under it say
    where its files are (they are never ticked here).
  * "Same files": archives holding exactly the same files; the suggested
    keeper is starred and every copy can be ticked (one always stays).
  * "Inside a bigger archive": the smaller archive can be ticked; the bigger
    one is shown and never ticked here.
Tab 2 lists partial overlaps (hints only, nothing to tick) and tab 3 the
archives that could not be checked, with the reason.
Nothing is pre-selected. The caller trashes selected_paths() of `groups`.
"""

from __future__ import annotations

import os
from collections import Counter

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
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

import archives
from review_base import ReviewDialog
from util import format_size

INTRO = (
    "Archives (.zip, .rar, .7z) whose files you already have elsewhere. Every match here "
    "was checked byte for byte: each file inside the archive was unpacked in memory "
    "and compared with its copy. Only whole archives can go to the Trash; loose files "
    "are never selected here. Nothing is selected for you, and removed files go to "
    "the Trash and can be restored with Undo."
)

_HEADINGS = {
    "extracted": "Already unpacked",
    "same": "Same files",
    "inside": "Inside a bigger archive",
}


def _path(rec: dict) -> str:
    return os.path.join(rec["folder"], rec["name"])


class ArchivesDialog(ReviewDialog):
    """Review archive matches; groups + selected_paths() feed the trash plan."""

    def __init__(self, result: dict, parent=None, prefer_remove=None) -> None:
        """prefer_remove(path) -> bool marks copies a "Prefer to remove" folder rule covers."""
        super().__init__(parent)
        self.setWindowTitle("Inside archives")
        self.resize(1150, 680)
        self._prefer_remove = prefer_remove or (lambda _p: False)
        self.groups = archives.trash_groups(result)

        layout = QVBoxLayout(self)
        intro = QLabel(INTRO)
        intro.setWordWrap(True)
        layout.addWidget(intro)
        summary = (
            f"{result['archives']} archives found, {result['checked']} could be checked. "
            f"{len(result['extracted'])} already unpacked, {len(result['same'])} groups with the "
            f"same files, {len(result['inside'])} inside a bigger archive."
        )
        if result.get("note"):
            summary += "\n" + result["note"]
        self._summary = QLabel(summary)
        self._summary.setWordWrap(True)
        layout.addWidget(self._summary)

        tabs = QTabWidget()
        layout.addWidget(tabs, stretch=1)

        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(["Name", "Size", "Folder"])
        self._tree.setTextElideMode(Qt.ElideMiddle)
        header = self._tree.header()
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        header.setStretchLastSection(True)
        self._tree.setColumnWidth(0, 420)
        self._tree.setColumnWidth(1, 90)
        self._tree.itemChanged.connect(lambda *_: self._update_buttons())
        self._tree.itemDoubleClicked.connect(self._open_item)
        tabs.addTab(self._tree, f"Can be removed ({len(self.groups)})")

        self._partial = QTreeWidget()
        self._partial.setHeaderLabels(["Archives sharing files", "Shared", "Size shared"])
        self._partial.setTextElideMode(Qt.ElideMiddle)
        self._partial.setColumnWidth(0, 700)
        tabs.addTab(self._partial, f"Partly the same ({len(result['partial'])})")

        self._problems = QTreeWidget()
        self._problems.setHeaderLabels(["Archive", "Why it was not checked"])
        self._problems.setTextElideMode(Qt.ElideMiddle)
        self._problems.setColumnWidth(0, 700)
        problems = list(result["problems"]) + [(p, f"check failed: {why}") for p, why in result["failed"]]
        tabs.addTab(self._problems, f"Could not check ({len(problems)})")

        row = QHBoxLayout()
        suggest = QPushButton("Select suggested")
        suggest.setToolTip("Tick every archive that can go, keeping the starred copy of "
                           "each 'Same files' group.")
        suggest.clicked.connect(self._select_non_keepers)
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

        self._build_main()
        self._build_partial(result["partial"])
        self._build_problems(problems)
        self._update_buttons()

    # --- tree building ---

    def _file_row(self, rec: dict, choosable: bool, keeper: bool, label: str = "") -> QTreeWidgetItem:
        path = _path(rec)
        item = QTreeWidgetItem([(("★ " if keeper and choosable else "") + rec["name"] + label),
                                format_size(rec["size"]), rec["folder"]])
        item.setToolTip(0, path)
        item.setToolTip(2, path)
        item.setData(2, Qt.UserRole, path)          # for double-click
        if choosable:
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(0, Qt.Unchecked)       # nothing is pre-selected
            item.setData(0, Qt.UserRole, path)
            item.setData(1, Qt.UserRole, keeper)
        else:
            item.setFlags(item.flags() & ~Qt.ItemIsUserCheckable)
            item.setData(1, Qt.UserRole, True)        # never ticked by "Select suggested"
            font = item.font(0)
            font.setItalic(True)
            for col in range(3):
                item.setFont(col, font)
        return item

    def _keeper(self, group: dict) -> str:
        """Suggested keeper of a 'same' group: outside 'Prefer to remove' folders, oldest."""
        return min(group["files"], key=lambda r: (bool(self._prefer_remove(_path(r))),
                                                  r["mtime"], _path(r)))

    def _build_main(self) -> None:
        self._tree.blockSignals(True)
        self._tree.clear()
        for g in self.groups:
            kind = g["kind"]
            if kind == "extracted":
                archive, covers = g["files"][0], g["files"][1:]
                title = (f"{_HEADINGS[kind]}: {archive['name']}  -  {format_size(archive['size'])}"
                         f"  -  every file is already on disk")
                top = QTreeWidgetItem([title])
                top.addChild(self._file_row(archive, True, False))
                for folder, n in sorted(Counter(c["folder"] for c in covers).items()):
                    info = QTreeWidgetItem([f"{n} of its files are in", "", folder])
                    info.setFlags(info.flags() & ~Qt.ItemIsUserCheckable)
                    info.setData(1, Qt.UserRole, True)
                    info.setData(2, Qt.UserRole, folder)
                    info.setToolTip(2, folder)
                    top.addChild(info)
            elif kind == "same":
                keeper = self._keeper(g)
                title = (f"{_HEADINGS[kind]}: {len(g['files'])} archives hold exactly the same "
                         f"files (names inside may differ)")
                top = QTreeWidgetItem([title])
                for rec in g["files"]:
                    top.addChild(self._file_row(rec, True, rec is keeper))
            else:
                archive, kept = g["files"][0], g["files"][1:]
                title = (f"{_HEADINGS[kind]}: {archive['name']}  -  all its files are also in "
                         f"{kept[0]['name']}")
                top = QTreeWidgetItem([title])
                top.addChild(self._file_row(archive, True, False))
                for rec in kept:
                    top.addChild(self._file_row(rec, False, True, "   (bigger archive, kept)"))
            self._tree.addTopLevelItem(top)
            top.setFirstColumnSpanned(True)
        self._tree.expandAll()
        self._tree.blockSignals(False)

    def _build_partial(self, partial: list) -> None:
        for x in partial:
            top = QTreeWidgetItem([
                f"{x['a']['name']}  +  {x['b']['name']}",
                f"{x['shared']} files",
                format_size(x["shared_bytes"]),
            ])
            top.setToolTip(0, "Matched by size and checksum only (not checked byte for byte). "
                              "For information: open both and decide yourself.")
            for rec, n in ((x["a"], x["files_a"]), (x["b"], x["files_b"])):
                child = QTreeWidgetItem([f"{rec['name']}   ({n} files of 4 KB or more)",
                                         format_size(rec["size"]), rec["folder"]])
                child.setData(2, Qt.UserRole, _path(rec))
                child.setToolTip(0, _path(rec))
                top.addChild(child)
            self._partial.addTopLevelItem(top)
        self._partial.itemDoubleClicked.connect(self._open_item)

    def _build_problems(self, problems: list) -> None:
        for path, why in problems:
            item = QTreeWidgetItem([path, why])
            item.setToolTip(0, path)
            item.setData(2, Qt.UserRole, path)
            self._problems.addTopLevelItem(item)
        self._problems.itemDoubleClicked.connect(self._open_item)

    def _open_item(self, item, _column=None) -> None:
        """Double-click: open the file (or folder) in the default app."""
        path = item.data(2, Qt.UserRole)
        if path and os.path.exists(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))


if __name__ == "__main__":
    import sys
    import tempfile
    import zipfile

    from PySide6.QtWidgets import QApplication

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from scanner import scan

    app = QApplication.instance() or QApplication(sys.argv)
    with tempfile.TemporaryDirectory() as td:
        td = os.path.realpath(td)

        def put(rel, data):
            p = os.path.join(td, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, "wb").write(data)
            return p

        def zipped(rel, files):
            p = os.path.join(td, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as zf:
                for n, d in files.items():
                    zf.writestr(n, d)
            return p

        A, B, C, D, E = (os.urandom(n) for n in (9000, 8000, 7000, 6000, 5000))
        pack = zipped("_to sort/pack.zip", {"a": A, "b": B})
        put("Parts/a.stl", A)
        put("Parts/b.stl", B)
        copy = zipped("Elsewhere/pack copy.zip", {"a": A, "b": B})       # also unpacked
        small = zipped("x/small.zip", {"c": C})
        big = zipped("x/big.zip", {"c": C, "d": D})
        big_copy = zipped("_to sort/big again.zip", {"d": D, "c": C})
        e1 = zipped("_to sort/e.zip", {"e": E})
        e2 = zipped("Kept/e.zip", {"e": E})
        entries, _ = scan([td], set())
        result = archives.find_archive_matches(entries, None, tool=False)
        d = ArchivesDialog(result, prefer_remove=lambda p: "_to sort" in p)
        assert d.selected_paths() == set(), "nothing may be pre-selected"
        assert not d._trash_btn.isEnabled()
        kinds = sorted(g["kind"] for g in d.groups)
        assert kinds == ["extracted", "extracted", "inside", "same", "same"], kinds
        same_e = next(g for g in d.groups if g["kind"] == "same" and g["title"] == "e.zip")
        assert _path(d._keeper(same_e)) == e2, "the copy outside _to sort is the keeper"
        # "Select suggested": unpacked archives + small.zip + non-keepers; loose files
        # and kept containers never; and the trash plan must accept the selection
        d._select_non_keepers()
        sel = d.selected_paths()
        assert {pack, copy, small, e1} <= sel and e2 not in sel, sel
        assert len({big, big_copy} & sel) == 1, "one copy of the bigger archive stays"
        assert not any(p.startswith(os.path.join(td, "Parts")) for p in sel)
        import cleanup
        plan, problems = cleanup.plan_trash(d.groups, sel)
        assert problems == [], problems
        assert {p["path"] for p in plan} == sel
        d._clear()
        assert d.selected_paths() == set() and not d._trash_btn.isEnabled()
    print("archives_dialog self-test OK")
