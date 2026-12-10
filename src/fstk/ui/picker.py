"""Episode picker: browse the DS9 / VOY / TNG catalog with this machine's local state.

Series → Season → Episode tree (title, captures, raw EFM, size, local state). Search accepts
natural requests ("DS9 season 2 episode 18", "voyager S01E01") or title words. Entries that are
not selectable (Emissary two-part, TNG combined item) are shown with the reason and cannot be
started. Creating a workspace never downloads; the intake plan does that, behind the space gate.
With a shared workspace (ADR 0002) an "Other devices" column shows where else each episode is held,
and an episode another machine handed to this one can be adopted here.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from fstk.catalog.index import PAIR_NOTE
from fstk.core.errors import FstkError

STATE_COLOURS = {"workspace": "#1565c0", "downloaded": "#2e7d32", "partial": "#ef6c00",
                 "remote": "#616161", "lookup-only": "#9e9e9e"}
SERIES_NAMES = {"DS9": "Deep Space Nine", "VOY": "Voyager", "TNG": "The Next Generation"}
ROLE_ENTRY = Qt.ItemDataRole.UserRole


class EpisodePicker(QDialog):
    def __init__(self, services, *, actor: str, parent=None):
        super().__init__(parent)
        self.handed = None    # peer Presence that handed the selected episode to this device
        self.services, self.actor = services, actor
        self.chosen = None  # EpisodeId of the created/opened workspace
        self.setWindowTitle("Choose an episode")
        self.resize(1100, 680)
        index = services.catalog()
        summary = index.summary()

        self.search = QLineEdit()
        self.search.setPlaceholderText('Search: "DS9 season 2 episode 18", "voyager S01E01", or title words')
        self.search.textChanged.connect(self.populate)
        self.series = QComboBox()
        self.series.addItems(["All series", "DS9", "VOY", "TNG"])
        self.series.currentIndexChanged.connect(self.populate)
        self.only_local = QCheckBox("Only episodes on this machine")
        self.only_local.toggled.connect(self.populate)
        self.extended = QCheckBox("Special extended episode")
        self.extended.toggled.connect(self.set_extended)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Episode", "Title", "Captures", "EFM", "GiB", "Local", "Other devices"])
        header = self.tree.header()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.tree.currentItemChanged.connect(self.show_entry)
        self.tree.itemSelectionChanged.connect(self.selection_changed)
        self.tree.itemDoubleClicked.connect(lambda *_: self.accept_selection())
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)

        self.create_btn = QPushButton("Create workspace")
        self.open_btn = QPushButton("Open workspace")
        self.local_btn = QPushButton("From local folder…")
        self.adopt_btn = QPushButton("Adopt from other device")
        self.adopt_btn.clicked.connect(self.adopt_selection)
        self.adopt_btn.setEnabled(False)
        close = QPushButton("Close")
        self.create_btn.clicked.connect(self.accept_selection)
        self.open_btn.clicked.connect(self.accept_selection)
        self.local_btn.clicked.connect(self.from_local)
        close.clicked.connect(self.reject)

        default_dl = str(self.services.profile.sources.get("downloads_root") or "")
        self.dl_base = ""                                     # this episode's own choice ("" = the app's folder)
        self.dl_label = QLabel()
        self.dl_label.setWordWrap(True)
        self.dl_choose = QPushButton("Download to…")
        self.dl_choose.clicked.connect(self.choose_download_folder)
        self.dl_default = QPushButton("Download to default")
        self.dl_default.clicked.connect(lambda: self.set_download_base(""))
        self.dl_default_path = default_dl
        self.begin = False                                    # True: the caller starts intake once this closes
        self.begin_list: list = []                            # the episodes whose intake to start (list order)
        self.bring_after = False                              # adopted with media to bring over
        self.adopted_report = None                            # set when an episode was taken over here
        self.begin_btn = QPushButton("Begin download")
        self.begin_btn.setEnabled(False)
        self.begin_btn.clicked.connect(self.begin_download)
        dlrow = QHBoxLayout()
        dlrow.addWidget(self.dl_label, 1)
        dlrow.addWidget(self.dl_choose)
        dlrow.addWidget(self.dl_default)
        self.no_dvd = QCheckBox("No DVD (LaserDisc only)")
        self.no_dvd.setObjectName("no_dvd")
        dlrow.addWidget(self.no_dvd)
        dlrow.addWidget(self.begin_btn)
        self.set_download_base("")
        from fstk.ui.tips import apply_tips

        apply_tips(self, {
            "search": "Type a series, season, episode or title words. Searches the archive catalog snapshot.",
            "series": "Limit the list to one series.",
            "only_local": "Show only episodes that already have a workspace, a download or a partial download "
                          "on this computer.",
            "tree": "The archive catalog. Double-click an episode to create or open its workspace.",
            "detail": "What is known about the selected episode: captures, sizes, where it is held.",
            "create_btn": "Create a workspace for the selected episode. Nothing is downloaded until intake runs, "
                          "and only after the free-space check.",
            "open_btn": "Open the existing workspace of the selected episode.",
            "extended": "One story told in two episodes next to each other (Emissary, S01E01 + S01E02). Tick this, then "
                        "select both parts (Ctrl-click). They become a linked pair: one DVD choice for both, run one "
                        "after the other, and Part II is lined up on the DVD where Part I ends.",
            "dl_choose": "Pick the folder this episode's captures are downloaded into (a folder named like the "
                         "others is made inside it). Only this episode: the app's downloads folder in Settings "
                         "does not change. The downloads are large; pick a drive with room.",
            "dl_default": "Download this episode into the app's default downloads folder (Settings → Folders).",
            "begin_btn": "Create the workspace if needed and start downloading the selected episode now "
                         "(intake, after the free-space check). Needs an episode selected.",
            "no_dvd": "Record that the episodes you begin have no DVD: they take the LaserDisc-only route (no DVD "
                      "alignment, no DVD 5.1 or subtitles). An episode that already has a DVD recorded keeps it.",
            "local_btn": "Use captures you already have in a folder or on a network share, instead of downloading.",
            "adopt_btn": "Take over an episode another computer handed off (shared workspace).",
        })
        close.setToolTip("Close without choosing.")
        top = QHBoxLayout()
        top.addWidget(self.search, 1)
        top.addWidget(self.series)
        top.addWidget(self.only_local)
        top.addWidget(self.extended)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.addWidget(self.tree)
        split.addWidget(self.detail)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        from fstk.ui.panes import style

        style(split)
        buttons = QHBoxLayout()
        buttons.addWidget(QLabel(f"Catalog snapshot {str(summary['generated_at_utc'])[:10]} · "
                                 f"{summary['selectable']} startable episodes"))
        buttons.addStretch(1)
        for b in (self.local_btn, self.adopt_btn, self.open_btn, self.create_btn, close):
            buttons.addWidget(b)
        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(split, 1)
        self.machines_line = QLabel("")
        self.machines_line.setWordWrap(True)
        self.machines_line.setToolTip("What each computer in the shared workspace is doing (each reports once a "
                                      "minute). To move an episode to a free one: Episode › Hand off….")
        layout.addWidget(self.machines_line)
        layout.addLayout(dlrow)
        layout.addLayout(buttons)
        self.populate()
        if getattr(services, "profile", None) is not None and services.profile.shared_root:
            from fstk.ui.machines_view import load_async, summary_line

            load_async(services.machines, lambda rows: self.machines_line.setText(summary_line(rows)), self)

    # ---------------------------------------------------------------- tree
    def populate(self) -> None:
        index = self.services.catalog()
        entries = index.search(self.search.text())
        series = self.series.currentText()
        if series != "All series":
            entries = [e for e in entries if e.series == series]
        self.tree.clear()
        groups: dict[tuple[str, int], QTreeWidgetItem] = {}
        tops: dict[str, QTreeWidgetItem] = {}
        cov = index.coverage()
        shown = 0
        self.presence = self.services.all_presence()
        for e in entries:
            status = self.services.local_status(e)
            if self.only_local.isChecked() and status.state not in ("workspace", "downloaded", "partial"):
                continue
            if e.series not in tops:
                top = QTreeWidgetItem([e.series, SERIES_NAMES[e.series]])
                top.setToolTip(1, cov[e.series].note)
                self.tree.addTopLevelItem(top)
                tops[e.series] = top
            key = (e.series, e.season)
            if key not in groups:
                g = QTreeWidgetItem([f"Season {e.season}"])
                tops[e.series].addChild(g)
                groups[key] = g
            gib = f"{(e.selected_bytes or 0) / 1024 ** 3:.0f}" if e.selected_bytes else ""
            others = [p for p in self.presence.get(e.episode_id.canonical, []) if not p.mine]
            item = QTreeWidgetItem([e.code, e.title_hint, str(len(e.capture_labels) or ""),
                                    "" if e.raw_efm_count is None else str(e.raw_efm_count), gib, status.state,
                                    ", ".join(f"{p.device.rsplit('-', 1)[0]} ({p.state})" for p in others)])
            item.setData(0, ROLE_ENTRY, (e, status))
            item.setForeground(5, QColor(STATE_COLOURS.get(status.state, "#616161")))
            if not e.selectable:
                for col in range(7):
                    item.setForeground(col, QColor("#9e9e9e"))
            groups[key].addChild(item)
            shown += 1
        for g in groups.values():                     # a season row says what is inside before it is opened
            kids = [g.child(i).data(0, ROLE_ENTRY) for i in range(g.childCount())]
            here = sum(1 for k in kids if k and k[1].state in ("workspace", "downloaded", "partial"))
            g.setText(1, f"{len(kids)} episodes" + (f" · {here} on this computer" if here else ""))
        expand = bool(self.search.text().strip()) or self.only_local.isChecked() or shown < 40
        for top in tops.values():
            top.setExpanded(True)
            for i in range(top.childCount()):
                top.child(i).setExpanded(expand)
        self.show_entry(self.tree.currentItem())

    def selected(self):
        item = self.tree.currentItem()
        return item.data(0, ROLE_ENTRY) if item is not None else None

    # ---------------------------------------------------------------- special extended episode (linked pair)
    def set_extended(self, on: bool) -> None:
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.create_btn.setText("Create linked pair" if on else "Create workspace")
        self.selection_changed()

    def pair_selection(self) -> list:
        """The selected episodes (entry, status), in list order."""
        return [d for d in (i.data(0, ROLE_ENTRY) for i in self.tree.selectedItems()) if d]

    def pair_problem(self) -> str:
        """Why the selection is not a linked pair ('' when it is one)."""
        from fstk.workspace.episodes import adjacent_pair

        chosen = self.pair_selection()
        if len(chosen) != 2:
            return f"Select two episodes next to each other ({len(chosen)} selected)."
        try:
            adjacent_pair(chosen[0][0], chosen[1][0])
        except FstkError as exc:
            return str(exc)
        return ""

    def startable_selection(self) -> list:
        """The selected episodes that "Begin download" can start (selectable, or already a workspace), in list order."""
        return [d for d in self.pair_selection() if d[0].selectable or d[1].state == "workspace"]

    def selection_changed(self) -> None:
        if not self.extended.isChecked():
            n = len(self.startable_selection())
            self.begin_btn.setEnabled(n > 0)
            self.begin_btn.setText(f"Begin download ({n})" if n > 1 else "Begin download")
            self.update_download_label()
            return
        problem = self.pair_problem()
        self.create_btn.setEnabled(not problem)
        self.begin_btn.setEnabled(not problem)
        self.open_btn.setEnabled(False)
        self.adopt_btn.setEnabled(False)
        chosen = sorted(self.pair_selection(), key=lambda d: (d[0].season, d[0].episode))
        lines = ["Special extended episode (linked pair)", ""]
        for n, (e, st) in enumerate(chosen, start=1):
            lines.append(f"Part {n}: {e.series}:{e.code}  {e.title_hint}  "
                         f"({(e.selected_bytes or 0) / 1024 ** 3:.1f} GiB, {st.state})")
        if chosen:
            total = sum((e.selected_bytes or 0) for e, _ in chosen) / 1024 ** 3
            lines += ["", f"Both parts download {total:.1f} GiB."]
        lines += ["", problem or ("Ready: each part becomes its own project, linked. The DVD you choose for one part "
                                   "is used for both; the queue runs Part II after Part I; Part II is lined up on "
                                   "the DVD where Part I ends.")]
        self.detail.setPlainText("\n".join(lines))
        self.update_download_label()

    def show_entry(self, item, *_):
        if self.extended.isChecked():
            self.selection_changed()
            return
        data = item.data(0, ROLE_ENTRY) if item is not None else None
        self.create_btn.setEnabled(bool(data and data[0].selectable and data[1].state != "workspace"))
        self.open_btn.setEnabled(bool(data and data[1].state == "workspace"))
        n = len(self.startable_selection())
        self.begin_btn.setEnabled(n > 0 or bool(data and (data[0].selectable or data[1].state == "workspace")))
        self.adopt_btn.setEnabled(False)
        if not data:
            self.detail.setPlainText("Select an episode.")
            return
        e, st = data
        rows = getattr(self, "presence", {}).get(e.episode_id.canonical, [])
        others = [p for p in rows if not p.mine]
        self.handed = self.services.handed_to_me(e.episode_id) if others and st.state != "workspace" else None
        self.adopt_btn.setEnabled(self.handed is not None)
        lines = [f"{e.series}:{e.code}  {e.title_hint}", ""]
        if e.pair_only:
            import re

            story = re.sub(r",?\s*Part\s+[IVX\d]+$", "", e.title.strip(), flags=re.IGNORECASE) or e.title
            lines += [PAIR_NOTE.format(title=story), ""]
        lines += [f"Archive item : {e.identifier}", f"URL          : {e.url}",
                 f"Kind         : {e.kind}",
                 f"Captures     : {', '.join(e.capture_labels) or '—'}",
                 f"Raw EFM files: {'—' if e.raw_efm_count is None else e.raw_efm_count}",
                 f"Download size: {(e.selected_bytes or 0) / 1024 ** 3:.1f} GiB", "",
                 f"On this machine: {st.state} — {st.detail}"]
        if st.downloads_dir:
            lines.append(f"Capture folder : {st.downloads_dir}")
        if others:
            lines += ["", "Other devices:"] + [f"  • {p.describe()}" for p in others]
            if self.handed is not None:
                lines.append(f"  → handed to this device by {self.handed.device}: use “Adopt from other device”")
        elif getattr(self.services, "shared_problem", ""):
            lines += ["", f"Shared workspace: {self.services.shared_problem}"]
        if e.warnings:
            lines += ["", "Warnings:"] + [f"  • {w}" for w in e.warnings]
        if not e.selectable and not e.pair_only:
            lines += ["", f"Not startable: {e.reason}"]
        lines += ["", "Titles come from capture filenames; confirm against the captures/DVD.",
                  "Creating a workspace downloads nothing; the intake plan checks live Archive",
                  "metadata, MD5s and free space before any transfer."]
        self.detail.setPlainText("\n".join(lines))
        self.update_download_label()

    # ---------------------------------------------------------------- actions
    def accept_selection(self) -> None:
        if self.extended.isChecked():
            self.create_pair()
            return
        data = self.selected()
        if not data:
            return
        e, st = data
        try:
            if st.state == "workspace":
                self.chosen = e.episode_id
            elif e.selectable:
                existing = "error"
                ep = self.services.existing_for_catalog(e)
                if ep is not None:
                    existing = self.ask_existing(ep)
                    if not existing:
                        return
                self.chosen = self.services.create_from_catalog(e, actor=self.actor, existing=existing,
                                                                downloads_base=self.dl_base)
            else:
                return
        except FstkError as exc:
            QMessageBox.warning(self, "Cannot create workspace", str(exc))
            return
        self.accept()

    def begin_download(self) -> None:
        """Create (or open) the workspace of each selected episode, and ask the caller to start their intakes
        (``begin_list``, in list order). One episode: as before; several: each gets its own workspace and intake."""
        many = [] if self.extended.isChecked() else self.startable_selection()
        if len(many) > 1:
            self.begin_several(many)
            return
        self.begin = True
        self.accept_selection()
        if self.chosen is None:                               # cancelled or refused: nothing to begin
            self.begin = False
        else:
            self.begin_list = [self.chosen]

    def begin_several(self, chosen: list) -> None:
        started, problems = [], []
        for e, st in chosen:
            try:
                if st.state == "workspace":
                    started.append(e.episode_id)
                    continue
                existing = "error"
                ep = self.services.existing_for_catalog(e)
                if ep is not None:
                    existing = self.ask_existing(ep)
                    if not existing:
                        continue
                started.append(self.services.create_from_catalog(e, actor=self.actor, existing=existing,
                                                                  downloads_base=self.dl_base))
            except FstkError as exc:
                problems.append(f"{e.series}:{e.code}: {exc}")
        if problems:
            QMessageBox.warning(self, "Some episodes were not started", "\n".join(problems))
        if not started:
            return
        self.begin, self.begin_list, self.chosen = True, started, started[0]
        self.accept()

    # ------------------------------------------------------------ download folder
    def choose_download_folder(self) -> None:
        start = self.dl_base or self.dl_default_path
        folder = QFileDialog.getExistingDirectory(self, "Download this episode's captures into", start)
        if folder:
            self.set_download_base(folder)

    def set_download_base(self, folder: str) -> None:
        self.dl_base = folder
        self.dl_default.setEnabled(bool(folder))
        self.update_download_label()

    def update_download_label(self) -> None:
        import shutil

        where = self.dl_base or self.dl_default_path
        if not where:
            self.dl_label.setText("Download folder: not set. Choose one, or set the app's folder in Settings → Folders.")
            return
        probe = Path(where)
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        try:
            free = f"{shutil.disk_usage(probe).free / 1024 ** 3:,.0f} GiB free there"
        except OSError:
            free = "free space unknown"
        if self.extended.isChecked():
            pair = self.pair_selection()
            need = (f", the two parts need {sum((e.selected_bytes or 0) for e, _ in pair) / 1024 ** 3:.1f} GiB"
                    if pair else "")
        else:
            many = self.startable_selection()
            data = self.selected()
            if len(many) > 1:
                need = (f", the {len(many)} selected episodes need "
                        f"{sum((e.selected_bytes or 0) for e, _ in many) / 1024 ** 3:.1f} GiB")
            else:
                need = f", this episode needs {(data[0].selected_bytes or 0) / 1024 ** 3:.1f} GiB" if data else ""
        kind = "this episode only" if self.dl_base else "the app's folder"
        self.dl_label.setText(f"Download to: {where} ({kind}; {free}{need})")

    def create_pair(self) -> None:
        if self.pair_problem():
            return
        chosen = self.pair_selection()
        existing: dict[str, str] = {}
        try:
            for e, _st in chosen:
                ep = self.services.existing_for_catalog(e)
                if ep is not None:
                    choice = self.ask_existing(ep)
                    if not choice:
                        return
                    existing[str(ep)] = choice
            first, _second = self.services.create_pair(chosen[0][0], chosen[1][0], actor=self.actor,
                                                       existing=existing, downloads_base=self.dl_base)
        except FstkError as exc:
            QMessageBox.warning(self, "Cannot create the linked pair", str(exc))
            return
        self.chosen = first
        self.accept()

    def adopt_selection(self) -> None:
        data = self.selected()
        if not data or self.handed is None:
            return
        e, _ = data
        try:
            report = self.services.adopt(e.episode_id, source=self.handed.device, actor=self.actor)
        except FstkError as exc:
            QMessageBox.warning(self, "Cannot adopt", str(exc))
            return
        from fstk.workspace.shared import still_missing

        missing = still_missing(report["media"])
        if report["unmapped_tokens"]:
            QMessageBox.information(self, "Adopted — paths to check", "Paths this machine profile cannot place: "
                                    + ", ".join(report["unmapped_tokens"]))
        # the media the sender had and this machine lacks are brought over by the window (Episode › Bring the
        # media over), from the shared folder or a shared disk, each file checked
        self.bring_after = bool(missing)
        self.adopted_report = report                          # the window queues its remaining work
        self.chosen = e.episode_id
        self.accept()

    def from_local(self) -> None:
        from fstk.ui.localfolder import LocalFolderDialog

        start = str(self.services.profile.sources.get("downloads_root") or "")
        dlg = LocalFolderDialog(start, self)
        if dlg.exec() and dlg.chosen:
            self.create_local(dlg.chosen)

    def ask_existing(self, ep) -> str:
        """The episode already has a project here: keep it or replace it ('' = cancel)."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(f"{ep} already has a project")
        box.setText(f"{ep} already has a project on this computer. What should happen to it?")
        box.setInformativeText(
            "Keep it: the project's work, approvals and settings stay, and it now reads its captures from what you "
            "chose (the folder or Archive item).\n\nReplace it: the old project record (manifest, jobs, approvals, logs) is deleted and a new "
            "one starts empty. Media files are not touched; use Remove episode… to delete those.")
        keep = box.addButton("Keep the project", QMessageBox.ButtonRole.AcceptRole)
        replace = box.addButton("Replace it", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(keep)
        box.setEscapeButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        return "inherit" if clicked is keep else "replace" if clicked is replace else ""

    def ask_name(self, folder: str, why: str = ""):
        """The folder's names do not say what is on it: the person names it (ADR 0015). None = cancelled."""
        from fstk.ui.namedialog import NameDialog

        dlg = NameDialog(folder, why=why, series=self.services.named_series(), parent=self)
        return dlg.name if dlg.exec() else None

    def create_local(self, folder: str) -> None:
        existing = "error"
        try:
            name = self.services.folder_identity(folder)
            if name is None:
                name = self.ask_name(folder)
                if name is None:
                    return
            ep = self.services.existing_for_local(folder, name)
            if ep is not None:
                existing = self.ask_existing(ep)
                if not existing:
                    return
        except (FstkError, ValueError) as exc:
            QMessageBox.warning(self, "Cannot use this folder", str(exc))
            return
        try:
            self.chosen = self.services.create_from_local(folder, actor=self.actor, existing=existing, name=name)
        except (FstkError, ValueError) as exc:
            QMessageBox.warning(self, "Cannot use this folder", str(exc))
            return
        self.accept()
