"""Panes the person can resize: splitters with a handle wide enough to find, a grip that shows on hover, panes that
cannot be dragged away to nothing by accident, and positions remembered between sessions (owner 2026-11-30: "hover
over the edge of the pane and get the adjustment slider")."""
from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QSplitter, QWidget

HANDLE_PX = 7
#: the handle's look: invisible at rest, a soft band with a centred grip line while the pointer is on it
HANDLE_STYLE = """
QSplitter::handle { background: transparent; }
QSplitter::handle:hover { background: rgba(110, 125, 190, 0.28); }
QSplitter::handle:pressed { background: rgba(110, 125, 190, 0.45); }
"""


def style(s: QSplitter) -> QSplitter:
    """Give an existing splitter (its panes already added) the findable handle and the resize cursor."""
    s.setHandleWidth(HANDLE_PX)
    s.setChildrenCollapsible(False)
    s.setOpaqueResize(True)
    horizontal = s.orientation() == Qt.Orientation.Horizontal
    for i in range(1, s.count()):
        h = s.handle(i)
        h.setCursor(Qt.CursorShape.SplitHCursor if horizontal else Qt.CursorShape.SplitVCursor)
        h.setToolTip("Drag to resize")
    s.setStyleSheet(HANDLE_STYLE)
    return s


def splitter(orientation: Qt.Orientation, widgets: Sequence[QWidget], *, name: str = "",
             sizes: Sequence[int] = (), stretch: Sequence[int] = (), min_px: int = 60,
             load: Callable[[], dict] | None = None, save: Callable[[dict], None] | None = None) -> QSplitter:
    """A splitter over ``widgets``. ``name`` + ``load``/``save`` remember the positions (``{name: [px, ...]}``)."""
    s = QSplitter(orientation)
    s.setObjectName(f"pane_{name}" if name else "pane")
    for w in widgets:
        s.addWidget(w)
        if orientation == Qt.Orientation.Horizontal:
            w.setMinimumWidth(max(w.minimumWidth(), min_px))
        else:
            w.setMinimumHeight(max(w.minimumHeight(), min_px))
    for i, f in enumerate(stretch):
        s.setStretchFactor(i, f)
    style(s)
    remembered = (load() or {}).get(name) if (name and load) else None
    if isinstance(remembered, list) and len(remembered) == s.count() and all(
            isinstance(v, int) and v > 0 for v in remembered):
        s.setSizes(remembered)
    elif sizes:
        s.setSizes(list(sizes))
    if name and save is not None:
        timer = QTimer(s)                       # save once the drag settles, not on every pixel
        timer.setSingleShot(True)
        timer.setInterval(600)
        timer.timeout.connect(lambda: save({name: [int(v) for v in s.sizes()]}))
        s.splitterMoved.connect(lambda *_: timer.start())
    return s
