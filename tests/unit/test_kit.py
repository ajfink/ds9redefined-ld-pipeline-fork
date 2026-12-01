from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from fstk.install import kit
from fstk.install.discover import discover

APP = Path(__file__).resolve().parents[2]


def test_platform_tags():
    assert kit.platform_tag("windows", "AMD64") == "windows-amd64"
    assert kit.platform_tag("macos", "arm64") == "macos-arm64"
    assert kit.platform_tag("linux", "x86_64") == "linux-x86_64"


def test_build_writes_wheels_record_tools_and_orc(tmp_path):
    tool = tmp_path / "bin" / "ffmpeg"
    tool.parent.mkdir()
    tool.write_bytes(b"#!/bin/sh\necho ffmpeg version 7\n")
    calls = []

    def fetch_orc(folder):
        (folder / "orc.msi").write_bytes(b"msi")
        return "orc.msi", kit.sha256_file(folder / "orc.msi")

    base = kit.build(tmp_path / "kit", python="py", requirements=["a==1", "b==2"], tools={"ffmpeg": str(tool)},
                     run=lambda cmd: calls.append(cmd) or 0, fetch_orc=fetch_orc, tag="linux-x86_64", say=lambda s: None)
    assert calls[0][:4] == ["py", "-m", "pip", "download"]
    assert kit.wheels_match(base, ["b==2", "a==1"]) and not kit.wheels_match(base, ["a==1"])
    assert (base / "tools" / "ffmpeg" / "ffmpeg").is_file()
    installer, sha = kit.orc_installer(base)
    assert installer.name == "orc.msi" and sha == kit.sha256_file(installer)
    roots = kit.kit_roots(app_root=tmp_path / "none", shared_root=tmp_path, env={})
    assert kit.for_platform(roots, "linux-x86_64") == base


def test_kit_tools_come_first_and_are_used_from_a_local_copy(tmp_path):
    kit_bin = tmp_path / "kit" / "linux-x86_64" / "tools" / "ffmpeg"
    kit_bin.mkdir(parents=True)
    exe = kit_bin / "ffmpeg"
    exe.write_bytes(b"x")
    found = discover("ffmpeg", system="linux", env={"PATH": ""}, home=tmp_path, first_dirs=[kit_bin])
    assert found[0].how == "install kit" and found[0].path == str(exe)
    local = kit.localise(exe, tmp_path / "kit" / "linux-x86_64" / "tools", tmp_path / "local-tools")
    assert local.is_file() and local != exe and local.parent.name == "ffmpeg"


def test_the_launcher_uses_a_matching_kit_wheelhouse(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("fstk_launch_t", APP / "tools" / "fstk_launch.py")
    launch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launch)
    wheels = tmp_path / launch.platform_tag() / "wheels"
    wheels.mkdir(parents=True)
    monkeypatch.setenv("FSTK_KIT", str(tmp_path))
    monkeypatch.setenv("FSTK_PROFILE", str(tmp_path / "no-profile.json"))
    (wheels / "kit.json").write_text(json.dumps({"schema": "fstk-kit-v1", "requirements": "stale"}))
    assert launch.kit_wheels() is None                    # built for other requirements: not used
    (wheels / "kit.json").write_text(json.dumps({"schema": "fstk-kit-v1",
                                                 "requirements": kit.requirements_key(launch.requirements())}))
    assert launch.kit_wheels() == wheels
    assert launch.platform_tag() == kit.platform_tag()
