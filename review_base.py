"""Shared base for the four review dialogs (music, pictures, 3D models, videos). PySide6 only.

All four build a QTreeWidget of group -> file rows with one checkbox per row, start with
NOTHING pre-selected, star the suggested keeper, and hand the caller the ticked paths
through selected_paths(). The caller plans the trash run itself: trashing now runs
threaded (MainWindow._run_trash_plan), so a dialog must never assume the files are
gone when it returns - it only reports what the user ticked.

Subclass contract: create self._tree (a QTreeWidget) and self._trash_btn (a QPushButton)
BEFORE the first rebuild, give every file row

  * data(0, Qt.UserRole) = its path,
  * data(1, Qt.UserRole) = True for the suggested keeper,
  * Qt.ItemIsUserCheckable and an initial Qt.Unchecked state,

then call self._update_buttons() once the tree is built (rebuilds block signals, so
the explicit call is what enables the button).
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog

from compare_dialog import compare_paths, paths_from_selection


class ReviewDialog(QDialog):
    """Selection plumbing the four review dialogs share: keeper rule, clear, buttons."""

    # --- selection over the tree ---

    def _children(self):
        """Every file row: the children of every top-level item (tier headers have none)."""
        for i in range(self._tree.topLevelItemCount()):
            top = self._tree.topLevelItem(i)
            for j in range(top.childCount()):
                yield top.child(j)

    def _select_non_keepers(self) -> None:
        """Tick everything except the suggested keepers (the keeper rule)."""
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
        """Paths of the ticked rows (only the groups currently shown)."""
        return {c.data(0, Qt.UserRole) for c in self._children() if c.checkState(0) == Qt.Checked}

    def _update_buttons(self) -> None:
        n = len(self.selected_paths())
        self._trash_btn.setEnabled(n > 0)
        self._trash_btn.setText(f"Move selected to Trash ({n})..." if n else "Move selected to Trash...")

    # --- compare view ---

    def _compare_selected(self) -> None:
        compare_paths(self, paths_from_selection(self._tree, Qt.UserRole))


if __name__ == "__main__":
    # Self-test: the smallest legal subclass exercises the whole contract.
    import sys

    from PySide6.QtWidgets import QApplication, QPushButton, QTreeWidget, QTreeWidgetItem

    app = QApplication.instance() or QApplication(sys.argv)

    class _Stub(ReviewDialog):
        """One group with one suggested keeper and two copies."""

        def __init__(self) -> None:
            super().__init__()
            self._tree = QTreeWidget()
            self._trash_btn = QPushButton("Move selected to Trash...")
            top = QTreeWidgetItem(["group"])
            for path, keeper in (("/a", True), ("/b", False), ("/c", False)):
                child = QTreeWidgetItem([path])
                child.setFlags(child.flags() | Qt.ItemIsUserCheckable)
                child.setCheckState(0, Qt.Unchecked)  # nothing is pre-selected
                child.setData(0, Qt.UserRole, path)
                child.setData(1, Qt.UserRole, keeper)
                top.addChild(child)
            self._tree.addTopLevelItem(top)
            self._update_buttons()  # the contract: once the tree is built, sync the button

    d = _Stub()
    assert d.selected_paths() == set(), "nothing may be pre-selected"
    assert not d._trash_btn.isEnabled() and d._trash_btn.text() == "Move selected to Trash..."
    d._select_non_keepers()
    assert d.selected_paths() == {"/b", "/c"}, d.selected_paths()
    assert d._trash_btn.isEnabled() and d._trash_btn.text() == "Move selected to Trash (2)..."
    d._clear()
    assert d.selected_paths() == set() and not d._trash_btn.isEnabled(), "clear resets both"
    print("review_base self-test OK")