"""``fstk`` command-line interface (scripting surface; the app is the primary UI).

Every command accepts ``--profile`` (defaults to ``FSTK_PROFILE`` or the per-user config path)
and ``--json`` for machine-readable output where it makes sense.
"""
from __future__ import annotations

import argparse
import getpass
import json
import socket
import sys
from pathlib import Path
from typing import Any

from fstk import __version__
from fstk.core.errors import FstkError
from fstk.workspace.dvd import find_dvd, record_dvd


def _actor(args) -> str:
    return args.actor or f"{getpass.getuser()}@{socket.gethostname()}"


def _print(args, data: Any, text: str | None = None) -> None:
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, sort_keys=True, default=str))
    else:
        print(text if text is not None else json.dumps(data, indent=2, default=str))


def _profile(args):
    from fstk.config.profile import Profile

    return Profile.load(args.profile)


# ----------------------------------------------------------------------------- profile
def cmd_profile_import(args) -> int:
    from fstk.config.profile import (
        Profile,
        convert_v38_profile,
        default_data_root,
        default_media_root,
        default_profile_path,
    )
    from fstk.core.fsio import read_json

    v38 = read_json(args.v38_profile)
    data, notes = convert_v38_profile(v38, data_root=str(Path(args.data_root or default_data_root()).absolute()),
                                      media_root=str(Path(args.media_root or default_media_root()).absolute()))
    profile = Profile.from_dict(data)
    out = Path(args.out) if args.out else (Path(args.profile) if args.profile else default_profile_path())
    if out.exists() and not args.force:
        raise FstkError(f"{out} exists; pass --force to replace it")
    profile.save(out)
    _print(args, {"written": str(out), "notes": notes},
           f"wrote {out}\n" + "\n".join(f"  note: {n}" for n in notes))
    return 0


def cmd_profile_init(args) -> int:
    import shutil as _sh

    from fstk.config.profile import (
        KNOWN_TOOLS,
        SCHEMA,
        Profile,
        current_os,
        default_data_root,
        default_media_root,
        default_profile_path,
    )

    out = Path(args.out) if args.out else (Path(args.profile) if args.profile else default_profile_path())
    if out.exists() and not args.force:
        raise FstkError(f"{out} exists; pass --force to replace it")
    tools = {}
    for name, spec in KNOWN_TOOLS.items():
        found = next((_sh.which(n) for n in spec["path_names"] if _sh.which(n)), None)
        if found:
            tools[name] = found
    profile = Profile.from_dict({"schema": SCHEMA, "machine": args.machine or socket.gethostname(),
                                 "os": current_os(),
                                 "data_root": str(Path(args.data_root or default_data_root()).absolute()),
                                 "media_root": str(Path(args.media_root or default_media_root()).absolute()),
                                 "tools": tools,
                                 "limits": {"min_free_gb": args.min_free_gb}})
    profile.save(out)
    missing = [n for n, s in KNOWN_TOOLS.items() if s["required"] and n not in tools]
    _print(args, {"written": str(out), "tools": tools, "missing_required": missing},
           f"wrote {out}; found {', '.join(tools) or 'no tools'} on PATH"
           + (f"; set these by hand: {', '.join(missing)}" if missing else ""))
    return 0


def cmd_profile_restore(args) -> int:
    """Put the last readable profile back after the live one was damaged (the damaged file is kept)."""
    from fstk.config.profile import backup_path, default_profile_path, restore_backup

    live = Path(args.profile) if args.profile else default_profile_path()
    bak = backup_path(live)
    profile, kept = restore_backup(live)
    _print(args, {"restored": str(live), "from": str(bak), "machine": profile.machine,
                  "damaged_kept": str(kept) if kept else None},
           f"restored {live} from {bak.name} ({profile.machine})"
           + (f"\nthe damaged file is kept as {kept}" if kept else ""))
    return 0


def cmd_profile_folders(args) -> int:
    """Show or change where fstk keeps its state (data root) and working media (media root, per-kind overrides)."""
    from fstk.config.profile import change_folders

    p = _profile(args)
    roots = {}
    for item in args.root or []:
        name, _, value = item.partition("=")
        roots[name] = value or None
    if not (args.data_root or args.media_root or roots):
        rows = {"data_root": str(p.data_root), "media_root": str(p.media_root),
                **{f"roots.{k}": v for k, v in p.roots.items()}}
        _print(args, rows, "\n".join(f"{k:<16} {v}" for k, v in rows.items()))
        return 0
    changes = change_folders(p, data_root=args.data_root, media_root=args.media_root, roots=roots, force=args.force)
    _print(args, {"changed": changes},
           "\n".join(f"{k}: {o or '(default)'} → {n or '(default)'}" for k, o, n in changes) or "nothing changed")
    return 0


def cmd_profile_show(args) -> int:
    p = _profile(args)
    _print(args, p.to_dict())
    return 0


# ----------------------------------------------------------------------------- manifest
def _workspace(args, episode: str):
    from fstk.core.identity import EpisodeId
    from fstk.workflow.engine import EpisodeWorkspace

    return EpisodeWorkspace(_profile(args), EpisodeId.parse(episode))


def cmd_manifest_import(args) -> int:
    from fstk.core.hashing import sha256_bytes
    from fstk.manifest.v38 import export_v38, import_v38, v38_equivalent

    raw = Path(args.v38_manifest).read_bytes()
    doc = json.loads(raw.decode("utf-8-sig"))           # v38 manifests may carry a BOM
    manifest = import_v38(doc, source_sha256=sha256_bytes(raw))
    if not v38_equivalent(doc, export_v38(manifest)):
        raise FstkError("round-trip check failed; refusing to import (report this manifest)")
    resolved = None
    if getattr(args, "v38_profile", None):
        from fstk.manifest.v38 import resolve_v38_artifacts, v38_machine_roots

        roots = v38_machine_roots(json.loads(Path(args.v38_profile).read_bytes().decode("utf-8-sig")))
        resolved = resolve_v38_artifacts(manifest, roots)
        if not v38_equivalent(doc, export_v38(manifest)):
            raise FstkError("round-trip check failed after resolving artifact paths; refusing to import")
    ws = _workspace(args, str(manifest.episode))
    ws.store.create(manifest, by=_actor(args), reason=f"import from v38 {Path(args.v38_manifest).name}",
                    origin="v38")
    _print(args, {"episode": str(manifest.episode), "manifest": str(ws.store.path),
                  "values": len(manifest.set_keys()), "artifacts": resolved},
           f"imported {manifest.episode} → {ws.store.path} ({len(manifest.set_keys())} values; "
           "v38 records are historical until re-confirmed)")
    return 0


def cmd_manifest_show(args) -> int:
    from fstk.manifest.registry import field_def

    m = _workspace(args, args.episode).store.load()
    if args.json:
        _print(args, m.doc)
        return 0
    print(f"{m.episode}  {m.title}")
    print(f"captures: {', '.join(m.capture_labels) or '-'}")
    for key in m.set_keys():
        e = m.entry(key)
        fd = field_def(key)
        value = e["value"]
        shown = value if not isinstance(value, (dict, list)) or len(json.dumps(value)) < 70 else f"<{type(value).__name__}>"
        print(f"  {key:36} = {shown!s:30} {fd.unit:6} [{e.get('origin')}/{e.get('by')}]")
    unset = [f.key for f in __import__('fstk.manifest.registry', fromlist=['FIELDS']).FIELDS
             if f.kind == "measurement" and not m.is_set(f.key)]
    print(f"unmeasured: {len(unset)} measurement field(s)")
    return 0


def cmd_manifest_verify(args) -> int:
    problems = _workspace(args, args.episode).store.verify()
    _print(args, {"problems": problems}, "\n".join(problems) if problems else "manifest history is consistent")
    return 1 if problems else 0


def cmd_manifest_history(args) -> int:
    rows = _workspace(args, args.episode).store.journal()
    if args.json:
        _print(args, rows)
        return 0
    for r in rows:
        keys = ", ".join(c["key"] for c in r.get("changes", []))
        print(f"{r['utc']}  {r['op']:6} {r.get('stage') or '-':24} {r['by']:24} {keys}")
    return 0


# ----------------------------------------------------------------------------- stages/workflow
def cmd_stages(args) -> int:
    import fstk.stages  # noqa: F401
    from fstk.stages.base import REGISTRY

    rows = []
    for sid, cls in sorted(REGISTRY.items()):
        if sid.startswith("t-"):
            continue
        rows.append({"id": sid, "title": cls.title, "resource": cls.resource, "review": cls.review,
                     "requires": [r.name for r in cls.requires], "writes": list(cls.writes)})
    _print(args, rows, "\n".join(f"{r['id']:28} {r['title']}" for r in rows))
    return 0


def cmd_openings(args) -> int:
    """DVD opening packs: export one from a DVD, list the packaged ones, or check one against a stack master."""
    import json

    from fstk.media import alignment as al
    from fstk.media import opening_pack as packs
    from fstk.tools.ffmpeg import FFmpeg

    if args.sub == "list":
        rows = []
        for path in sorted(packs.PACK_ROOT.glob("*/*.npz")):
            meta = packs.load_pack(path).meta
            rows.append({k: meta.get(k) for k in ("series", "code", "title", "opening_dvd_frame", "seconds", "frames")})
        _print(args, rows, "\n".join(f"{r['series']} {r['code']}  opening at DVD frame {r['opening_dvd_frame']:>4}  "
                                     f"({r['seconds']:g} s)  {r['title'] or ''}" for r in rows) or "no packs")
        return 0
    prof = _profile(args)
    ff = FFmpeg(prof.tool("ffmpeg"), prof.tool("ffprobe"))
    from fstk.core.identity import EpisodeId

    ep = EpisodeId.parse(args.episode)
    if args.sub == "export":
        res = packs.export(ff, Path(args.dvd), series=ep.series, code=ep.code, title=args.title,
                           out=Path(args.out) if args.out else None, force=args.force)
        pack = res["pack"]
        if not res["written"]:
            print(f"not written: {res['why']} (--force writes it anyway)")
            return 1
        print(f"wrote {res['path']} ({len(pack.descriptors)} frames, opening at DVD frame {pack.opening_dvd_frame}, "
              f"{pack.seconds:g} s run)")
        print(json.dumps(pack.meta["distinctiveness"]))
        return 0
    pack = packs.find_pack(ep.series, ep.code)
    if pack is None:
        print(f"no opening pack for {ep}")
        return 1
    head = ff.gray_thumbnails(Path(args.master), al.W, al.H, max_frames=round(300 * al.FPS))
    op = packs.find_start(head, pack)
    print(json.dumps(op, indent=1, default=str))
    return 0 if op.get("found") else 1


def cmd_docs_stages(args) -> int:
    import fstk.stages  # noqa: F401
    from fstk.stages.base import REGISTRY

    lines = ["# Stage reference", "", "Generated by `fstk docs stages`; do not edit by hand.", ""]
    for sid, cls in sorted(REGISTRY.items()):
        if sid.startswith("t-"):
            continue
        lines += [f"## `{sid}` — {cls.title}", "", (cls.__doc__ or cls.description or "").strip(), "",
                  f"- resource: {cls.resource or '—'}", f"- human review: {cls.review or '—'}" + (f" ({cls.review_when})" if cls.review_when else ""),
                  f"- requires: {', '.join(r.name for r in cls.requires) or '—'}",
                  f"- writes: {', '.join(cls.writes) or '—'}",
                  f"- artifacts: {', '.join(cls.writes_artifacts) or '—'}", ""]
    out = Path(args.out)
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {out}")
    return 0


def cmd_run(args) -> int:
    from fstk.workflow.engine import Engine, load_plan

    plan = load_plan(args.plan)

    def show(event: dict) -> None:
        if args.json:
            print(json.dumps(event, default=str), flush=True)
        elif event["kind"] == "progress":
            frac = event.get("fraction")
            print(f"  [{event['step']}] {'' if frac is None else f'{frac:5.0%} '}{event.get('message', '')}",
                  flush=True)
        else:
            extra = event.get("issues") or event.get("detail") or ""
            print(f"{event['kind']:22} {event.get('step', '')} {extra}", flush=True)

    engine = Engine(_profile(args), plan, actor=_actor(args), events=show)
    state = engine.run()
    bad = [sid for sid, st in state["steps"].items() if st["status"] not in ("passed", "awaiting-review")]
    return 1 if bad else 0


def cmd_status(args) -> int:
    ws = _workspace(args, args.episode)
    path = ws.job_dir(args.job) / "state.json"
    if not path.exists():
        raise FstkError(f"no state for job {args.job!r} at {path}")
    state = json.loads(path.read_text(encoding="utf-8"))
    if args.json:
        _print(args, state)
        return 0
    for sid, st in state["steps"].items():
        print(f"{sid:24} {st['status']:16} {'; '.join(st.get('issues') or [])}")
    return 0


def cmd_bundle(args) -> int:
    from fstk.config.profile import default_app_home
    from fstk.diagnostics import build_bundle, bundle_name

    profile = None if args.no_profile else _profile(args)
    out = Path(args.out) if args.out else default_app_home() / "bundles" / bundle_name(profile)
    res = build_bundle(profile, out, episodes=[args.episode] if args.episode else None)
    _print(args, res, f"wrote {res['path']} ({res['files']} files, {res['bytes'] / 1e6:.1f} MB)")
    return 0


def cmd_setup(args) -> int:
    """First-run / repair wizard: find tools, offer installs, write this machine's profile, run the readiness report."""
    from fstk.install.wizard import Console, check_environment, run_setup

    console = Console(interactive=not args.no_prompt and sys.stdin.isatty(), assume_yes=args.yes)
    for problem in check_environment():
        print(f"problem: {problem}")
    result = run_setup(console, profile_path=args.profile, install=not args.no_install, check_only=args.check,
                       reset_profile=args.reset_profile)
    for problem in result.problems:
        print(f"problem: {problem}")
    return 0 if result.ok and not result.problems else 1


def cmd_kit_build(args) -> int:
    """Build this platform's part of the install kit (wheels, tools, the Orc installer) for other computers."""
    import importlib.util
    import os
    import platform as _platform

    from fstk.install import kit, providers
    from fstk.install import orc as orc_install

    prof = _profile(args)
    into = Path(args.into) if args.into else (Path(prof.shared_root) / "kit" if prof.shared_root else None)
    if into is None:
        print("no shared folder in this profile: say where the kit goes with --into PATH", file=sys.stderr)
        return 2
    app = Path(os.environ.get("FSTK_APP_ROOT") or Path(__file__).resolve().parents[3])
    spec = importlib.util.spec_from_file_location("fstk_launch", app / "tools" / "fstk_launch.py")
    launch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launch)                       # the launcher's own requirement list (pins included)

    def fetch_orc(folder: Path):
        if args.no_orc:
            return None
        system = kit.platform_tag().split("-", 1)[0]
        try:
            asset, _newest = orc_install.pick_asset(orc_install.fetch_json(orc_install.RELEASES_API), system,
                                                    _platform.machine(), version=providers.ORC_VERSION)
            if asset is None:
                print(f"  Decode-Orc {providers.ORC_VERSION} has no file for this platform on GitHub; not in the kit")
                return None
            dest = folder / asset.name
            orc_install.download(asset.url, dest)
            return asset.name, orc_install.verify(asset, dest)
        except (orc_install.OrcInstallError, OSError) as exc:
            print(f"  Decode-Orc installer not added: {exc}")
            return None

    base = kit.build(into, python=sys.executable, requirements=launch.requirements(),
                     tools={k: v for k, v in prof.tools.items() if v}, fetch_orc=fetch_orc)
    print(f"kit ready: {base}")
    return 0


def cmd_doctor(args) -> int:
    from fstk.tools.doctor import run_doctor

    report = run_doctor(_profile(args) if not args.no_profile else None)
    if args.json:
        _print(args, report)
    else:
        for row in report["checks"]:
            print(f"[{row['status']:4}] {row['name']:28} {row['detail']}")
    return 0 if report["ok"] else 1


# ----------------------------------------------------------------------------- catalog / episodes
def _catalog(args):
    from fstk.catalog.index import CatalogIndex

    path = None
    try:
        from fstk.catalog.build import resolve_path

        path = resolve_path(_profile(args))
    except FstkError:
        path = None
    return CatalogIndex.load(path or None)


def _entry_row(e, status=None) -> dict:
    row = {"id": f"{e.series}:{e.code}", "title": e.title, "kind": e.kind, "captures": len(e.capture_labels),
           "raw_efm": e.raw_efm_count, "gib": round((e.selected_bytes or 0) / 1024 ** 3, 1),
           "selectable": e.selectable, "reason": e.reason, "warnings": list(e.warnings)}
    if status is not None:
        row["local"] = status.state
    return row


def cmd_catalog_search(args) -> int:
    from fstk.catalog.index import local_status

    index = _catalog(args)
    try:
        prof = _profile(args)
    except FstkError:
        prof = None
    hits = index.search(" ".join(args.query))
    rows = [_entry_row(e, local_status(e, prof) if prof else None) for e in hits]
    _print(args, rows, "\n".join(
        f"{r['id']:11} {r['title'][:38]:38} {r['captures']:>2} caps {r['gib']:>7.1f} GiB "
        f"{'' if r['selectable'] else '[lookup-only]'} {r.get('local', '')}" for r in rows) or "no match")
    return 0 if rows else 1


def cmd_catalog_status(args) -> int:
    from fstk.catalog.build import status

    info = status(_profile(args))
    print(json.dumps(info, indent=2))
    if info["stale"]:
        print(f"snapshot is older than {info['max_age_days']} days: run `fstk catalog refresh`", file=sys.stderr)
    return 0


def cmd_catalog_refresh(args) -> int:
    from fstk.catalog.build import refresh, status

    prof = _profile(args)
    if not args.force and not status(prof)["stale"]:
        print("catalog snapshot is fresh (< 30 days); use --force to refresh anyway")
        return 0
    path, catalog = refresh(prof.data_root)
    print(json.dumps({"written": str(path), "uploads": catalog["source"]["upload_count"],
                      "generated_at_utc": catalog["source"]["generated_at_utc"]}, indent=2))
    if prof.catalog_path:
        print("note: the profile pins catalog_path; clear it to use the refreshed snapshot", file=sys.stderr)
    return 0


def cmd_catalog_coverage(args) -> int:
    index = _catalog(args)
    cov = index.coverage()
    data = {"summary": index.summary(),
            "series": {s: {"seasons": {k: len(v) for k, v in c.seasons.items()}, "note": c.note} for s, c in cov.items()}}
    _print(args, data, "\n".join(
        [f"snapshot {data['summary']['generated_at_utc']} ({data['summary']['upload_count']} uploads)"] +
        [f"{s}: " + ", ".join(f"S{k}: {n}" for k, n in sorted(v['seasons'].items())) + f"  — {v['note']}"
         for s, v in data["series"].items()]))
    return 0


def _project_name(args):
    """The --film / --series options as a ProjectName, or None to take what the folder's names say."""
    from fstk.workspace.episodes import ProjectName

    film, series = getattr(args, "film", None), getattr(args, "series", None)
    if film and series:
        raise FstkError("--film and --series name different kinds of project; give one")
    if film:
        if getattr(args, "season", None) or getattr(args, "number", None):
            raise FstkError("a film has no season or episode number")
        return ProjectName.film(film, args.year)
    if series:
        if args.season is None or args.number is None:
            raise FstkError("--series needs --season and --number")
        return ProjectName.series_episode(series, args.season, args.number, title=args.title or "",
                                          series_name=args.series_name or "")
    if any(getattr(args, k, None) for k in ("year", "series_name", "season", "number", "title")):
        raise FstkError("--year/--series-name/--season/--number/--title go with --film or --series")
    return None


def cmd_episode_create(args) -> int:
    from fstk.core.identity import EpisodeId
    from fstk.workspace.episodes import create_from_catalog, create_from_local

    prof = _profile(args)
    if args.local:
        store = create_from_local(prof, args.local, actor=_actor(args), allow_parallel=args.parallel,
                                  name=_project_name(args))
    else:
        ep = EpisodeId.parse(args.catalog)
        index = _catalog(args)
        entry = index.find(ep.series, ep.season, ep.number)
        if entry is None:
            raise FstkError(f"{ep} is not in the catalog snapshot")
        store = create_from_catalog(prof, entry, actor=_actor(args), catalog_summary=index.summary(),
                                    allow_parallel=args.parallel)
    m = store.load()
    _print(args, {"episode": str(m.episode), "title": m.title, "manifest": str(store.path)},
           f"created {m.episode} ({m.title or 'untitled'}) → {store.path}")
    return 0


def cmd_episode_dvd(args) -> int:
    """Record the episode's DVD reference (a file, found under dvd_root, or none)."""
    from fstk.core.identity import EpisodeId

    prof = _profile(args)
    ws = _workspace(args, args.episode)
    ep = EpisodeId.parse(args.episode)
    actor = _actor(args)
    if args.none:
        record_dvd(ws.store, actor, None)
        _print(args, {"episode": str(ep), "dvd": None}, f"{ep}: no DVD reference (LD-only route)")
        return 0
    if args.file:
        dvd = Path(args.file).absolute()
    else:
        root = (prof.sources or {}).get("dvd_root") or ""
        if not root:
            raise FstkError("the profile has no sources.dvd_root; pass --file")
        hits = find_dvd(Path(root), ep.code)
        if len(hits) != 1:
            raise FstkError(f"looked for a file named with {ep.code} under {root}: found {len(hits)} "
                            f"({', '.join(map(str, hits[:5]))}); pass --file")
        dvd = hits[0]
    record_dvd(ws.store, actor, dvd)
    _print(args, {"episode": str(ep), "dvd": str(dvd)}, f"{ep}: DVD reference {dvd}")
    return 0


# ----------------------------------------------------------------------------- share
def _tree(args):
    from fstk.workspace.shared import SharedTree

    return SharedTree(_profile(args))


def cmd_share_device(args) -> int:
    tree = _tree(args)
    _print(args, {"device": tree.device, "folder": str(tree.folder), "peers": tree.peers()},
           f"this device: {tree.device}\nshared folder: {tree.folder}\npeers: {', '.join(tree.peers()) or 'none'}")
    return 0


def cmd_share_status(args) -> int:
    from fstk.core.identity import EpisodeId

    tree = _tree(args)
    if args.episode:
        rows = {EpisodeId.parse(args.episode).canonical: tree.presence(EpisodeId.parse(args.episode))}
    else:
        rows = tree.all_presence()
    data = {ep: [{"device": p.device, "state": p.state, "updated_utc": p.updated_utc, "mine": p.mine,
                  "snapshot": p.snapshot, "awaiting_reviews": p.detail.get("awaiting_reviews", [])} for p in ps]
            for ep, ps in rows.items()}
    lines = []
    for ep, ps in sorted(rows.items()):
        lines.append(ep)
        lines += [f"  {'*' if p.mine else ' '} {p.describe()}" for p in ps] or ["  (no device has published it)"]
    _print(args, data, "\n".join(lines) or "no episode has been published to the shared folder yet")
    return 0


def cmd_share_publish(args) -> int:
    from fstk.core.identity import EpisodeId

    doc = _tree(args).publish(EpisodeId.parse(args.episode))
    _print(args, doc, f"published {doc['episode']} snapshot {doc['snapshot']} ({doc['state']})")
    return 0


def cmd_share_handoff(args) -> int:
    from fstk.core.identity import EpisodeId

    h = _tree(args).handoff(EpisodeId.parse(args.episode), to=args.to, actor=_actor(args), note=args.note)
    missing = [r["artifact"] for r in h["media"] if not r["present"]]
    _print(args, h, f"handed {args.episode} to {h['to']} (snapshot {h['snapshot']}); this device will not run it "
                    f"any more. Media to make available there: {len(h['media'])} artifact(s)"
                    + (f"; not on this device either: {', '.join(missing)}" if missing else ""))
    return 0


def cmd_share_adopt(args) -> int:
    from fstk.core.identity import EpisodeId
    from fstk.workspace.shared import media_line

    rep = _tree(args).adopt(EpisodeId.parse(args.episode), source=args.source, actor=_actor(args), fork=args.fork)
    lines = [f"{'forked' if args.fork else 'adopted'} {rep['episode']} from {args.source} "
             f"(snapshot {rep['from']['snapshot']})", "media:"] + [f"  {media_line(r)}" for r in rep["media"]]
    if rep["unmapped_tokens"]:
        lines.append("paths this profile cannot place (add them to roots/sources/volumes): "
                     + ", ".join(rep["unmapped_tokens"]))
    _print(args, rep, "\n".join(lines))
    return 0


def cmd_share_reclaim(args) -> int:
    from fstk.core.identity import EpisodeId

    _tree(args).reclaim(EpisodeId.parse(args.episode), actor=_actor(args))
    _print(args, {"reclaimed": args.episode}, f"{args.episode} is active on this device again")
    return 0


def cmd_plan_intake(args) -> int:
    from fstk.core.fsio import atomic_write_json
    from fstk.workflow.plans import expects_efm, intake_plan

    ws = _workspace(args, args.episode)
    m = ws.store.load()
    download = bool(m.doc["sources"].get("archive_item")) and not args.no_download
    from fstk.stages.rfdecode import decoded, is_rf_project

    plan = intake_plan(m.episode, download=download, include_stack_reference=not args.no_stack,
                       include_efm=expects_efm(m) and not args.no_efm, rf_decode=is_rf_project(m) and not decoded(m))
    out = Path(args.out) if args.out else ws.state_dir / "plans" / f"{plan['job']}.plan.json"
    atomic_write_json(out, plan)
    _print(args, {"plan": str(out), "steps": [s["stage"] for s in plan["steps"]]},
           f"wrote {out}: " + " → ".join(s["stage"] for s in plan["steps"]))
    return 0


def cmd_plan_delivery(args) -> int:
    from fstk.core.fsio import atomic_write_json
    from fstk.workflow.plans import delivery_plan
    from fstk.workspace.dvd import approve_no_dvd

    ws = _workspace(args, args.episode)
    approve_no_dvd(ws.store, "cli")          # "no DVD" recorded before CP185 lacked the route's approval
    plan = delivery_plan(ws.store.load())
    out = Path(args.out) if args.out else ws.state_dir / "plans" / f"{plan['job']}.plan.json"
    atomic_write_json(out, plan)
    _print(args, {"plan": str(out), "steps": [s["stage"] for s in plan["steps"]]},
           f"wrote {out}: " + " → ".join(s["stage"] for s in plan["steps"]))
    return 0


# ----------------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fstk", description="FromStunToKill LaserDisc pipeline")
    p.add_argument("--version", action="version", version=f"fstk {__version__}")
    p.add_argument("--profile", help="machine profile path (default: FSTK_PROFILE or per-user config)")
    p.add_argument("--actor", help="name recorded in manifests/approvals (default user@host)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="cmd", required=True)

    prof = sub.add_parser("profile").add_subparsers(dest="sub", required=True)
    pi = prof.add_parser("import", help="convert a v38 machine.json")
    pi.add_argument("v38_profile")
    pi.add_argument("--data-root", help="state folder (default: <home>/FromStunToKill/data)")
    pi.add_argument("--media-root", help="working media folder (default: <home>/FromStunToKill/work)")
    pi.add_argument("--out")
    pi.add_argument("--force", action="store_true")
    pi.set_defaults(func=cmd_profile_import)
    pn = prof.add_parser("init", help="create a new profile (tools discovered on PATH)")
    pn.add_argument("--data-root", help="state folder (default: <home>/FromStunToKill/data)")
    pn.add_argument("--media-root", help="working media folder (default: <home>/FromStunToKill/work)")
    pn.add_argument("--machine")
    pn.add_argument("--min-free-gb", type=float, default=80.0)
    pn.add_argument("--out")
    pn.add_argument("--force", action="store_true")
    pn.set_defaults(func=cmd_profile_init)
    pr = prof.add_parser("restore", help="put the previous profile (.bak) back after the live one was damaged")
    pr.set_defaults(func=cmd_profile_restore)
    prof.add_parser("show").set_defaults(func=cmd_profile_show)
    pf = prof.add_parser("folders", help="show or change the data/working folders (no options: show)")
    pf.add_argument("--data-root", help="where manifests, plans, reports and logs go")
    pf.add_argument("--media-root", help="where the master, audio, scripts and encodes are worked on")
    pf.add_argument("--root", action="append", metavar="NAME=PATH",
                    help="put one kind elsewhere, e.g. out=D:\\Deliveries (NAME= alone resets it); "
                         "kinds: work probe scripts audio subs out prores stack upscale")
    pf.add_argument("--force", action="store_true", help="change even though work exists under the old folder")
    pf.set_defaults(func=cmd_profile_folders)

    man = sub.add_parser("manifest").add_subparsers(dest="sub", required=True)
    mi = man.add_parser("import", help="import a v38 episode manifest (never modifies the source)")
    mi.add_argument("v38_manifest")
    mi.add_argument("--v38-profile", help="that machine's v38 machine.json: resolve artifact files to absolute "
                                          "paths so the episode can continue in fstk")
    mi.set_defaults(func=cmd_manifest_import)
    for name, func in (("show", cmd_manifest_show), ("verify", cmd_manifest_verify),
                       ("history", cmd_manifest_history)):
        sp = man.add_parser(name)
        sp.add_argument("episode")
        sp.set_defaults(func=func)

    cat = sub.add_parser("catalog", help="DS9/VOY/TNG Archive catalog").add_subparsers(dest="sub", required=True)
    cs = cat.add_parser("search", help="natural request or title words, e.g. 'DS9 season 2 episode 18'")
    cs.add_argument("query", nargs="*")
    cs.set_defaults(func=cmd_catalog_search)
    cat.add_parser("coverage").set_defaults(func=cmd_catalog_coverage)
    cat.add_parser("status", help="snapshot age and path").set_defaults(func=cmd_catalog_status)
    cr = cat.add_parser("refresh", help="re-enumerate the Archive account (metadata only) if > 30 days old")
    cr.add_argument("--force", action="store_true")
    cr.set_defaults(func=cmd_catalog_refresh)

    epi = sub.add_parser("episode").add_subparsers(dest="sub", required=True)
    ec = epi.add_parser("create", help="create an episode workspace")
    g = ec.add_mutually_exclusive_group(required=True)
    g.add_argument("--catalog", metavar="SERIES:SxxExx", help="from the Archive catalog")
    g.add_argument("--local", metavar="FOLDER", help="from a local capture folder")
    ec.add_argument("--parallel", action="store_true",
                    help="create it even though another device is actively working on it")
    named = ec.add_argument_group("naming a --local folder whose file names do not say what it is (ADR 0015)")
    named.add_argument("--film", metavar="TITLE", help="it is a film (or another one-off programme) with this title")
    named.add_argument("--year", type=int, help="the film's year")
    named.add_argument("--series", metavar="CODE", help="it is an episode of this series (2-8 letters/digits)")
    named.add_argument("--series-name", help='the series as written in file names, e.g. "Twin Peaks"')
    named.add_argument("--season", type=int)
    named.add_argument("--number", type=int, help="the episode number")
    named.add_argument("--title", help="the episode's title")
    ec.set_defaults(func=cmd_episode_create)
    ed = epi.add_parser("dvd", help="record the episode's DVD reference: --file PATH, --find (under dvd_root) or --none")
    ed.add_argument("episode")
    g2 = ed.add_mutually_exclusive_group(required=True)
    g2.add_argument("--file")
    g2.add_argument("--find", action="store_true")
    g2.add_argument("--none", action="store_true")
    ed.set_defaults(func=cmd_episode_dvd)

    sh = sub.add_parser("share", help="shared multi-machine workspace (ADR 0002)").add_subparsers(
        dest="sub", required=True)
    sh.add_parser("device", help="this machine's device identity and shared folder").set_defaults(
        func=cmd_share_device)
    ss = sh.add_parser("status", help="which devices hold an episode (or every published episode)")
    ss.add_argument("episode", nargs="?")
    ss.set_defaults(func=cmd_share_status)
    sp = sh.add_parser("publish", help="publish this device's snapshot + status for an episode")
    sp.add_argument("episode")
    sp.set_defaults(func=cmd_share_publish)
    sho = sh.add_parser("handoff", help="freeze an episode here and hand it to another device")
    sho.add_argument("episode")
    sho.add_argument("--to", required=True, metavar="DEVICE")
    sho.add_argument("--note", default="")
    sho.set_defaults(func=cmd_share_handoff)
    sa = sh.add_parser("adopt", help="continue an episode another device handed to this one")
    sa.add_argument("episode")
    sa.add_argument("--from", dest="source", required=True, metavar="DEVICE")
    sa.add_argument("--fork", action="store_true", help="copy it although it was not handed off (both stay active)")
    sa.set_defaults(func=cmd_share_adopt)
    sr = sh.add_parser("reclaim", help="take back a handoff the other device has not adopted yet")
    sr.add_argument("episode")
    sr.set_defaults(func=cmd_share_reclaim)

    pl = sub.add_parser("plan").add_subparsers(dest="sub", required=True)
    pi2 = pl.add_parser("intake", help="write an intake plan (download → inventory → stack reference)")
    pi2.add_argument("episode")
    pi2.add_argument("--out")
    pi2.add_argument("--no-download", action="store_true")
    pi2.add_argument("--no-stack", action="store_true")
    pi2.add_argument("--no-efm", action="store_true", help="leave out EFM decode/selection")
    pi2.set_defaults(func=cmd_plan_intake)
    pd = pl.add_parser("delivery", help="write the plan from stack render to QC (DVD or no-DVD route)")
    pd.add_argument("episode")
    pd.add_argument("--out")
    pd.set_defaults(func=cmd_plan_delivery)

    sm = sub.add_parser("smoke", help="run the video half of the delivery chain on a short real excerpt")
    sm.add_argument("--episode", required=True)
    sm.add_argument("--master", required=True, help="existing stack master (.mkv, FFV1)")
    sm.add_argument("--project", required=True, help="Orc stack project (reference frame map)")
    sm.add_argument("--reference", required=True, help="reference capture label in that project")
    sm.add_argument("--pad-frames", type=int, required=True, help="audio.pad_frames of the selected capture")
    sm.add_argument("--capture", required=True, help="selected audio capture label")
    sm.add_argument("--sandbox", help="scratch folder (default: <home>/FromStunToKill/smoke)")
    sm.add_argument("--seconds", type=float, default=200.0)
    sm.add_argument("--chroma", choices=("422", "420"), default="422")
    sm.add_argument("--steps", help="comma list from cadence,trim,encode (finished work is reused)")
    sm.add_argument("--preset", default="ultrafast", help="x265 preset for the smoke encode (recorded override)")
    sm.add_argument("--repair", default="qtgmc", choices=["qtgmc", "pp2", "none"], help="combed-frame repair for the trim stage (pp2 when the QTGMC plugins are missing)")
    sm.set_defaults(func=lambda a: __import__("fstk.smoke", fromlist=["smoke_main"]).smoke_main(a))
    sub.add_parser("stages", help="list registered stages").set_defaults(func=cmd_stages)
    kt = sub.add_parser("kit", help="install kit for other computers (wheels, tools, Orc installer)").add_subparsers(
        dest="sub", required=True)
    kb = kt.add_parser("build", help="build this platform's part of the kit (default: <shared folder>/kit)")
    kb.add_argument("--into", help="kit folder (default: the shared folder's kit)")
    kb.add_argument("--no-orc", action="store_true", help="do not download the Decode-Orc installer")
    kb.add_argument("--profile")
    kb.set_defaults(func=cmd_kit_build)
    op = sub.add_parser("openings", help="DVD opening packs (programme start without the DVD)")
    ops = op.add_subparsers(dest="sub", required=True)
    oe = ops.add_parser("export", help="make an opening pack from a DVD rip")
    oe.add_argument("episode")
    oe.add_argument("--dvd", required=True)
    oe.add_argument("--title")
    oe.add_argument("--out", help="pack file (default: the app's packaged packs)")
    oe.add_argument("--force", action="store_true", help="write the pack even if its opening is not distinctive")
    ops.add_parser("list", help="list the packaged opening packs")
    oc = ops.add_parser("check", help="find an episode's pack opening on a stack master")
    oc.add_argument("episode")
    oc.add_argument("--master", required=True)
    op.set_defaults(func=cmd_openings)
    docs = sub.add_parser("docs").add_subparsers(dest="sub", required=True)
    ds = docs.add_parser("stages", help="write the generated stage reference")
    ds.add_argument("--out", default="docs/stage-reference.md")
    ds.set_defaults(func=cmd_docs_stages)

    r = sub.add_parser("run", help="run (or resume) a workflow plan")
    r.add_argument("plan")
    r.set_defaults(func=cmd_run)
    st = sub.add_parser("status", help="show a job's step states")
    st.add_argument("episode")
    st.add_argument("job")
    st.set_defaults(func=cmd_status)
    bd = sub.add_parser("bundle", help="zip the logs, environment, profile and job state for bug reports (no media)")
    bd.add_argument("--episode", help="only this episode, e.g. DS9:S01E20 (default: all)")
    bd.add_argument("--out", help="zip file to write (default: <FromStunToKill home>\\bundles)")
    bd.add_argument("--no-profile", action="store_true")
    bd.set_defaults(func=cmd_bundle)
    st = sub.add_parser("setup", help="first-run wizard: find tools, offer installs, write this machine's profile")
    st.add_argument("--yes", action="store_true", help="answer yes to install offers (still asks for paths)")
    st.add_argument("--no-prompt", action="store_true", help="never ask anything (CI / scripts)")
    st.add_argument("--no-install", action="store_true", help="find and report only; install nothing")
    st.add_argument("--check", action="store_true", help="change nothing: report what setup would do")
    st.add_argument("--reset-profile", action="store_true",
                    help="if the profile cannot be read, replace it with a fresh one without asking "
                         "(a damaged file is kept as <name>.bad-<stamp>)")
    st.set_defaults(func=cmd_setup)
    d = sub.add_parser("doctor", help="read-only readiness report")
    d.add_argument("--no-profile", action="store_true", help="check the Python environment only")
    d.set_defaults(func=cmd_doctor)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if argv is None:                       # a real command line (not a test calling main([...])): keep a log
        from fstk.core.applog import setup_logging

        setup_logging()
    try:
        return int(args.func(args) or 0)
    except FstkError as exc:
        import logging

        logging.getLogger("fstk.cli").error("%s: %s", args.func.__name__, exc)
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
