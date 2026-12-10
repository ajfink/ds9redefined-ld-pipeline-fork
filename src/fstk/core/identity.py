"""Project identity: a series episode or a film (ADR 0015).

Canonical identity is ``SERIES:CODE``:

* a series episode, ``SERIES:SxxEyy`` (``DS9:S01E20``, ``TWINPEAKS:S02E104``): any series code of 2–8 letters/digits
  starting with a letter. A bare ``SxxEyy`` means DS9, which keeps v38's historical behaviour;
* a film or other one-off programme, ``FILM:<CODE>`` (``FILM:ALIENS-1986``), CODE made from its title and year.

The registry names series (titles, DS9's legacy paths); it does not gate them, so a series named on one machine is
readable on every other.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .errors import IdentityError

EPISODE_CODE_RE = re.compile(r"^S(\d{2})E(\d{2,3})$", re.IGNORECASE)
SERIES_CODE_RE = re.compile(r"^[A-Z][A-Z0-9]{1,7}$")
FILM_CODE_RE = re.compile(r"^[A-Z0-9](?:[A-Z0-9]|-(?=[A-Z0-9])){0,47}$")
FILM_CODE_MAX = 48

DEFAULT_SERIES = "DS9"
FILM = "FILM"

#: Known series. ``legacy_paths`` keeps v38's un-namespaced artifact paths for DS9.
SERIES: dict[str, dict] = {
    "DS9": {"title": "Star Trek: Deep Space Nine", "legacy_paths": True},
    "VOY": {"title": "Star Trek: Voyager", "legacy_paths": False},
    "TNG": {"title": "Star Trek: The Next Generation", "legacy_paths": False},
    FILM: {"title": "Film", "legacy_paths": False},
}


def register_series(code: str, title: str, *, legacy_paths: bool = False) -> None:
    code = code.upper()
    if not SERIES_CODE_RE.fullmatch(code):
        raise IdentityError(f"invalid series code {code!r}")
    SERIES[code] = {"title": title, "legacy_paths": legacy_paths}


@dataclass(frozen=True, order=True)
class EpisodeId:
    series: str
    code: str

    @property
    def is_film(self) -> bool:
        return self.series == FILM

    def _episode_parts(self) -> tuple[int, int]:
        m = None if self.is_film else EPISODE_CODE_RE.fullmatch(self.code)
        if m is None:
            raise IdentityError(f"{self.canonical} is a film: it has no season or episode number")
        return int(m.group(1)), int(m.group(2))

    @property
    def season(self) -> int:
        return self._episode_parts()[0]

    @property
    def number(self) -> int:
        return self._episode_parts()[1]

    @property
    def canonical(self) -> str:
        return f"{self.series}:{self.code}"

    @property
    def artifact_component(self) -> str | None:
        """Path namespace for artifacts; ``None`` keeps v38 DS9 paths unchanged."""
        return None if (SERIES.get(self.series) or {}).get("legacy_paths") else self.series

    @property
    def slug(self) -> str:
        """Filesystem-safe, lowercase identifier (``ds9-s01e20``)."""
        return f"{self.series}-{self.code}".lower()

    def __str__(self) -> str:
        return self.canonical

    @classmethod
    def parse(cls, value: str, series: str | None = None) -> EpisodeId:
        raw = str(value or "").strip()
        if ":" in raw:
            embedded, raw = raw.split(":", 1)
            if series and embedded.upper() != series.upper():
                raise IdentityError(f"episode identity {value!r} conflicts with series {series!r}")
            series = embedded
        chosen = (series or DEFAULT_SERIES).strip().upper()
        if not SERIES_CODE_RE.fullmatch(chosen):
            raise IdentityError(f"invalid series code {chosen!r} in {value!r}: 2-8 letters or digits, starting "
                                "with a letter")
        code = raw.upper()
        if chosen == FILM:
            if not FILM_CODE_RE.fullmatch(code):
                raise IdentityError(f"a film's code is letters, digits and single hyphens (at most {FILM_CODE_MAX}), "
                                    f"got {value!r}")
            return cls(chosen, code)
        if not EPISODE_CODE_RE.fullmatch(raw):
            raise IdentityError(f"episode must be SxxEyy or SERIES:SxxEyy (or FILM:<title-year>), got {value!r}")
        return cls(chosen, code)

    @classmethod
    def film(cls, title: str, year: int | str | None = None) -> EpisodeId:
        """``FILM:ALIENS-1986`` from "Aliens" and 1986 (see ``film_code``)."""
        return cls(FILM, film_code(title, year))

    @classmethod
    def film_side(cls, title: str, year: int | str | None, side: int) -> EpisodeId:
        """``FILM:ALIENS-1986-SIDE-2``: one side of a film on several sides (ADR 0017)."""
        suffix = f"-SIDE-{int(side)}"
        return cls(FILM, film_code(title, year, room=FILM_CODE_MAX - len(suffix)) + suffix)

    @classmethod
    def episode(cls, series: str, season: int, number: int) -> EpisodeId:
        return cls.parse(f"{series}:S{int(season):02d}E{int(number):02d}")


def _ascii_words(text: str) -> list[str]:
    import unicodedata

    plain = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return re.findall(r"[A-Za-z0-9]+", plain.replace("'", "").replace("\u2019", ""))


def film_code(title: str, year: int | str | None = None, *, room: int = FILM_CODE_MAX) -> str:
    """Upper-case title words joined by hyphens, then the year: "Alien³" 1992 → ``ALIEN3-1992``; "Star Wars: Episode
    IV" → ``STAR-WARS-EPISODE-IV``. Cut at a word boundary to fit ``room`` (``FILM_CODE_MAX``) with the year kept."""
    words = [w.upper() for w in _ascii_words(title)]
    tail = [str(int(year))] if str(year or "").strip().isdigit() else []
    if not words:
        raise IdentityError(f"a film needs a title with letters or digits, got {title!r}")
    room = room - (len(tail[0]) + 1 if tail else 0)
    kept: list[str] = []
    for w in words:
        if len("-".join([*kept, w])) > room:
            break
        kept.append(w)
    if not kept:
        kept = [words[0][:room]]
    return "-".join(kept + tail)


def suggest_series_code(name: str, *, taken: set[str] | frozenset[str] = frozenset()) -> str:
    """A series code for a name the person typed: its initials when it has 2+ words ("Twin Peaks" → ``TP``), else its
    first letters ("Columbo" → ``COLUMBO``), never one of ``taken`` or a reserved code (a digit is added)."""
    words = [w.upper() for w in _ascii_words(name)]
    if not words:
        raise IdentityError(f"a series needs a name with letters or digits, got {name!r}")
    base = "".join(w[0] for w in words) if len(words) > 1 else words[0]
    base = re.sub(r"^[^A-Z]+", "", base)[:8] or "SERIES"
    if len(base) < 2:
        base = (base + words[0][1:])[:8] if len(words[0]) > 1 else base + "S"
    avoid = {c.upper() for c in taken} | set(SERIES)
    code, n = base, 2
    while code in avoid:
        suffix = str(n)
        code, n = base[:8 - len(suffix)] + suffix, n + 1
    return code
