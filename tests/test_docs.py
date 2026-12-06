"""`k4cm docs` finds the guide where each installer puts it."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from k4cm.client import docs
from k4cm.client.main import app


def place(tmp_path: Path, exe: str, guide: str) -> Path:
    exe_path, guide_path = tmp_path / exe, tmp_path / guide
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    exe_path.write_text("")
    guide_path.parent.mkdir(parents=True, exist_ok=True)
    guide_path.write_text("# guide")
    return exe_path


def found(tmp_path: Path, exe: Path) -> Path | None:
    for candidate in docs.candidates(exe, tmp_path / "nowhere" / "src" / "k4cm", tmp_path / "home"):
        if candidate.is_file():
            return candidate
    return None


def test_windows_guide_is_next_to_the_program(tmp_path):
    exe = place(tmp_path, "Client/k4cm.exe", "Client/k4cm-guide.md")
    assert found(tmp_path, exe) == tmp_path / "Client/k4cm-guide.md"


def test_macos_guide_is_under_share_doc(tmp_path):
    exe = place(tmp_path, "local/libexec/k4cm/k4cm", "local/share/doc/k4cm/k4cm-guide.md")
    assert found(tmp_path, exe) == tmp_path / "local/share/doc/k4cm/k4cm-guide.md"


def test_macos_symlink_is_followed(tmp_path):
    exe = place(tmp_path, "local/libexec/k4cm/k4cm", "local/share/doc/k4cm/k4cm-guide.md")
    (tmp_path / "local/bin").mkdir()
    link = tmp_path / "local/bin/k4cm"
    link.symlink_to(exe)
    assert found(tmp_path, link) == tmp_path / "local/share/doc/k4cm/k4cm-guide.md"


def test_linux_guide_is_under_the_prefix(tmp_path):
    exe = place(tmp_path, "home/.local/bin/k4cm", "home/.local/share/doc/k4cm/k4cm-guide.md")
    assert found(tmp_path, exe) == tmp_path / "home/.local/share/doc/k4cm/k4cm-guide.md"


def test_the_command_shows_the_guide_and_the_online_copy():
    result = CliRunner().invoke(app, ["docs"])
    assert result.exit_code == 0, result.output
    # In a source checkout the guide is the repository's docs/ copy.
    assert "docs/k4cm-guide.md" in result.output.splitlines()[0]
    assert docs.ONLINE in result.output


def test_the_guide_renders_as_a_readable_page():
    from k4cm.client.guide_html import render

    source = (Path(__file__).parents[1] / "docs" / "k4cm-guide.md").read_text(encoding="utf-8")
    page = render(source, "9.9.9")
    assert page.startswith("<!DOCTYPE html>")
    assert "<table>" in page and "| --- |" not in page  # tables are tables, not pipes
    assert "<pre><code>" in page  # command output keeps its columns
    assert 'href="#user-guide"' in page and 'id="user-guide"' in page  # the contents sidebar links
    assert "client 9.9.9" in page


def test_open_writes_the_page_and_opens_it(tmp_path, monkeypatch):
    monkeypatch.setenv("K4CM_CLIENT_DIR", str(tmp_path))
    opened = []
    monkeypatch.setattr("typer.launch", lambda url: opened.append(url))
    result = CliRunner().invoke(app, ["docs", "--open"])
    assert result.exit_code == 0, result.output
    page = tmp_path / "guide.html"
    assert page.is_file() and "<nav>" in page.read_text(encoding="utf-8")
    assert opened == [page.as_uri()]


def test_help_groups_the_commands_most_used_first():
    import re

    result = CliRunner().invoke(app, ["--help"], env={"COLUMNS": "100"})
    text = re.sub(r"\x1b\[[0-9;]*m", "", result.output)  # CI forces colour
    panels = [text.index(f"─ {name} ") for name in ("Control", "Monitoring", "Info", "Administration")]
    assert panels == sorted(panels)
    control = text[panels[0]:panels[1]]
    for command in ("request", "release", "queue", "schedule", "calendar"):
        assert command in control
    assert "status" in text[panels[1]:panels[2]] and "watch" in text[panels[1]:panels[2]]
    assert "docs" in text[panels[2]:panels[3]] and "config" in text[panels[2]:panels[3]]
