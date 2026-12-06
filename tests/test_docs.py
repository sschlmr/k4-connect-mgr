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
