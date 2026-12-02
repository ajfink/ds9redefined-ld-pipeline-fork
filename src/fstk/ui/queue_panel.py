"""Queue tab: episodes' work run one after another, unattended (``fstk.workflow.queue``)."""
from __future__ import annotations

import contextlib

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from fstk.core.errors import FstkError
from fstk.workflow.queue import ATTENTION, DONE, KINDS, QUEUED, RUNNING, STATUS_TEXT, status_text

COLUMNS = ["#", "Episode", "Task", "Status", "Progress", "Now", "Added"]
KIND_SHORT = {"intake": "Intake", "delivery": "Delivery", "reencode": "Re-encode", "run": "Work"}
STATUS_COLOUR = {"done": "#2e7d32", "running": "#1565c0", "needs-review": "#b26a00", "blocked": "#b26a00",
                 "failed": "#c62828", "stopped": "#6d6d6d", "held": "#6d6d6d", "queued": ""}


class QueueBridge(QObject):
    """Runner callbacks arrive on worker threads; these signals bring them to the UI thread."""

    changed = Signal(str)
    finished = Signal(str, str, str, str)       # episode, kind, status, detail
    idle = Signal()
    event = Signal(str, object)                 # item id, engine event (for the window's log)


class AddSeveralDialog(QDialog):
    def __init__(self, episodes: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add episodes to the queue")
        self.resize(420, 480)
        lay = QVBoxLayout(self)
        row = QHBoxLayout()
        row.addWidget(QLabel("Task:"))
        self.kind = QComboBox()
        self.kind.setToolTip("What to queue for each ticked episode: intake, delivery, or both in order.")
        self.kind.addItem("Intake, then delivery", "both")
        for k, text in KINDS.items():
            self.kind.addItem(text, k)
        row.addWidget(self.kind, 1)
        lay.addLayout(row)
        self.list = QListWidget()
        self.list.setToolTip("Tick the episodes to add to the queue.")
        for e in episodes:
            it = QListWidgetItem(e)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Unchecked)
            self.list.addItem(it)
        lay.addWidget(self.list, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        from fstk.ui.tips import apply_common

        apply_common(self)

    def chosen(self) -> tuple[list[str], str]:
        eps = [self.list.item(i).text() for i in range(self.list.count())
               if self.list.item(i).checkState() == Qt.CheckState.Checked]
        return eps, self.kind.currentData()


class QueuePanel(QWidget):
    def __init__(self, runner, *, current_episode, episodes, notify=None, sleep=None, forecast=None, recheck_space=None,
                 parent=None):
        super().__init__(parent)
        self.forecast = forecast                # () -> workspace.forecast.Forecast (None: not shown)
        self.recheck_space = recheck_space      # () -> [{episode, kind, ok, text}]: the Refresh icon (None: no icon)
        self._space_short = False
        self.runner, self.store = runner, runner.store
        self.current_episode, self.all_episodes = current_episode, episodes
        self.notify, self.sleep = notify, sleep
        self.bridge = QueueBridge()
        runner.on_change = self.bridge.changed.emit
        runner.on_finished = lambda it: self.bridge.finished.emit(it.episode, it.kind, it.status, it.detail)
        runner.on_idle = self.bridge.idle.emit
        runner.on_event = self.bridge.event.emit
        self.bridge.changed.connect(lambda _id: self.refresh())
        self.bridge.finished.connect(self._finished)
        self.bridge.idle.connect(self._idle)

        lay = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.start_button = QPushButton("Start queue")
        self.start_button.setToolTip("Run the queued items in order. One heavy job (stack, decode, encode) runs at a "
                                     "time; the next episode can download meanwhile.")
        self.start_button.clicked.connect(self.toggle_running)
        bar.addWidget(self.start_button)
        self.add_button = QToolButton()
        self.add_button.setText("Add to queue")
        self.add_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.add_menu = QMenu(self)
        self.add_menu.aboutToShow.connect(self._fill_add_menu)
        self.add_button.setMenu(self.add_menu)
        bar.addWidget(self.add_button)
        self.buttons: dict[str, QPushButton] = {}
        for key, text, tip, slot in (
                ("up", "Move up", "Run earlier", lambda: self._move(-1)),
                ("down", "Move down", "Run later", lambda: self._move(1)),
                ("retry", "Retry", "Run again: an item that stopped continues its own job where it stopped",
                 self._retry),
                ("stop", "Stop item", "Stop this running item (it can be retried later)", self._stop_item),
                ("anyway", "Start anyway", "A restart into a newer version is waiting: start this item now (or let it "
                 "carry on past its current step). The restart then waits until this item has finished.",
                 self._start_anyway),
                ("remove", "Remove", "Take the item out of the queue (its work so far is kept)", self._remove),
                ("clear", "Clear finished", "Remove the items that are done", self._clear)):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            bar.addWidget(b)
            self.buttons[key] = b
        bar.addStretch(1)
        self.sleep_box = QCheckBox("Sleep the computer when the queue is done")
        self.sleep_box.setChecked(self.store.sleep_when_done)
        self.sleep_box.toggled.connect(self._sleep_toggled)
        bar.addWidget(self.sleep_box)
        lay.addLayout(bar)
        self.summary = QLabel()
        lay.addWidget(self.summary)
        self.space_line = QLabel()
        self.space_line.setWordWrap(True)
        self.space_line.setToolTip("What the items still waiting will write, added up per drive in queue order, "
                                   "against the free space now (minus running work's reservations and the reserve). "
                                   "Downloads count the catalog size minus what is on disk; a delivery counts its "
                                   "master and encode once intake has measured the episode.")
        self.space_refresh = QToolButton()
        self.space_refresh.setText("Refresh")
        self.space_refresh.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_BrowserReload))
        self.space_refresh.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.space_refresh.setToolTip("Re-check free disk space now. An item blocked by disk space that now fits goes "
                                      "back to waiting and starts in its turn; one that still does not fit shows the "
                                      "fresh numbers. Nothing is deleted.")
        self.space_refresh.clicked.connect(self._recheck_space)
        self.space_refresh.setVisible(False)
        space_row = QHBoxLayout()
        space_row.addWidget(self.space_line, 1)
        space_row.addWidget(self.space_refresh)
        lay.addLayout(space_row)
        self._space_key = None

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        head = self.table.horizontalHeader()
        for col, mode in ((0, QHeaderView.ResizeMode.ResizeToContents), (5, QHeaderView.ResizeMode.Stretch)):
            head.setSectionResizeMode(col, mode)
        self.table.setColumnWidth(1, 120)
        self.table.setColumnWidth(2, 90)
        self.table.setColumnWidth(3, 170)
        self.table.setColumnWidth(4, 150)
        self.table.setColumnWidth(6, 140)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        self._queue_area = QWidget()                      # the table (or the empty hint); a pane may go below it
        qa = QVBoxLayout(self._queue_area)
        qa.setContentsMargins(0, 0, 0, 0)
        qa.addWidget(self.table, 1)
        lay.addWidget(self._queue_area, 1)
        self._lay = lay
        self.empty_hint = QLabel("The queue is empty. Use “Add to queue” to line up intake, delivery or a re-encode "
                                 "for one or more episodes; Start queue runs them one after another, unattended.")
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        qa.addWidget(self.empty_hint, 1)

        from fstk.ui.tips import apply_tips

        apply_tips(self, {
            "add_button": "Add the selected episode, or several, to the queue: intake, delivery, or a re-encode "
                          "with the current settings.",
            "sleep_box": "Put the computer to sleep a minute after the queue finishes (cancellable). Use it for "
                         "overnight runs.",
            "table": "The queue in running order. Each item shows its status, progress and what it is doing; "
                     "items that need you are marked and the queue moves on.",
        })
        self.tick = QTimer(self)
        self.tick.setInterval(1000)
        self.tick.timeout.connect(self.refresh)
        self.tick.start()
        self.sleep_timer = QTimer(self)
        self.sleep_timer.setSingleShot(True)
        self.sleep_timer.timeout.connect(self._sleep_now)
        self.refresh()

    # ------------------------------------------------------------------ view
    def attach_below(self, widget: QWidget, *, splitter_args: dict | None = None) -> None:
        """Put ``widget`` (the Machines table) under the queue, with a draggable edge between them."""
        from fstk.ui.panes import splitter

        self._lay.removeWidget(self._queue_area)
        self.split = splitter(Qt.Orientation.Vertical, [self._queue_area, widget], **(splitter_args or {}))
        self._lay.addWidget(self.split, 1)

    def _selected(self):
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows:
            return None
        item_id = self.table.item(rows[0].row(), 0).data(Qt.ItemDataRole.UserRole)
        try:
            return self.store.get(item_id)
        except FstkError:
            return None

    def refresh(self) -> None:
        self.store.sync()                       # changes saved by another window
        keep = self._selected()
        items = list(self.store.items)
        self.table.setVisible(bool(items))
        self.empty_hint.setVisible(not items)
        self.table.setRowCount(len(items))
        holds = {it.id: self.runner.restart_hold(it) for it in items}
        for r, it in enumerate(items):
            hold = holds[it.id]
            now = it.step if it.status == RUNNING else it.detail
            if hold == "held":
                now = ("waiting for the app to restart into a newer version (it restarts when the work running now "
                       "reaches the end of its step); starts after the restart, or use Start anyway")
            elif hold == "last-step":
                now = f"{now} · last step before the app restarts into a newer version (Start anyway: keep going)"
            cells = [str(r + 1), it.episode, KIND_SHORT.get(it.kind, it.kind),
                     "Waiting for restart" if hold == "held" else status_text(it),
                     None, now, _local(it.added_utc)]
            for c, text in enumerate(cells):
                if c == 4:
                    continue
                cell = self.table.item(r, c)
                if cell is None:
                    cell = QTableWidgetItem()
                    self.table.setItem(r, c, cell)
                cell.setText(text or "")
                if c == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, it.id)
                if c == 3:
                    colour = STATUS_COLOUR.get("queued" if (it.waiting_turn and it.status == RUNNING)
                                               or holds[it.id] == "held" else it.status, "")
                    cell.setData(Qt.ItemDataRole.ForegroundRole, _qcolor(colour) if colour else None)
                if c == 5:
                    cell.setToolTip(text or "")
            bar = self.table.cellWidget(r, 4)
            if bar is None:
                bar = QProgressBar()
                bar.setRange(0, 1000)
                self.table.setCellWidget(r, 4, bar)
            value = 1.0 if it.status == DONE else (it.progress if it.status == RUNNING else 0.0)
            bar.setValue(int(value * 1000))
            bar.setFormat(f"{value:.0%}" if it.status in (RUNNING, DONE) else "")
        if keep is not None and keep in items:
            self.table.selectRow(items.index(keep))
        running = sum(1 for i in items if i.status == RUNNING and not i.waiting_turn)
        waiting = sum(1 for i in items if i.status in (QUEUED, "held") or (i.status == RUNNING and i.waiting_turn))
        attention = sum(1 for i in items if i.status in ATTENTION)
        from fstk.workflow.engine import HEAVY

        heavy = HEAVY.holder_label
        other = self.runner.other_runner()
        parts = [(f"Queue running in another window ({other})" if other and self.runner.running
                  else "Queue running" if self.runner.running else "Queue stopped"),
                 f"{running} running", f"{waiting} waiting"]
        if attention:
            parts.append(f"{attention} need attention")
        if heavy:
            parts.append(f"heavy job: {heavy}")
        if self.runner.hold_new:
            parts.append("a restart into a newer version is waiting: nothing new starts until it (downloads still "
                         "do; Start anyway runs an item first)")
        self.summary.setText(" · ".join(parts))
        self._refresh_space(items)
        self._update_space_button(items)
        self.start_button.setText("Stop queue" if self.runner.running and not other else "Start queue")
        self.start_button.setToolTip("Start nothing new; running items carry on" if self.runner.running
                                     else self.start_button.toolTip())
        self._update_buttons()

    def _refresh_space(self, items) -> None:
        """Recompute the space forecast when the waiting items change (and once a minute: downloads grow)."""
        import time

        if self.forecast is None:
            self.space_line.setVisible(False)
            return
        key = (tuple((i.id, i.status) for i in items), int(time.monotonic() // 60))
        if key == self._space_key:
            return
        self._space_key = key
        try:
            fc = self.forecast()
        except Exception:
            self.space_line.setVisible(False)
            return
        text = fc.line()
        self.space_line.setVisible(bool(text))
        self.space_line.setText(text)
        self.space_line.setStyleSheet("color: #c62828;" if fc.short else "")
        self._space_short = bool(fc.short)

    def _update_space_button(self, items) -> None:
        """The Refresh icon shows when space is short for the waiting work or an item stopped blocked by it."""
        blocked = any(i.status == "blocked" and "SPACE FAIL" in (i.detail or "") for i in items)
        self.space_refresh.setVisible(self.recheck_space is not None and (blocked or self._space_short))

    def _recheck_space(self) -> None:
        if self.recheck_space is None:
            return
        try:
            results = self.recheck_space()
        except FstkError as exc:
            QMessageBox.warning(self, "Cannot re-check space", str(exc))
            return
        self._space_key = None                      # measure the forecast again now, not at the next minute
        if any(r["ok"] for r in results) and self.runner.running and self.runner.other_runner() is None:
            with contextlib.suppress(FstkError):    # what fits again starts in its turn
                self.runner.start()
        self.refresh()
        text = "; ".join(f"{r['episode'].split(':')[-1]} {KIND_SHORT.get(r['kind'], r['kind'])}: {r['text']}"
                         for r in results) or "no item is blocked by disk space"
        self.space_line.setText(f"{self.space_line.text()} — re-checked: {text}" if self.space_line.text()
                                else f"Re-checked: {text}")
        self.space_line.setVisible(True)

    def _update_buttons(self) -> None:
        it = self._selected()
        st = it.status if it else None
        self.buttons["up"].setEnabled(it is not None)
        self.buttons["down"].setEnabled(it is not None)
        self.buttons["retry"].setEnabled(st is not None and st not in (QUEUED, RUNNING, "held"))
        self.buttons["stop"].setEnabled(st == RUNNING)
        self.buttons["anyway"].setVisible(bool(self.runner.hold_new))
        self.buttons["anyway"].setEnabled(it is not None and bool(self.runner.restart_hold(it)))
        self.buttons["remove"].setEnabled(st is not None and st != RUNNING)
        self.buttons["clear"].setEnabled(any(i.status == DONE for i in self.store.items))

    # ------------------------------------------------------------------ actions
    def _fill_add_menu(self) -> None:
        self.add_menu.clear()
        ep = self.current_episode()
        if ep:
            for label, kinds in ((f"{ep}: intake, then delivery", ("intake", "delivery")),
                                 (f"{ep}: intake", ("intake",)), (f"{ep}: delivery", ("delivery",)),
                                 (f"{ep}: re-encode with current settings", ("reencode",))):
                self.add_menu.addAction(label, lambda k=kinds, e=ep: self.add(e, k))
            self.add_menu.addSeparator()
        self.add_menu.addAction("Several episodes…", self._add_several)

    def add(self, episode: str, kinds: tuple[str, ...]) -> None:
        added = []
        for k in kinds:
            try:
                self.store.add(episode, k)
                added.append(k)
            except FstkError as exc:
                QMessageBox.information(self, "Not added", str(exc))
        if added and self.runner.running and self.runner.other_runner() is None:
            with contextlib.suppress(FstkError):       # "Queue running": what is added starts in its turn
                self.runner.start()
        if added:
            self.refresh()

    def _add_several(self) -> None:
        dlg = AddSeveralDialog(self.all_episodes(), self)
        if not dlg.exec():
            return
        eps, kind = dlg.chosen()
        for ep in eps:
            self.add(ep, ("intake", "delivery") if kind == "both" else (kind,))

    def toggle_running(self) -> None:
        try:
            if self.runner.running and self.runner.other_runner() is None:
                self.runner.stop()
            else:
                self.runner.start()
        except FstkError as exc:
            QMessageBox.information(self, "Queue", str(exc))
        self.refresh()

    def _move(self, delta: int) -> None:
        it = self._selected()
        if it:
            self.store.move(it.id, delta)
            self.refresh()

    def _retry(self) -> None:
        it = self._selected()
        if it:
            self.store.retry(it.id)
            self.refresh()

    def _start_anyway(self) -> None:
        it = self._selected()
        if it and self.runner.restart_hold(it):
            self.runner.start_despite_restart(it.id)
            self.refresh()

    def _stop_item(self) -> None:
        it = self._selected()
        if it and QMessageBox.question(self, "Stop this item?", f"Stop {it.episode} {KIND_SHORT[it.kind]}? Finished "
                                       "steps are kept; Retry continues where it stopped.") \
                == QMessageBox.StandardButton.Yes:
            self.runner.cancel(it.id)

    def _remove(self) -> None:
        it = self._selected()
        if it:
            try:
                self.store.remove(it.id)
            except FstkError as exc:
                QMessageBox.information(self, "Not removed", str(exc))
            self.refresh()

    def _clear(self) -> None:
        self.store.clear_finished()
        self.refresh()

    # ------------------------------------------------------------------ outcomes
    def _finished(self, episode: str, kind: str, status: str, detail: str) -> None:
        self.refresh()
        if self.notify:
            self.notify(f"{episode} {KIND_SHORT.get(kind, kind)}: {STATUS_TEXT.get(status, status)}",
                        detail[:200])

    def _sleep_toggled(self, on: bool) -> None:
        with self.store.lock:
            self.store.sleep_when_done = on
            self.store.save()
        if not on and self.sleep_timer.isActive():
            self.sleep_timer.stop()

    def _idle(self) -> None:
        self.refresh()
        if self.notify:
            self.notify("Queue finished", "Every queued item has finished or needs your attention.")
        if self.sleep_box.isChecked() and self.sleep is not None:
            if self.notify:
                self.notify("Going to sleep in 1 minute", "Untick “Sleep the computer when the queue is done” "
                                                          "to stay awake.")
            self.sleep_timer.start(60_000)

    def _sleep_now(self) -> None:
        if self.sleep_box.isChecked() and not self.runner.busy() and self.sleep is not None:
            self.sleep()


def _local(utc: str) -> str:
    from datetime import datetime

    try:
        return datetime.fromisoformat(utc.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return utc[:16]


def _qcolor(hex_colour: str):
    from PySide6.QtGui import QColor

    return QColor(hex_colour)
