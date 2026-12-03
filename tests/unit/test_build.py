from __future__ import annotations

import json

from fstk.build import Build, compare, read_build


def _repo(tmp_path, cp_lines, commit="a" * 40, packed=False):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "DEVLOG.md").write_text("\n".join(f"## CP{n} — x" for n in cp_lines), encoding="utf-8")
    g = tmp_path / ".git"
    (g / "refs" / "heads").mkdir(parents=True)
    (g / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    if packed:
        (g / "packed-refs").write_text(f"# pack-refs\n{commit} refs/heads/main\n", encoding="utf-8")
    else:
        (g / "refs" / "heads" / "main").write_text(commit + "\n", encoding="utf-8")
    return tmp_path


def test_build_from_the_checkout_without_a_git_program(tmp_path):
    b = read_build(_repo(tmp_path, [99, 101, 100]))
    assert b == Build("CP101", "a" * 40) and b.text() == "CP101 (aaaaaaa)"


def test_packed_ref_and_stamp_file(tmp_path):
    root = _repo(tmp_path, [5], commit="b" * 40, packed=True)
    assert read_build(root).commit == "b" * 40
    (root / "BUILD.json").write_text(json.dumps({"checkpoint": "CP7", "commit": "c" * 40}), encoding="utf-8")
    assert read_build(root) == Build("CP7", "c" * 40)


def test_nothing_known_is_unknown_not_an_error(tmp_path):
    assert read_build(tmp_path).text() == "unknown build"


def test_compare_builds():
    mine = Build("CP101", "a" * 40)
    assert compare(mine, Build("CP101", "a" * 40)) == "same"
    assert compare(mine, Build("CP99", "b" * 40)) == "older"
    assert compare(mine, Build("CP102", "c" * 40)) == "newer"
    assert compare(mine, Build("?", "")) == "unknown"


def test_machine_status_carries_build_and_waiting_reviews(tmp_path):
    from fstk.ui.machines_view import awaiting_text, version_problems
    from fstk.workspace import machines

    machines.publish(tmp_path, device="FLEX-1", machine="LenovoFlex", os_name="windows", running=[], queued=[],
                     medians={}, awaiting=[{"episode": "DS9:S02E07", "review": "delivery", "title": "A/V check"}])
    doc = json.loads((tmp_path / "FLEX-1" / "machine.json").read_text(encoding="utf-8"))
    doc["build"] = {"checkpoint": "CP1", "commit": "d" * 40}
    (tmp_path / "FLEX-1" / "machine.json").write_text(json.dumps(doc), encoding="utf-8")
    [ms] = machines.read_all(tmp_path, me="LEGION-1")
    assert awaiting_text(ms) == "S02E07 A/V check"
    assert version_problems([ms], Build("CP101", "a" * 40)) == ["LenovoFlex runs CP1 (ddddddd) (older)"]


def test_bundle_name_carries_the_checkpoint(monkeypatch):
    import fstk.build as build
    from fstk.diagnostics import bundle_name

    monkeypatch.setattr(build, "RUNNING", Build("CP101", "a" * 40))

    class P:
        machine = "LenovoFlex"

    assert bundle_name(P(), 0).startswith("fstk-debug-LenovoFlex-CP101-")


def test_nothing_is_defined_after_a_modules_main_guard():
    """2026-12-01: two helpers appended after ``if __name__ == "__main__":`` in ui/app.py did not exist yet when
    ``main()`` ran, so every launch crashed (NameError) though every test, which imports the module, passed."""
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parents[2] / "src" / "fstk"
    bad = []
    for path in src.rglob("*.py"):
        body = ast.parse(path.read_text(encoding="utf-8")).body
        for k, node in enumerate(body):
            if (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                    and isinstance(node.test.left, ast.Name) and node.test.left.id == "__name__"
                    and k != len(body) - 1):
                bad.append(f"{path.relative_to(src)}:{body[k + 1].lineno}")
    assert not bad, f"code after the __main__ guard: {bad}"


def test_the_mac_app_wrapper_starts_the_launcher_and_carries_the_icon():
    import plistlib
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    contents = root / "FromStunToKill.app" / "Contents"
    info = plistlib.loads((contents / "Info.plist").read_bytes())
    assert (contents / "Resources" / f"{info['CFBundleIconFile']}.icns").is_file()
    script = (contents / "MacOS" / info["CFBundleExecutable"]).read_text(encoding="utf-8")
    assert script.startswith("#!/bin/sh") and "tools/launch.sh" in script and "\r" not in script
    shortcut = (root / "tools" / "windows" / "make-shortcut.ps1").read_text(encoding="utf-8")
    from fstk.ui.app import APP_USER_MODEL_ID
    assert f'"{APP_USER_MODEL_ID}"' in shortcut and "fstk.ico" in shortcut and "launch.ps1" in shortcut


def test_no_class_defines_a_method_twice():
    """2026-12-02: a second ``_queue_running(self, episode)`` in MainWindow silently replaced the first (no
    arguments), and 14 tests failed. ruff does not flag a method redefined in a class body; this does."""
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parents[2] / "src" / "fstk"
    twice = []
    for path in src.rglob("*.py"):
        for cls in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(cls, ast.ClassDef):
                continue
            seen: dict[str, int] = {}
            for node in cls.body:
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    if any(isinstance(d, ast.Attribute) and d.attr in ("setter", "deleter") for d in
                           node.decorator_list):
                        continue                                  # a property's setter repeats its name
                    if node.name in seen:
                        twice.append(f"{path.relative_to(src)}:{cls.name}.{node.name} (lines {seen[node.name]}, "
                                     f"{node.lineno})")
                    seen[node.name] = node.lineno
    assert not twice, twice
