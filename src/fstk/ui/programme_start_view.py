""""Where does the programme start?": 120 thumbnails, one per second of the first two minutes, or Include everything.

For projects without a DVD (``stages/programme_start.py``; owner, 2026-12-10); Star Trek only when its own rule
finds no start, or to choose another. Picking a
thumbnail (double-click, or select and "Start here") or "Include everything" writes the delivery plan with that
choice (``Services.write_programme_start_plan``) and emits ``plan_ready`` with its path; the main window runs it,
so the delivery carries on from there.
"""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from fstk.core.errors import FstkError
from fstk.stages.programme_start import THUMB_H, THUMB_W, describe


def clock(second: int) -> str:
    return f"{second // 60}:{second % 60:02d}"


class ProgrammeStartDialog(QDialog):
    plan_ready = Signal(str)

    def __init__(self, services, episode: str, parent=None):
        super().__init__(parent)
        self.services, self.episode = services, episode
        self.setWindowTitle(f"{episode} — where does the programme start?")
        self.resize(1240, 820)
        view = services.programme_start_view(episode)
        self.thumbs = view["thumbs"]

        lay = QVBoxLayout(self)
        chosen = view.get("chosen")
        intro = QLabel(
            "There is no DVD to say where this disc's programme begins. Each picture below is one second of the first "
            "two minutes: pick the one where the programme starts (double-click, or select it and Start here). "
            "Or Include everything to keep the disc from its very first frame."
            + (f"<br><b>Chosen now:</b> {describe(chosen)}." if chosen else ""))
        intro.setWordWrap(True)
        lay.addWidget(intro)

        self.grid = QListWidget()
        self.grid.setViewMode(QListView.ViewMode.IconMode)
        self.grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.grid.setMovement(QListView.Movement.Static)
        self.grid.setIconSize(QSize(THUMB_W, THUMB_H))
        self.grid.setGridSize(QSize(THUMB_W + 16, THUMB_H + 28))
        self.grid.setUniformItemSizes(True)
        for t in self.thumbs:
            item = QListWidgetItem(QIcon(QPixmap(t["path"])), clock(int(t["second"])))
            item.setData(Qt.ItemDataRole.UserRole, int(t["second"]))
            item.setToolTip(f"{clock(int(t['second']))} — master frame {t['master_frame']}")
            self.grid.addItem(item)
            if chosen and chosen.get("start") == t["second"]:
                item.setSelected(True)
                self.grid.scrollToItem(item)
        if not self.thumbs:
            empty = QListWidgetItem("The thumbnails are made when the episode runs to this step: click Run, or "
                                    "Include everything to skip choosing.")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.grid.addItem(empty)
        lay.addWidget(self.grid, 1)

        buttons = QDialogButtonBox()
        if view.get("later_side"):
            # a later side of a film on several sides (ADR 0017): join at its first picture
            self.auto = QPushButton("Cut black at the side change")
            self.auto.setToolTip("Start at the side's first picture: black or blank before it is cut")
            buttons.addButton(self.auto, QDialogButtonBox.ButtonRole.AcceptRole)
            self.auto.clicked.connect(lambda: self.choose("auto"))
        self.everything = QPushButton("Include everything")
        self.everything.setToolTip("Keep the disc from its first frame; nothing to review")
        self.start_here = QPushButton("Start here")
        self.start_here.setEnabled(False)
        buttons.addButton(self.everything, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(self.start_here, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(self.reject)
        self.everything.clicked.connect(lambda: self.choose("all"))
        self.start_here.clicked.connect(self._choose_selected)
        self.grid.itemSelectionChanged.connect(self._selection_changed)
        self.grid.itemDoubleClicked.connect(lambda item: self.choose(item.data(Qt.ItemDataRole.UserRole)))
        lay.addWidget(buttons)
        self._selection_changed()

    def selected_second(self) -> int | None:
        items = self.grid.selectedItems()
        value = items[0].data(Qt.ItemDataRole.UserRole) if items else None
        return int(value) if value is not None else None

    def _selection_changed(self) -> None:
        s = self.selected_second()
        self.start_here.setEnabled(s is not None)
        self.start_here.setText(f"Start at {clock(s)}" if s is not None else "Start here")

    def _choose_selected(self) -> None:
        s = self.selected_second()
        if s is not None:
            self.choose(s)

    def choose(self, start) -> None:
        if start is None:
            return
        try:
            path = self.services.write_programme_start_plan(self.episode, start)
        except FstkError as exc:
            QMessageBox.warning(self, "Programme start not recorded", str(exc))
            return
        self.plan_ready.emit(str(path))
        self.accept()


class ProgrammeEndDialog(QDialog):
    """"Where does this side end?": one thumbnail per second of a side's last two minutes (ADR 0017). Picking one ends
    the side just before that picture; the default, "Cut black at the side change", keeps every picture and cuts only
    black or blank at the end; "Keep to the end" keeps everything."""
    plan_ready = Signal(str)

    def __init__(self, services, episode: str, parent=None):
        super().__init__(parent)
        from fstk.stages.programme_end import describe as describe_end

        self.services, self.episode = services, episode
        self.setWindowTitle(f"{episode} — where does this side end?")
        self.resize(1240, 820)
        view = services.programme_end_view(episode)
        self.thumbs = view["thumbs"]
        lay = QVBoxLayout(self)
        chosen = view.get("chosen")
        intro = QLabel(
            "The film goes on on the next side. Each picture below is one second of this side's last two minutes: pick "
            "the first picture that should <b>not</b> be kept (double-click, or select it and End before this). Or "
            "Cut black at the side change to keep every picture and cut only black or blank at the end."
            + (f"<br><b>Chosen now:</b> {describe_end(chosen)}." if chosen else ""))
        intro.setWordWrap(True)
        lay.addWidget(intro)
        self.grid = QListWidget()
        self.grid.setViewMode(QListView.ViewMode.IconMode)
        self.grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.grid.setMovement(QListView.Movement.Static)
        self.grid.setIconSize(QSize(THUMB_W, THUMB_H))
        self.grid.setGridSize(QSize(THUMB_W + 16, THUMB_H + 28))
        self.grid.setUniformItemSizes(True)
        for t in self.thumbs:
            left = float(t.get("before_end_s") or 0)
            item = QListWidgetItem(QIcon(QPixmap(t["path"])), f"−{clock(round(left))}")
            item.setData(Qt.ItemDataRole.UserRole, int(t["second"]))
            item.setToolTip(f"{left:.1f} s before the end — master frame {t['master_frame']}")
            self.grid.addItem(item)
            if chosen and chosen.get("end") == t["second"]:
                item.setSelected(True)
                self.grid.scrollToItem(item)
        if not self.thumbs:
            empty = QListWidgetItem("The thumbnails are made when the side runs to this step: click Run, or Cut black "
                                    "at the side change to skip choosing.")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.grid.addItem(empty)
        lay.addWidget(self.grid, 1)
        buttons = QDialogButtonBox()
        self.auto = QPushButton("Cut black at the side change")
        self.keep = QPushButton("Keep to the end")
        self.end_here = QPushButton("End before this")
        self.end_here.setEnabled(False)
        for b in (self.auto, self.keep, self.end_here):
            buttons.addButton(b, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(self.reject)
        self.auto.clicked.connect(lambda: self.choose("auto"))
        self.keep.clicked.connect(lambda: self.choose("all"))
        self.end_here.clicked.connect(lambda: self.choose(self.selected()))
        self.grid.itemSelectionChanged.connect(lambda: self.end_here.setEnabled(self.selected() is not None))
        self.grid.itemDoubleClicked.connect(lambda item: self.choose(item.data(Qt.ItemDataRole.UserRole)))
        lay.addWidget(buttons)

    def selected(self) -> int | None:
        items = self.grid.selectedItems()
        value = items[0].data(Qt.ItemDataRole.UserRole) if items else None
        return int(value) if value is not None else None

    def choose(self, end) -> None:
        if end is None:
            return
        try:
            path = self.services.write_programme_end_plan(self.episode, end)
        except FstkError as exc:
            QMessageBox.warning(self, "Side end not recorded", str(exc))
            return
        self.plan_ready.emit(str(path))
        self.accept()
