"""The UI's source, as one string per language.

The frontend is split across many small files - modules under ``static/js``,
sections under ``static/css``, Jinja partials under ``web/templates``. The
inventory tests do not care which file a control lives in; they care that the UI
still contains it. So they read the whole of each language through here.

This is deliberately a concatenation and not a parser. Every assertion in
``test_ui_inventory.py`` is a substring check, and concatenation preserves both
the text and the totals - ``JS.count(".click()")`` counts the same eight call
sites whether they sit in one file or in twelve.

What this cannot do is notice that the module graph no longer links. A missing
export or a mistyped path leaves every string in place and still renders a blank
page, so ``test_ui_modules.py`` checks the graph itself.

**Nor can either of them notice that the JavaScript does not compile**, and this
sentence used to claim the two were sufficient together. They are not. Both are
text checks: a duplicate ``const`` leaves every control still named here and
every import still resolving there, and the page is blank because the module
never parsed. That shipped - the console served every asset and called no
endpoint at all, and the only symptom was an absence in the log. So
``test_ui_modules.py`` now also parses each module with Node.

Three checks, then, and the same symptom behind all of them: strings, graph, and
parse. A blank page is what any one of them failing looks like from outside, and
none of the three is sufficient alone.
"""

from __future__ import annotations

import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "app" / "web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"


def _joined(*roots: Path, suffix: str) -> str:
    """Every matching file under ``roots``, sorted for a stable failure message."""
    files: list[Path] = []
    for root in roots:
        if root.is_dir():
            files.extend(sorted(p for p in root.rglob(f"*{suffix}") if p.is_file()))
        elif root.is_file():
            files.append(root)
    return "\n".join(p.read_text(encoding="utf-8") for p in files)


def _stylesheet() -> str:
    """``app.css`` with its ``@import``s expanded in place.

    Cascade order, not alphabetical, and the distinction is load-bearing: the
    theme test reads the dark palette as "everything before the first ``@media``",
    which is only the tokens block if the files appear in the order the browser
    applies them. Expanding the imports reproduces the single stylesheet the
    browser assembles, so the concatenation and the rendered page agree.
    """
    entry = STATIC / "app.css"
    if not entry.is_file():
        return ""
    text = entry.read_text(encoding="utf-8")
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        match = re.match(r'\s*@import\s+"([^"]+)"\s*;', line)
        if not match:
            out.append(line)
            continue
        part = entry.parent / match.group(1)
        out.append(part.read_text(encoding="utf-8") if part.is_file() else line)
    return "".join(out)


#: Entry points are included alongside their parts - ``app.js`` still holds the
#: boot code, and it is asserted against like everything else.
JS = _joined(STATIC / "app.js", STATIC / "js", suffix=".js")
CSS = _stylesheet()
HTML = _joined(STATIC / "index.html", TEMPLATES, suffix=".html")

__all__ = ["CSS", "HTML", "JS", "STATIC", "TEMPLATES", "WEB"]
