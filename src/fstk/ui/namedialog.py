"""Name a capture folder whose file names do not say what is on it: a film, or an episode of a series (ADR 0015).

Shown by "Add from folder…" when the folder's names carry no known series and single SxxEyy (anything that is not a
Star Trek capture set named the Archive's way). The person picks the kind and fills in a few fields; the dialog shows
the project id and the delivered file name as they type, and returns a ``ProjectName``.
"""
from __future__ import annotations

import re
from pathlib import Path

from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QRadioButton,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from fstk.core.errors import FstkError
from fstk.core.identity import suggest_series_code
from fstk.stages.remux import final_stem
from fstk.workspace.episodes import ProjectName

YEAR_RE = re.compile(r"(?<!\d)(19[2-9]\d|20[0-4]\d)(?!\d)")
NO_YEAR = 0


def guess_from_folder(folder: str | Path) -> tuple[str, int | None]:
    """A starting title and year from the folder's name ("Aliens (1986) side A" → "Aliens", 1986); only a guess the
    person edits, never recorded as found."""
    name = Path(str(folder)).name.replace("_", " ").replace(".", " ")
    year_m = YEAR_RE.search(name)
    year = int(year_m.group(1)) if year_m else None
    title = name[:year_m.start()] if year_m else name
    title = re.sub(r"\b(side|disc|disk|cav|clv|ld|laserdisc|captures?|rip)\b.*$", "", title, flags=re.IGNORECASE)
    return " ".join(title.strip(" -([").split()), year


SIDE_RE = re.compile(r"\bside\s*([1-9]|[A-L])\b", re.IGNORECASE)


def guess_side(folder: str | Path) -> int | None:
    """"Aliens side 2" or "side B" → 2: only a starting guess for the side fields."""
    m = SIDE_RE.search(Path(str(folder)).name.replace("_", " "))
    if not m:
        return None
    v = m.group(1).upper()
    return int(v) if v.isdigit() else ord(v) - ord("A") + 1


class NameDialog(QDialog):
    """``name`` holds the ``ProjectName`` after Accept."""

    def __init__(self, folder: str | Path, *, why: str = "", series: dict[str, str] | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("What is on this disc?")
        self.name: ProjectName | None = None
        self._code_edited = False
        self.series_known = dict(series or {})          # code → name of series already used on this machine
        title, year = guess_from_folder(folder)

        lay = QVBoxLayout(self)
        intro = QLabel(f"<b>{Path(str(folder)).name}</b><br>{why or 'Its file names do not say what is on it.'} "
                       "Name it once; the project and the delivered file are named from this.")
        intro.setWordWrap(True)
        lay.addWidget(intro)

        self.film_btn, self.series_btn = QRadioButton("A film (or another one-off programme)"), \
            QRadioButton("An episode of a series")
        self.kind = QButtonGroup(self)
        for i, b in enumerate((self.film_btn, self.series_btn)):
            self.kind.addButton(b, i)
            lay.addWidget(b)
        self.film_btn.setChecked(True)

        self.pages = QStackedWidget()
        film = QWidget()
        ff = QFormLayout(film)
        self.film_title = QLineEdit(title)
        self.film_title.setPlaceholderText("e.g. Aliens")
        self.film_year = QSpinBox()
        self.film_year.setRange(NO_YEAR, 2100)
        self.film_year.setSpecialValueText("unknown")
        self.film_year.setValue(year or NO_YEAR)
        self.film_sides = QSpinBox()
        self.film_sides.setRange(1, 12)
        self.film_sides.setToolTip("How many LaserDisc sides the film fills. Each side is its own project; the last "
                                   "side's delivery joins them into one file (ADR 0017).")
        self.film_side = QSpinBox()
        self.film_side.setRange(1, 1)
        self.film_side.setToolTip("Which side these captures are")
        side_guess = guess_side(folder)
        ff.addRow("Title", self.film_title)
        ff.addRow("Year", self.film_year)
        ff.addRow("Sides", self.film_sides)
        ff.addRow("This is side", self.film_side)
        if side_guess and side_guess > 1:          # "side B": a film on several sides; "side A" says nothing yet
            self.film_sides.setValue(side_guess)
            self.film_side.setRange(1, self.film_sides.value())
            self.film_side.setValue(side_guess)
        self.film_side.setEnabled(self.film_sides.value() > 1)
        self.pages.addWidget(film)

        ser = QWidget()
        sf = QFormLayout(ser)
        self.series_name = QComboBox()
        self.series_name.setEditable(True)
        self.series_name.addItems(sorted(set(self.series_known.values()), key=str.casefold))
        self.series_name.setCurrentText(title)
        self.series_name.lineEdit().setPlaceholderText("e.g. Twin Peaks")
        self.series_code = QLineEdit()
        self.series_code.setMaxLength(8)
        self.series_code.setToolTip("A short code for the series (2-8 letters or digits, starting with a letter); "
                                    "it names the project's folders. Suggested from the name.")
        self.season, self.number = QSpinBox(), QSpinBox()
        self.season.setRange(1, 99)
        self.number.setRange(1, 999)
        self.ep_title = QLineEdit()
        self.ep_title.setPlaceholderText("optional")
        self.episodes = QSpinBox()
        self.episodes.setRange(1, 12)
        self.episodes.setToolTip("Several episodes on this side: the side is delivered as one file and then one file "
                                 "per episode, numbered on from the episode above (ADR 0018)")
        sf.addRow("Series", self.series_name)
        sf.addRow("Code", self.series_code)
        sf.addRow("Season", self.season)
        sf.addRow("Episode", self.number)
        sf.addRow("Episode title", self.ep_title)
        sf.addRow("Episodes on this side", self.episodes)
        self.pages.addWidget(ser)
        lay.addWidget(self.pages)

        self.preview = QLabel()
        self.preview.setWordWrap(True)
        lay.addWidget(self.preview)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)

        self.kind.idToggled.connect(lambda *_: self._update())
        self.series_name.currentTextChanged.connect(self._name_changed)
        self.series_code.textEdited.connect(self._code_typed)
        for w in (self.film_title, self.ep_title):
            w.textChanged.connect(self._update)
        for w in (self.film_year, self.season, self.number, self.film_side, self.episodes):
            w.valueChanged.connect(self._update)
        self.film_sides.valueChanged.connect(self._sides_changed)
        self._name_changed(self.series_name.currentText())

    # ------------------------------------------------------------------ fields
    def _sides_changed(self, n: int) -> None:
        self.film_side.setRange(1, max(1, n))
        self.film_side.setEnabled(n > 1)
        self._update()

    def _name_changed(self, text: str) -> None:
        if not self._code_edited:
            known = {v.casefold(): k for k, v in self.series_known.items()}
            code = known.get(text.strip().casefold())
            if code is None:
                try:
                    code = suggest_series_code(text, taken=set(self.series_known))
                except FstkError:
                    code = ""
            self.series_code.setText(code)
        self._update()

    def _code_typed(self, text: str) -> None:
        self._code_edited = bool(text)
        upper = text.upper()
        if upper != text:
            pos = self.series_code.cursorPosition()
            self.series_code.setText(upper)
            self.series_code.setCursorPosition(pos)
        self._update()

    def current(self) -> ProjectName:
        """The name as the fields stand; raises FstkError saying what is missing or wrong."""
        if self.film_btn.isChecked():
            year = self.film_year.value() or None
            sides = self.film_sides.value()
            return ProjectName.film(self.film_title.text(), year, side=self.film_side.value() if sides > 1 else 0,
                                    sides=sides if sides > 1 else 0)
        name = self.series_name.currentText().strip()
        code = self.series_code.text().strip().upper()
        if not name:
            raise FstkError("name the series")
        if not code:
            raise FstkError("give the series a code (2-8 letters or digits, starting with a letter)")
        used_by = self.series_known.get(code)
        if used_by and used_by.casefold() != name.casefold():
            raise FstkError(f"the code {code} is already {used_by!r} on this computer; choose another")
        self.ep_title.setEnabled(self.episodes.value() == 1)
        return ProjectName.series_episode(code, self.season.value(), self.number.value(), title=self.ep_title.text(),
                                          series_name="" if code in ("DS9", "VOY", "TNG") else name,
                                          episodes=self.episodes.value())

    def _update(self) -> None:
        self.pages.setCurrentIndex(0 if self.film_btn.isChecked() else 1)
        ok = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        try:
            name = self.current()
        except FstkError as exc:
            self.preview.setText(f"<span style='color:#b45309'>{exc}</span>")
            ok.setEnabled(False)
            return
        stem = final_stem(name.episode, name.title, name.sources_identity())
        self.preview.setText(f"Project <b>{name.episode}</b><br>Delivered as <b>{stem}.mkv</b>")
        ok.setEnabled(True)

    def accept(self) -> None:
        try:
            self.name = self.current()
        except FstkError:
            return
        super().accept()
