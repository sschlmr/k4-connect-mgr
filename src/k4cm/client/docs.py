"""`k4cm docs` — where the guide is on this machine.

Each installer puts the guide somewhere different, next to where it put the
program, so the guide is found from the running executable rather than from
a fixed list:

  Windows  next to k4cm.exe       C:\\Program Files\\K4 Connect Manager Client\\
  macOS    <prefix>/share/doc/k4cm, with the program in <prefix>/libexec/k4cm/
  Linux    <prefix>/share/doc/k4cm, with the program in <prefix>/bin/
           (PREFIX is /usr/local, or ~/.local for a no-sudo install)

Run from a source checkout, it is the repository's docs/ folder. The online
copy is always given too, since an older install may hold an older guide.

`--open` shows it as a web page (guide_html.py) rather than opening the .md
file, which every platform shows as plain text with the tables broken.
"""

from __future__ import annotations

import sys
from pathlib import Path

import typer

GUIDE = "k4cm-guide.md"
ONLINE = "https://github.com/sschlmr/k4-connect-mgr/blob/main/docs/k4cm-guide.md"


def candidates(executable: Path, package_dir: Path, home: Path) -> list[Path]:
    """Where an installed guide may be, most likely first."""
    exe = executable.resolve()
    places = [exe.parent / GUIDE]  # Windows
    for ancestor in list(exe.parents)[:3]:  # <prefix>/bin, <prefix>/libexec/k4cm
        places.append(ancestor / "share" / "doc" / "k4cm" / GUIDE)
    places.append(package_dir.parents[1] / "docs" / GUIDE)  # source checkout: src/k4cm -> repo
    places.append(Path("/usr/local/share/doc/k4cm") / GUIDE)
    places.append(home / ".local" / "share" / "doc" / "k4cm" / GUIDE)
    unique: list[Path] = []
    for place in places:
        if place not in unique:
            unique.append(place)
    return unique


def find_guide() -> Path | None:
    import k4cm

    for place in candidates(Path(sys.executable), Path(k4cm.__file__).parent, Path.home()):
        if place.is_file():
            return place
    return None


def docs(
    open_it: bool = typer.Option(False, "--open", help="Open the guide in your browser as well"),
) -> None:
    """Where the K4CM guide is on this machine; --open shows it in your browser."""
    guide = find_guide()
    if guide:
        typer.echo(f"Guide:   {guide}")
    else:
        typer.echo("Guide:   not found on this machine (the installers put it next to the program)")
    typer.echo(f"Online:  {ONLINE}")
    if not open_it:
        return
    if guide is None:
        typer.launch(ONLINE)
        return
    page = write_page(guide)
    typer.echo(f"Opened:  {page}")
    typer.launch(page.as_uri())


def write_page(guide: Path) -> Path:
    """Render the guide to guide.html in the client's settings folder."""
    from .. import __version__
    from ..paths import client_config_dir
    from .guide_html import render

    folder = client_config_dir()
    folder.mkdir(parents=True, exist_ok=True)
    page = folder / "guide.html"
    page.write_text(render(guide.read_text(encoding="utf-8"), __version__), encoding="utf-8")
    return page
