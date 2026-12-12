"""Side-by-side compare view: the copies of one file next to each other. PySide6 only.

Each copy gets a full preview panel (large picture or video player, facts), so you
can look at, or play, the candidates together and decide which one to keep. Facts
that differ between the copies are highlighted. Nothing here changes any file.
"""

from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QVBoxLayout, QWidget,
)

from preview_panel import PreviewPanel

MAX_PANES = 4
# A pane that never reports 'started' (a broken file errors out instead of playing) must
# not keep exclusivity suppressed forever: after this long the bulk start gives up waiting.
BULK_START_TIMEOUT_MS = 2500
# Facts worth highlighting when copies differ (the folder always differs, so it is left out).
COMPARE_FACTS = ("Type", "Extension", "Size", "Dimensions", "Model", "Duration", "Video", "Audio",
                 "Modified")

INTRO = (
    "Orange facts differ between the copies. Press play on each (or 'Play all') to "
    "compare by eye and ear; by default only one plays at a time. Nothing is changed here."
)


class CompareDialog(QDialog):
    """Shows up to MAX_PANES files side by side. Read-only."""

    def __init__(self, paths: list, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Compare {len(paths[:MAX_PANES])} files")
        self.resize(min(1500, 380 * len(paths[:MAX_PANES]) + 80), 780)
        self._bulk = False  # True while several players are on their way up together
        # Qt multimedia delivers 'started' asynchronously, so 'Play all' has to keep the
        # one-at-a-time rule suppressed until EVERY pane that is not already playing has
        # reported started - pausing on the first one would pause the rest before they
        # even begin. _bulk_pending tracks who is still to come; the one-shot timer is
        # the bounded fallback for a pane that never starts.
        self._bulk_pending: set = set()
        self._bulk_timer = QTimer(self)
        self._bulk_timer.setSingleShot(True)
        self._bulk_timer.timeout.connect(self._end_bulk)

        layout = QVBoxLayout(self)
        intro = QLabel(INTRO)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        bar = QHBoxLayout()
        play = QPushButton("Play all")
        play.setToolTip("Start every copy at once (for example to compare two videos side by side)")
        play.clicked.connect(self._play_all)
        pause = QPushButton("Pause all")
        pause.clicked.connect(self._pause_all)
        restart = QPushButton("Restart all")
        restart.setToolTip("Rewind every copy to the start and play them together")
        restart.clicked.connect(self._restart_all)
        self._exclusive = QCheckBox("Only one plays at a time")
        self._exclusive.setChecked(True)
        self._exclusive.setToolTip("Starting one copy pauses the others (good for comparing music)")
        for w in (play, pause, restart, self._exclusive):
            bar.addWidget(w)
        bar.addStretch()
        layout.addLayout(bar)

        row = QHBoxLayout()
        self.panes: list[PreviewPanel] = []
        for path in paths[:MAX_PANES]:
            pane = PreviewPanel()
            pane.autoplay = False  # the user decides what plays
            pane.show_file(path)
            pane.facts_changed.connect(self._update_differences)
            pane.playback_started.connect(lambda p=pane: self._on_started(p))
            self.panes.append(pane)
            row.addWidget(pane, stretch=1)
        layout.addLayout(row, stretch=1)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
        self._update_differences()

    # --- differences ---

    def differing_facts(self) -> set:
        """Names of the facts whose value is not the same in every pane (empty = unknown)."""
        out = set()
        if len(self.panes) < 2:
            return out
        for key in COMPARE_FACTS:
            values = {pane.fact(key) for pane in self.panes}
            if len(values) > 1 and values != {""}:
                out.add(key)
        return out

    def _update_differences(self) -> None:
        # A row that exists in one pane exists in all of them, so the panes line up.
        present = {key for key in ("Dimensions", "Model", "Duration", "Video", "Audio")
                   if any(p.fact(key) not in ("", "none") for p in self.panes)}
        for pane in self.panes:
            pane.set_forced_rows(present)
        diff = self.differing_facts()
        for pane in self.panes:
            pane.mark_differences(diff)

    # --- playback ---

    def _on_started(self, started: PreviewPanel) -> None:
        if started in self._bulk_pending:
            # 'Play all' is still on its way up: no exclusivity yet, this pane only
            # counts down the wait for the others.
            self._bulk_pending.discard(started)
            if not self._bulk_pending:
                self._end_bulk()   # every pane has started: exclusivity is back on
            return
        if self._bulk or not self._exclusive.isChecked():
            return
        for pane in self.panes:
            if pane is not started:
                pane.controls().pause()

    def _begin_bulk(self) -> None:
        """Suppress the one-at-a-time rule while the panes start together.

        Panes already playing are not waited for: they will not re-emit 'started'.
        The timer is the bounded fallback - a pane that never starts (a broken file
        errors out instead of playing) must not hold exclusivity off forever.
        """
        self._bulk_pending = {p for p in self.panes if not p.controls().is_playing()}
        self._bulk = bool(self._bulk_pending)
        if self._bulk_pending:
            self._bulk_timer.start(BULK_START_TIMEOUT_MS)

    def _end_bulk(self) -> None:
        self._bulk_pending = set()
        self._bulk = False
        self._bulk_timer.stop()

    def _play_all(self) -> None:
        self._begin_bulk()
        for pane in self.panes:
            pane.controls().play()

    def _restart_all(self) -> None:
        self._begin_bulk()
        for pane in self.panes:
            pane.controls().restart()

    def _pause_all(self) -> None:
        # A manual pause ends the bulk start: no pane is "on its way up" any more.
        self._end_bulk()
        for pane in self.panes:
            pane.controls().pause()

    def done(self, result: int) -> None:
        for pane in self.panes:
            pane.release_media()  # let go of the files before the dialog goes away
        super().done(result)


def compare_paths(parent: QWidget, paths: list) -> None:
    """Open the compare view for `paths` (2 or more, the first MAX_PANES are shown)."""
    paths = [p for p in dict.fromkeys(paths) if p]  # no repeats, keep the order
    if len(paths) < 2:
        QMessageBox.information(
            parent, "Compare",
            "Select two or more files (or a whole group) to compare them side by side.",
        )
        return
    if len(paths) > MAX_PANES:
        QMessageBox.information(
            parent, "Compare",
            f"Showing the first {MAX_PANES} of the {len(paths)} selected files side by side.",
        )
    CompareDialog(paths, parent).exec()


def paths_from_selection(tree, role) -> list:
    """File paths for the highlighted rows of a review tree: a file row gives its own
    path, a group row gives all the files in the group. `role` is the data role that
    holds a row's path."""
    out = []
    for item in tree.selectedItems():
        if item.parent() is None:
            out.extend(item.child(i).data(0, role) for i in range(item.childCount()))
        else:
            out.append(item.data(0, role))
    return [p for p in dict.fromkeys(out) if p]


if __name__ == "__main__":
    # Self-test: the "Play all" exclusivity state machine (the asynchronous 'started'
    # race) and the no-autoplay contract the GUI selftest also checks.
    import sys
    import time

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv)

    dlg = CompareDialog(["/fake/one.wav", "/fake/two.wav"])   # missing files: panes stay idle
    assert not any(p.controls().is_playing() for p in dlg.panes), "compare must not autoplay"

    # 'Play all': exclusivity stays suppressed until EVERY pane has reported started.
    dlg._play_all()
    assert dlg._bulk and dlg._bulk_pending == set(dlg.panes), "bulk start must wait for all panes"
    dlg._on_started(dlg.panes[0])
    assert dlg._bulk and dlg._bulk_pending == {dlg.panes[1]}, "one pane started: still waiting"
    dlg._on_started(dlg.panes[1])
    assert not dlg._bulk and not dlg._bulk_pending, "all started: exclusivity is back on"

    # Bounded fallback: a pane that never starts must not hold exclusivity off forever.
    dlg._play_all()
    dlg._bulk_timer.setInterval(20)   # shorten the fallback for the test
    deadline = time.time() + 2
    while dlg._bulk and time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert not dlg._bulk, "the one-shot timer ends the bulk start when a pane never starts"

    # A manual pause also ends the bulk start.
    dlg._play_all()
    assert dlg._bulk
    dlg._pause_all()
    assert not dlg._bulk and not dlg._bulk_pending

    # Outside a bulk start, a started pane pauses the others (exclusive mode, on by default).
    assert dlg._exclusive.isChecked()
    dlg._on_started(dlg.panes[0])   # no crash, and nothing is left in the bulk state
    assert not dlg._bulk
    print("compare_dialog self-test OK")
