"""The Overview tab: every episode on every machine against the stage groups (Download … Delivered).

Rows of this machine come from its own job states; other machines' rows from what they publish in the shared
folder. Reading happens off the window thread. Double-click one of this machine's rows to open that episode.
"""
from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QHeaderView,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from fstk.workspace.machines import short_name
from fstk.workspace.overview import DONE, FAILED, GROUP_NAMES, NEEDS, PARTLY, RUNNING

COLUMNS = ["Episode", "Title", "Machine", *GROUP_NAMES, "Waiting for you"]
FIRST_GROUP = 3
MARK = {DONE: "✓", RUNNING: "▶ running", NEEDS: "● needs you", FAILED: "✗ stopped", PARTLY: "◐ partly"}
TONE = {DONE: "#2e7d32", RUNNING: "#1565c0", NEEDS: "#6a1b9a", FAILED: "#c62828", PARTLY: "#ef6c00"}


class OverviewView(QWidget):
    open_episode = Signal(str)

    def __init__(self, loader: Callable[[], list], parent=None):
        super().__init__(parent)
        self.loader = loader
        self.rows: list = []
        lay = QVBoxLayout(self)
        head = QLabel("<b>Overview</b> — every episode on every machine, by stage")
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(COLUMNS)
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSortingEnabled(True)
        self.tree.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(len(COLUMNS) - 1, QHeaderView.ResizeMode.Stretch)
        self.tree.setToolTip("✓ done · ▶ running · ● needs you · ✗ stopped (failed, blocked or interrupted) · "
                             "◐ partly done. Rows of other machines come from what they publish in the shared folder "
                             "(about once a minute and after each run). Double-click one of this machine's rows to "
                             "open the episode.")
        self.tree.itemDoubleClicked.connect(self._open)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setToolTip("Read every machine's episodes again.")
        self.refresh_button.clicked.connect(self.refresh)
        lay.addWidget(head)
        lay.addWidget(self.tree, 1)
        lay.addWidget(self.note)
        lay.addWidget(self.refresh_button, 0, Qt.AlignmentFlag.AlignLeft)

    def refresh(self) -> None:
        from fstk.ui.machines_view import load_async

        load_async(self.loader, self.show_rows, self)

    @Slot(object)
    def show_rows(self, rows) -> None:
        self.rows = list(rows or [])
        self.tree.setSortingEnabled(False)
        self.tree.clear()
        for r in self.rows:
            machine = short_name(r.machine) + (" (this one)" if r.mine else "") + (f" · {r.state}" if r.state else "")
            values = [r.episode, r.title, machine, *(MARK.get(r.cells.get(g, ""), "") for g in GROUP_NAMES),
                      "; ".join(r.waiting)]
            item = QTreeWidgetItem(values)
            item.setData(0, Qt.ItemDataRole.UserRole, r.episode if r.mine else "")
            for i, g in enumerate(GROUP_NAMES):
                tone = TONE.get(r.cells.get(g, ""))
                if tone:
                    item.setForeground(FIRST_GROUP + i, QColor(tone))
            if r.waiting:
                item.setForeground(len(COLUMNS) - 1, QColor(TONE[NEEDS]))
            self.tree.addTopLevelItem(item)
        self.tree.setSortingEnabled(True)
        mine = sum(1 for r in self.rows if r.mine)
        delivered = sum(1 for r in self.rows if r.cells.get("Delivered") == DONE)
        waiting = sum(1 for r in self.rows if r.waiting)
        self.note.setText(f"{len(self.rows)} rows ({mine} on this machine) · {delivered} delivered · "
                          f"{waiting} waiting for a person" if self.rows else "No episodes yet.")

    def _open(self, item, _col) -> None:
        ep = item.data(0, Qt.ItemDataRole.UserRole)
        if ep:
            self.open_episode.emit(ep)
