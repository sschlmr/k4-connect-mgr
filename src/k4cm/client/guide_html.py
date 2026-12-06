"""The guide as a web page, for `k4cm docs --open`.

The installers ship the guide as Markdown, which is the source of truth and
what scripts/guide_pdf.py prints from. Opened as it is, it shows as plain text
(the macOS default app, Notepad), where the tables and the box-drawing diagram
fall apart. So `--open` renders it to HTML each time, from the copy installed
with this client so the page always matches the installed version, and opens
it in the browser. The page is self-contained (inline CSS, no scripts, no
network) and is written to the client's settings folder.
"""

from __future__ import annotations

import html
import re

import markdown

CSS = """
:root { --ink: #1d2733; --quiet: #5b6676; --accent: #1f5fa8; --soft: #eef3fa; --rule: #d8dee6; --code: #f6f8fb; }
* { box-sizing: border-box; }
html { font: 16px/1.6 -apple-system, 'Segoe UI', 'Helvetica Neue', Arial, sans-serif; color: var(--ink); }
body { margin: 0; display: flex; }
nav { position: sticky; top: 0; height: 100vh; overflow-y: auto; width: 290px; flex: none;
  padding: 24px 18px; background: var(--soft); border-right: 1px solid var(--rule); font-size: 14px; }
nav .title { font-weight: 700; font-size: 17px; margin-bottom: 14px; }
nav ul { list-style: none; margin: 0; padding: 0; }
nav > ul > li { margin: 0 0 10px; }
nav > ul > li > a { font-weight: 600; color: var(--ink); }
nav ul ul { margin: 3px 0 0 12px; }
nav ul ul a { color: var(--quiet); }
nav a { text-decoration: none; display: block; padding: 1px 0; }
nav a:hover { color: var(--accent); }
main { flex: 1; min-width: 0; max-width: 980px; padding: 28px 44px 80px; }
a { color: var(--accent); }
h1 { font-size: 32px; margin: 0 0 8px; }
h2 { font-size: 25px; margin: 48px 0 12px; padding: 10px 14px; background: var(--soft);
  border-left: 5px solid var(--accent); border-radius: 0 6px 6px 0; }
h3 { font-size: 19px; margin: 30px 0 8px; padding-bottom: 4px; border-bottom: 1px solid var(--rule); }
h4 { font-size: 16px; margin: 22px 0 6px; }
code { font: 0.88em Menlo, Consolas, 'DejaVu Sans Mono', monospace; background: #eef1f5;
  padding: 1px 4px; border-radius: 3px; }
pre { background: var(--code); border: 1px solid var(--rule); border-radius: 6px; padding: 12px 14px;
  overflow-x: auto; line-height: 1.35; }
pre code { background: none; padding: 0; font-size: 13.5px; white-space: pre; }
table { border-collapse: collapse; margin: 10px 0 18px; font-size: 14.5px; display: block; overflow-x: auto; }
th, td { border: 1px solid var(--rule); padding: 6px 10px; vertical-align: top; text-align: left; }
th { background: #eef2f7; font-weight: 600; }
tbody tr:nth-child(even) td { background: #fafbfd; }
blockquote { margin: 12px 0; padding: 4px 14px; border-left: 4px solid var(--rule); color: var(--quiet); }
@media (max-width: 900px) { body { display: block; } nav { position: static; height: auto; width: auto; }
  main { padding: 20px; } }
@media print { nav { display: none; } main { max-width: none; padding: 0; } }
"""


def _nav(tokens: list[dict]) -> str:
    """The contents sidebar: the guide's parts (##) and their sections (###)."""
    parts = []
    for top in tokens:  # the single # title
        for part in top.get("children", []) if top["level"] == 1 else [top]:
            sections = "".join(
                f'<li><a href="#{s["id"]}">{s["name"]}</a></li>' for s in part.get("children", [])
            )
            parts.append(
                f'<li><a href="#{part["id"]}">{part["name"]}</a>'
                + (f"<ul>{sections}</ul>" if sections else "")
                + "</li>"
            )
    return "<ul>" + "".join(parts) + "</ul>"


def render(source: str, version: str) -> str:
    """The whole page for the guide's Markdown `source`."""
    md = markdown.Markdown(extensions=["tables", "fenced_code", "toc"], extension_configs={"toc": {"toc_depth": "1-3"}})
    body = md.convert(source)
    match = re.search(r"^# (.+)$", source, re.MULTILINE)
    title = match.group(1).strip() if match else "K4CM Guide"
    return (
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body>"
        f"<nav><div class=\"title\">{html.escape(title)}</div>"
        f"<div style=\"color:var(--quiet);margin:-10px 0 14px\">client {html.escape(version)}</div>"
        f"{_nav(md.toc_tokens)}</nav>"
        f"<main>{body}</main></body></html>\n"
    )
