"""The part of a reply the person typed, without our own message quoted beneath it."""

from __future__ import annotations

import re

_QUOTE_HEADER = re.compile(
    r"(?i)^(?:-{2,}\s*$|on .{0,80}wrote:$|le .{0,80}a écrit\s*:$|from:\s|de\s*:\s)"
)


def strip_quoted(text: str) -> str:
    """Drop the quoted original beneath a reply.

    Our own template ends with an opt-out sentence, so scanning the quoted copy
    would make every reply look like an opt-out.
    """
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(">"):
            continue
        if _QUOTE_HEADER.match(stripped):
            break
        lines.append(line)
    return "\n".join(lines)
