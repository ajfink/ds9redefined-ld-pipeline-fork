""""Where does each episode start?": several episodes on one side (ADR 0018).

One tab per change between episodes, each with one thumbnail per second of the two minutes around the suggested start
(the black between episodes). "Use the suggested points" keeps them; picking a picture in each tab and "Use my picks"
records those; "Look near…" takes rough times (m:ss, one per change) and suggests again around them. Each writes the
delivery plan with that choice (``Services.write_splits_plan``) and emits ``plan_ready``.
"""
from __future__ import annotations

import re

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
)

from fstk.core.errors import FstkError
from fstk.stages.programme_start import THUMB_H, THUMB_W


def clock(seconds: float) -> str:
    s = round(seconds)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def parse_times(text: str) -> list[float]:
    """"12:30, 25:05" → [750.0, 1505.0] (m:ss or h:mm:ss)."""
    out = []
    for part in re.split(r"[,;\s]+", text.strip()):
        if not part:
            continue
        bits = [float(b) for b in part.split(":")]
        secs = 0.0
        for b in bits:
            secs = secs * 60 + b
        out.append(secs)
    return out


class SplitsDialog(QDialog):
    plan_ready = Signal(str)

    def __init__(self, services, episode: str, parent=None):
        super().__init__(parent)
        self.services, self.episode = services, episode
        view = services.splits_view(episode)
        self.changes = view["changes"]
        self.setWindowTitle(f"{episode} — where does each episode start?")
        self.resize(1240, 860)
        lay = QVBoxLayout(self)
        chosen = view.get("chosen")
        intro = QLabel(
            f"This side holds {view['episodes']} episodes. Each tab shows the two minutes around where the next "
            "episode seems to start (after the black between them): keep the suggestions, or pick the first picture "
            "of the next episode in each tab. If a suggestion is somewhere else entirely, give rough times and look "
            "there." + (f"<br><b>Chosen now:</b> output frames {chosen['points']}." if chosen else ""))
        intro.setWordWrap(True)
        lay.addWidget(intro)
        self.tabs = QTabWidget()
        self.grids: list[QListWidget] = []
        for c in self.changes:
            grid = QListWidget()
            grid.setViewMode(QListView.ViewMode.IconMode)
            grid.setResizeMode(QListView.ResizeMode.Adjust)
            grid.setMovement(QListView.Movement.Static)
            grid.setIconSize(QSize(THUMB_W, THUMB_H))
            grid.setGridSize(QSize(THUMB_W + 16, THUMB_H + 28))
            grid.setUniformItemSizes(True)
            best = min(c["thumbs"], key=lambda t: abs(t["master_frame"] - c["suggested"]), default=None)
            for t in c["thumbs"]:
                item = QListWidgetItem(QIcon(QPixmap(t["path"])), clock(t["seconds"]))
                item.setData(Qt.ItemDataRole.UserRole, int(t["master_frame"]))
                item.setToolTip(f"{clock(t['seconds'])} — master frame {t['master_frame']}")
                grid.addItem(item)
                if t is best:
                    item.setSelected(True)
                    grid.scrollToItem(item)
            grid.itemSelectionChanged.connect(self._update)
            self.grids.append(grid)
            self.tabs.addTab(grid, f"Episode {c['change'] + 1} starts ~{clock(c['suggested_s'])}")
        if not self.changes:
            self.tabs.addTab(QLabel("The suggestions are made when the side runs to this step: click Run."), "—")
        lay.addWidget(self.tabs, 1)
        near = QHBoxLayout()
        near.addWidget(QLabel("Look near (m:ss, one per change):"))
        self.near = QLineEdit()
        self.near.setPlaceholderText("e.g. 24:10, 48:30")
        near.addWidget(self.near, 1)
        self.look = QPushButton("Look there")
        self.look.clicked.connect(self._look)
        near.addWidget(self.look)
        lay.addLayout(near)
        buttons = QDialogButtonBox()
        self.keep = QPushButton("Use the suggested points")
        self.mine = QPushButton("Use my picks")
        buttons.addButton(self.keep, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(self.mine, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(self.reject)
        self.keep.clicked.connect(lambda: self._write(accept=True))
        self.mine.clicked.connect(lambda: self._write(points=self.picks()))
        lay.addWidget(buttons)
        self.keep.setEnabled(bool(self.changes))
        self._update()

    def picks(self) -> list[int] | None:
        out = []
        for g in self.grids:
            items = g.selectedItems()
            if not items:
                return None
            out.append(int(items[0].data(Qt.ItemDataRole.UserRole)))
        return out or None

    def _update(self) -> None:
        self.mine.setEnabled(self.picks() is not None)

    def _look(self) -> None:
        try:
            times = parse_times(self.near.text())
        except ValueError:
            QMessageBox.warning(self, "Look near", "Give times as m:ss (or h:mm:ss), separated by commas")
            return
        if not times:
            return
        self._write(near=times)

    def _write(self, **kw) -> None:
        if "points" in kw and kw["points"] is None:
            return
        try:
            path = self.services.write_splits_plan(self.episode, **kw)
        except FstkError as exc:
            QMessageBox.warning(self, "Episode starts not recorded", str(exc))
            return
        self.plan_ready.emit(str(path))
        self.accept()
