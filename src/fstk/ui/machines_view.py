"""The machines in the shared workspace: what each is doing, until when, and (in the hand-off window) how long an
episode's remaining work would take there. Reading the shared folder happens off the window thread."""
from __future__ import annotations

import threading
from collections.abc import Callable

from PySide6.QtCore import QObject, Qt, Signal, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from fstk.workspace.machines import MachineStatus, local_time, short_name

TONES = {"idle": "#2e7d32", "running": "#1565c0", "receiving": "#00838f", "sending": "#00838f",
         "not heard from": "#9e9e9e"}
COLUMNS = ["Machine", "State", "Doing", "Until about", "Waiting in its queue", "Needs a person", "Version",
           "Last heard"]


def awaiting_text(ms: MachineStatus) -> str:
    """"S02E07 A/V check; S02E09 DVD alignment" (reviews waiting on that machine)."""
    return "; ".join(f"{a['episode'].split(':')[-1]} {a.get('title') or a.get('review')}" for a in ms.awaiting)


def version_text(ms: MachineStatus, mine) -> tuple[str, str]:
    """(text, tone) of a machine's build against this one's: "CP101 (older)"."""
    from fstk.build import Build, compare

    b = Build.from_dict(ms.build) if ms.build else None
    if b is None:
        return "older than CP102", "warn"                # apps before CP102 did not publish their build
    if ms.mine:
        return b.text(), ""
    how = compare(mine, b)
    word = {"same": "", "older": " (older)", "newer": " (newer)", "different": " (different)", "unknown": ""}[how]
    return b.text() + word, ("warn" if how in ("older", "newer", "different") else "")


def version_problems(statuses: list[MachineStatus], mine=None) -> list[str]:
    """Machines heard from recently that run a different build from this one: ["LenovoFlex runs CP99 (older)"]."""
    from fstk.build import RUNNING

    mine = mine or RUNNING
    out = []
    for ms in statuses:
        if ms.mine or ms.stale:
            continue
        text, tone = version_text(ms, mine)
        if tone:
            out.append(f"{short_name(ms.machine)} runs {text}")
    return out


class _Loaded(QObject):
    done = Signal(object)


def load_async(loader: Callable[[], list], receiver: Callable[[object], None], parent: QObject) -> None:
    """Run ``loader`` on a worker thread and hand its result to ``receiver`` on the window thread."""
    bridge = _Loaded(parent)                     # lives on the window thread: the result is delivered there
    bridge.done.connect(receiver, Qt.ConnectionType.QueuedConnection)
    bridge.done.connect(bridge.deleteLater, Qt.ConnectionType.QueuedConnection)

    def work() -> None:
        try:
            result = loader()
        except Exception:
            result = []
        bridge.done.emit(result)

    threading.Thread(target=work, name="machines-read", daemon=True).start()


def doing(ms: MachineStatus) -> str:
    return "; ".join(f"{j.episode} {j.kind}" + (f" ({j.step})" if j.step else "") for j in ms.running)


def until(ms: MachineStatus) -> str:
    if ms.stale or not ms.running:
        return ""
    free = ms.free_at
    return local_time(free) if free else "can't tell yet"


class MachinesView(QWidget):
    """A small table of every machine; ``refresh()`` reads the shared folder in the background."""

    def __init__(self, loader: Callable[[], list], *, problem: Callable[[], str] = lambda: "", parent=None):
        super().__init__(parent)
        self.loader, self.problem = loader, problem
        self.statuses: list[MachineStatus] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        head = QLabel("<b>Machines</b> — what each computer in the shared workspace is doing")
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        self.refresh_button.setToolTip("Read the machines' latest status from the shared folder again.")
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(COLUMNS)
        self.tree.setRootIsDecorated(False)
        self.tree.setToolTip("Each computer running fstk reports here about once a minute: idle, or which episode and "
                             "step it is running and when it expects to be done. Not heard from for 5 minutes: "
                             "asleep, closed, or the shared folder is unreachable.")
        self.tree.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        lay.addWidget(head)
        lay.addWidget(self.tree)
        lay.addWidget(self.note)
        lay.addWidget(self.refresh_button, 0, Qt.AlignmentFlag.AlignLeft)

    def refresh(self) -> None:
        load_async(self.loader, self.show_statuses, self)

    @Slot(object)
    def show_statuses(self, statuses) -> None:
        self.statuses = list(statuses or [])
        self.tree.clear()
        from fstk.build import RUNNING

        for ms in self.statuses:
            version, vtone = version_text(ms, RUNNING)
            row = QTreeWidgetItem([short_name(ms.machine) + (" (this one)" if ms.mine else ""), ms.state, doing(ms),
                                   until(ms), str(len(ms.queued) or ""), awaiting_text(ms), version,
                                   local_time(_when(ms))])
            row.setForeground(1, QColor(TONES.get(ms.state, "#616161")))
            if ms.awaiting:
                row.setForeground(5, QColor("#1565c0"))
            if vtone:
                row.setForeground(6, QColor("#e65100"))
                row.setToolTip(6, "This machine runs a different version of the app. Restart it there (when its "
                                  "queue is idle) so every machine runs the same code.")
            self.tree.addTopLevelItem(row)
        if not self.statuses:
            self.note.setText(self.problem() or "No machine has reported yet: each running app reports once a minute.")
        else:
            idle = [short_name(m.machine) for m in self.statuses if m.state == "idle" and not m.mine]
            notes = (["Free now: " + ", ".join(idle) + ". Hand an episode to one with Episode › Hand off…"]
                     if idle else [])
            versions = version_problems(self.statuses)
            if versions:
                notes.append("Different versions: " + "; ".join(versions) + ".")
            self.note.setText(" ".join(notes))


def _when(ms: MachineStatus):
    from fstk.workspace.machines import _parse

    return _parse(ms.updated_utc)


def summary_line(statuses: list[MachineStatus]) -> str:
    """For the picker: "Machines: Lenovo-Legion-5 — idle · LenovoFlex — running … until about 14:30"."""
    if not statuses:
        return ""
    parts = []
    for ms in statuses:
        text = ms.describe()
        if ms.awaiting and not ms.stale:
            text += f"; waiting for a person: {awaiting_text(ms)}"
        parts.append(text)
    return "Machines: " + " · ".join(parts)


class HandoffDialog(QDialog):
    """Pick the machine to hand an episode to, seeing what each is doing and how long the work would take there."""

    def __init__(self, episode: str, kind: str, rows: list, parent=None, *, media_gib: float | None = None):
        super().__init__(parent)
        self.setWindowTitle(f"Hand off {episode}")
        self.resize(900, 360)
        self.chosen = ""
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(f"Who should run the rest of <b>{episode}</b> ({kind})? The times come from each "
                             "machine's own past runs; a step a machine has never run is named, not guessed."))
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Machine", "Now", "Free", f"The rest of the {kind} would take"])
        self.tree.setRootIsDecorated(False)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        for ms, est in rows:
            free = "now" if ms.state == "idle" else until(ms) or ms.state
            item = QTreeWidgetItem([short_name(ms.machine) + (" (this one)" if ms.mine else ""),
                                    ms.state + (f": {doing(ms)}" if ms.running else ""), free, est.text()])
            item.setData(0, Qt.ItemDataRole.UserRole, "" if ms.mine else ms.device)
            item.setForeground(1, QColor(TONES.get(ms.state, "#616161")))
            if ms.mine:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            self.tree.addTopLevelItem(item)
        self.tree.itemSelectionChanged.connect(self._selected)
        lay.addWidget(self.tree, 1)
        self.note = QLineEdit()
        self.note.setPlaceholderText("Note for the other machine (what's done, what's next)")
        lay.addWidget(self.note)
        from PySide6.QtWidgets import QCheckBox, QComboBox, QHBoxLayout

        size = f" ({media_gib:,.1f} GiB)" if media_gib else ""
        self.send_media = QCheckBox(f"Send this episode's media{size}, so the other machine does not download or "
                                    "render it again:")
        self.send_media.setChecked(bool(media_gib))
        self.media_way = QComboBox()
        self.media_way.addItem("directly over the network", "direct")
        self.media_way.addItem("through the shared folder", "share")
        self.media_way.setToolTip(
            "Directly: the other machine downloads the files from this app over your network, straight into its own "
            "folders (captures into its LaserDisc download folder, the rest into its working folder). Nothing goes "
            "through the shared folder; keep FromStunToKill open here until it has them. Each machine's firewall asks "
            "once to allow the app (choose Private networks).\n"
            "Through the shared folder: copied into the shared folder in the background, then brought over and "
            "removed there; needs that much free room in the shared folder.\n"
            "Either way, files on a disk both machines reach are read there, and every file is checked.")
        self.send_media.toggled.connect(self.media_way.setEnabled)
        self.media_way.setEnabled(self.send_media.isChecked())
        row = QHBoxLayout()
        row.addWidget(self.send_media)
        row.addWidget(self.media_way)
        row.addStretch(1)
        lay.addLayout(row)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.go = self.buttons.addButton("Hand off", QDialogButtonBox.ButtonRole.AcceptRole)
        self.go.setEnabled(False)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)

    def _selected(self) -> None:
        items = self.tree.selectedItems()
        self.chosen = items[0].data(0, Qt.ItemDataRole.UserRole) if items else ""
        self.go.setEnabled(bool(self.chosen))
        if self.chosen:
            self.go.setText(f"Hand off to {items[0].text(0)}")
