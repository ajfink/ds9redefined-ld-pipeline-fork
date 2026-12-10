# Ported verbatim from v38 scripts/local_source.py (tools/port_v38.py). Do not hand-edit ported logic
# without a characterization test that states the intended behaviour change.
"""Inventory a selected local LaserDisc rip without claiming Archive verification."""
from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EPISODE_RE = re.compile(r"S\d{2}E\d{2,3}(?!\d)", re.IGNORECASE)
SERIES_PREFIX_RE = re.compile(r"\b(DS9|VOY|TNG)-", re.IGNORECASE)
CAPTURE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")
EDGE_BYTES = 4 * 1024 * 1024
RAW_RF_SUFFIXES = (".lds", ".ldf", ".s16", ".raw")
AMBIGUOUS_RF_SUFFIXES = (".flac", ".wav")


class LocalSourceError(ValueError):
    pass


def _selected_root(path_value: str | Path) -> tuple[Path, Path | None]:
    selected = Path(path_value).expanduser()
    if not selected.is_absolute():
        raise LocalSourceError("local source selection must be an absolute path")
    if selected.is_symlink():
        raise LocalSourceError("local source selection must not be a symbolic link")
    selected = selected.resolve(strict=False)
    if not selected.exists():
        raise LocalSourceError(f"selected local source does not exist: {selected}")
    if selected.is_dir():
        return selected, None
    if selected.is_file() and selected.name.casefold().endswith(
            (".tbc", ".tbc.json", ".efm", ".efm.7z", "download-manifest.csv")):
        return selected.parent, selected
    if selected.is_file() and selected.suffix.casefold() in RAW_RF_SUFFIXES:
        raise LocalSourceError(
            f"raw RF capture detected ({selected.suffix}); this intake currently needs decoded .tbc files. "
            "Raw-RF decoding is planned but not implemented yet")
    if selected.is_file() and selected.suffix.casefold() in AMBIGUOUS_RF_SUFFIXES:
        raise LocalSourceError(
            f"{selected.suffix} alone does not identify the source format (it may be audio or RF); "
            "identify its format or select a decoded TBC folder. Raw-RF decoding is not implemented yet")
    raise LocalSourceError(
        "select a folder or one existing TBC, TBC JSON, EFM, or download-manifest.csv file")


def capture_labels(stems: list[str]) -> dict[str, str]:
    """Each capture's label, by TBC stem. Deliberate change from v38 (ADR 0015 phase 1, owner 2026-12-10): when every
    stem ends in its own ``-<label>`` (letters then letters/digits, as ``DS9-S01E20-…-L1``), those are the labels, as
    before; otherwise (``ALIENS_A``, ``side1``, two captures both ending ``-final``) the captures are numbered C1, C2,
    … in name order, instead of being refused."""
    tails = {stem: stem.rsplit("-", 1)[-1] if "-" in stem else "" for stem in stems}
    if all(CAPTURE_RE.fullmatch(t) for t in tails.values()) and \
            len({t.casefold() for t in tails.values()}) == len(stems):
        return tails
    return {stem: f"C{i}" for i, stem in enumerate(sorted(stems, key=str.casefold), start=1)}


def inspect_local_source(path_value: str | Path) -> dict[str, Any]:
    """Validate pairing/identity and return a lightweight inventory without reading media payloads."""
    source_dir, selected_file = _selected_root(path_value)
    tbc_paths = sorted((p for p in source_dir.iterdir()
                        if p.is_file() and p.suffix.casefold() == ".tbc"),
                       key=lambda p: p.name.casefold())
    if not tbc_paths:   # one capture is enough (deliberate change, owner 2026-12-10: it is rendered unstacked)
        raw_rf = sorted(p.name for p in source_dir.iterdir()
                        if p.is_file() and p.suffix.casefold() in RAW_RF_SUFFIXES)
        ambiguous = sorted(p.name for p in source_dir.iterdir()
                           if p.is_file() and p.suffix.casefold() in AMBIGUOUS_RF_SUFFIXES)
        if raw_rf:
            raise LocalSourceError(
                "raw RF capture(s) detected: " + ", ".join(raw_rf[:6]) +
                ". This intake currently needs decoded .tbc captures; raw-RF decoding is planned but not implemented yet")
        if not tbc_paths and ambiguous:
            raise LocalSourceError(
                "only .flac/.wav files were found and their role is ambiguous (audio vs RF); "
                "identify the format or select a decoded TBC folder")
        raise LocalSourceError("no TBC capture found: select the folder with the .tbc and .tbc.json files ld-decode "
                               "wrote")

    archive_ids: set[str] = set()
    optional_manifest_warning = ""
    csv_path = source_dir / "download-manifest.csv"
    if csv_path.is_file():
        try:
            import csv
            with csv_path.open(newline="", encoding="utf-8-sig") as stream:
                reader = csv.DictReader(stream)
                if "ArchiveId" in (reader.fieldnames or []):
                    rows = list(reader)
                    archive_ids = {str(row.get("ArchiveId", "")).strip() for row in rows
                                   if str(row.get("ArchiveId", "")).strip()}
                else:
                    optional_manifest_warning = "existing download-manifest.csv has no ArchiveId column; ignored for local identity"
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            optional_manifest_warning = f"existing download-manifest.csv could not be read and was ignored: {exc}"
        if len(archive_ids) > 1:
            optional_manifest_warning = f"existing download-manifest.csv has multiple Archive IDs and was ignored: {sorted(archive_ids)}"
            archive_ids.clear()

    candidates: list[dict[str, Any]] = []
    labels: set[str] = set()
    named = capture_labels([p.stem for p in tbc_paths])
    codes: set[str] = set()
    file_codes: set[str] = set()
    series_codes: set[str] = set()
    for tbc in tbc_paths:
        if tbc.is_symlink():
            raise LocalSourceError(f"TBC source is a symbolic link: {tbc.name}")
        sidecar = Path(str(tbc) + ".json")
        if not sidecar.is_file():
            raise LocalSourceError(f"TBC capture has no matching JSON sidecar: {sidecar.name}")
        if sidecar.is_symlink():
            raise LocalSourceError(f"TBC JSON sidecar is a symbolic link: {sidecar.name}")
        stem = tbc.stem
        label = named[stem]
        if label.casefold() in labels:
            raise LocalSourceError(f"capture labels are not unique: {label}")
        labels.add(label.casefold())
        codes.update(code.upper() for code in EPISODE_RE.findall(tbc.name))
        file_codes.update(code.upper() for code in EPISODE_RE.findall(tbc.name))
        series_codes.update(match.upper() for match in SERIES_PREFIX_RE.findall(tbc.name))
        efm_candidates = [p for p in (source_dir / f"{stem}.efm", source_dir / f"{stem}.efm.7z")
                          if p.is_file()]
        if len(efm_candidates) > 1:
            raise LocalSourceError(f"multiple EFM candidates for capture {label}: {[p.name for p in efm_candidates]}")
        if efm_candidates and efm_candidates[0].is_symlink():
            raise LocalSourceError(f"EFM source is a symbolic link: {efm_candidates[0].name}")
        analogue = next((p for p in (source_dir / f"{stem}{sfx}" for sfx in (".pcm", ".wav", ".flac"))
                         if p.is_file() and not p.is_symlink()), None)
        candidates.append({"label": label, "tbc": tbc, "json": sidecar,
                           "efm": efm_candidates[0] if efm_candidates else None,
                           # ld-decode's analogue sound beside the capture (CP176; x.efm.pcm is digital, never this)
                           "analogue": analogue})

    for candidate in (source_dir.name, selected_file.name if selected_file else ""):
        codes.update(code.upper() for code in EPISODE_RE.findall(candidate))
        series_codes.update(match.upper() for match in SERIES_PREFIX_RE.findall(candidate))
    for item in archive_ids:
        codes.update(code.upper() for code in EPISODE_RE.findall(item))
        series_codes.update(match.upper() for match in SERIES_PREFIX_RE.findall(item))
    # ADR 0015 (deliberate change from v38): a folder whose names do not say exactly one episode of a known series
    # is not an error and is never taken for DS9; ``identified`` is False and the person names the project.
    if len(series_codes) > 1:
        raise LocalSourceError(f"local capture set contains multiple series prefixes: {sorted(series_codes)}")
    series_inferred = bool(series_codes)
    series = next(iter(series_codes), None)
    episode = next(iter(codes)) if len(codes) == 1 else None
    if series == "TNG" and archive_ids:
        raise LocalSourceError("TNG combined/extra items are not supported for single-episode local intake")

    if selected_file and selected_file.name.casefold() != "download-manifest.csv":
        selected_capture_files = {p.resolve() for row in candidates
                                  for p in (row["tbc"], row["json"], row["efm"], row["analogue"]) if p is not None}
        if selected_file.resolve() not in selected_capture_files:
            raise LocalSourceError(f"selected file is not part of the detected TBC capture set: {selected_file}")

    captures = []
    for row in candidates:
        record = {"label": row["label"]}
        for key in ("tbc", "json", "efm", "analogue"):
            path = row[key]
            record[f"{key}_file"] = path.name if path else ""
            record[f"{key}_bytes"] = path.stat().st_size if path else None
        captures.append(record)

    known = {p.name.casefold() for row in candidates for p in (row["tbc"], row["json"], row["efm"], row["analogue"])
             if p is not None}
    if csv_path.is_file():
        known.add(csv_path.name.casefold())
    ignored = sorted(p.name for p in source_dir.iterdir()
                     if p.is_file() and p.name.casefold() not in known)
    raw_rf_files = sorted(p.name for p in source_dir.iterdir()
                          if p.is_file() and p.suffix.casefold() in RAW_RF_SUFFIXES)
    return {
        "schema": "ld-pipeline-local-source-scan-v1",
        "source_dir": str(source_dir),
        "selected_path": str(selected_file.resolve() if selected_file else source_dir),
        "episode": episode,
        "series": series,
        "series_inferred": series_inferred,
        "identified": bool(series and episode),
        "episode_codes": sorted(codes),
        "file_episode_codes": sorted(file_codes),
        "archive_id_hint": next(iter(archive_ids), ""),
        "download_manifest_present": csv_path.is_file(),
        "optional_manifest_warning": optional_manifest_warning,
        "captures": captures,
        "raw_rf_files": raw_rf_files,
        "ignored_files": ignored,
    }


def fingerprint_file(path: Path, policy: str = "balanced") -> dict[str, Any]:
    """Hash every file or, for large media, hash its first and last blocks."""
    if policy not in ("balanced", "full"):
        raise LocalSourceError("fingerprint policy must be 'balanced' or 'full'")
    before = path.stat()
    full = policy == "full" or before.st_size <= EDGE_BYTES * 2
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        if full:
            for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
                digest.update(block)
        else:
            digest.update(stream.read(EDGE_BYTES))
            stream.seek(max(0, before.st_size - EDGE_BYTES))
            digest.update(stream.read(EDGE_BYTES))
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise LocalSourceError(f"source file changed while it was fingerprinted: {path}")
    return {"size_bytes": before.st_size, "mtime_ns": before.st_mtime_ns,
            "sha256": digest.hexdigest(), "hash_scope": "full" if full else "first-last-4MiB"}


def build_local_source_report(scan: dict[str, Any], *, policy: str = "balanced") -> dict[str, Any]:
    if scan.get("schema") != "ld-pipeline-local-source-scan-v1":
        raise LocalSourceError("unsupported local-source scan record")
    root = Path(scan["source_dir"])
    captured = []
    for capture in scan["captures"]:
        row = {"label": capture["label"], "files": {}}
        for key in ("tbc", "json", "efm", "analogue"):
            name = capture.get(f"{key}_file")
            if not name:
                continue
            row["files"][key] = {"name": name, **fingerprint_file(root / name, policy)}
        captured.append(row)
    return {
        "schema": "ld-pipeline-local-source-inventory-v1",
        "created_utc": datetime.now(UTC).isoformat(),
        "episode": scan["episode"],
        "source_mode": "local-inventory",
        "source_dir": scan["source_dir"],
        "selected_path": scan["selected_path"],
        "archive_id_hint": scan.get("archive_id_hint", ""),
        "archive_verified": False,
        "verification_method": "local SHA-256 file fingerprint; not proof of Archive origin or authenticity",
        "fingerprint_policy": policy,
        "captures": captured,
        "raw_rf_files": scan.get("raw_rf_files", []),
        "ignored_files": scan.get("ignored_files", []),
    }


def find_capture_folders(root: str | Path, *, depth: int = 2, limit: int = 400) -> list[Path]:
    """Folders at or under ``root`` (to ``depth`` levels) that hold at least one ``.tbc`` file.

    Works on mapped drives and UNC shares (``\\\\nas\\share``); unreadable folders are skipped.
    """
    base = Path(root)
    found: list[Path] = []

    def walk(folder: Path, level: int) -> None:
        if len(found) >= limit:
            return
        try:
            entries = sorted(folder.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            return
        if any(p.suffix.casefold() == ".tbc" for p in entries if not p.is_dir()):
            found.append(folder)
            return
        if level < depth:
            for p in entries:
                try:
                    if p.is_dir() and not p.name.startswith(("$", ".")):
                        walk(p, level + 1)
                except OSError:
                    continue

    walk(base, 0)
    return found
