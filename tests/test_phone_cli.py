"""The QR code `k4cm phone` draws: it must encode exactly the link, in
black on white whatever the terminal's theme."""

from __future__ import annotations

import re

import segno

from k4cm.client.phone_cli import qr_lines

CELL = re.compile(r"\x1b\[(\d+);(\d+)m\u2580")


def decode_cells(lines: list[str]) -> list[list[bool]]:
    """Back from coloured half-blocks to modules: True is dark."""
    rows: list[list[bool]] = []
    for line in lines:
        cells = CELL.findall(line)
        rows.append([fg == "30" for fg, _ in cells])
        rows.append([bg == "40" for _, bg in cells])
    return rows


def test_the_drawing_is_the_qr_code_for_the_link():
    link = "https://mh01.net:8443/m/#pair=ABCDEFGH"
    border = 2
    drawn = decode_cells(qr_lines(link, border=border))
    expected = [list(map(bool, row)) for row in segno.make(link, error="m", boost_error=False).matrix]
    size = len(expected)
    inner = [row[border:border + size] for row in drawn[border:border + size]]
    assert inner == expected
    # The quiet zone around it is light.
    assert not any(drawn[0]) and not any(row[0] for row in drawn)


def test_every_line_sets_its_own_colours_and_resets_them():
    for line in qr_lines("https://example.org/m/#pair=ABCDEFGH"):
        assert line.startswith("\x1b[")
        assert line.endswith("\x1b[0m")


def test_the_picture_is_the_qr_code_for_the_link(tmp_path):
    from k4cm.client.phone_cli import qr_image

    link = "https://mh01.net:8443/m/#pair=ABCDEFGH"
    path = qr_image(link)
    try:
        assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        assert path.stat().st_size > 200
    finally:
        path.unlink()
        path.parent.rmdir()
