"""The visual system for the mail this application sends its owner.

Every notification used to be one line of prose sent as plain text, with the
subject built by taking the first line of that body - so for a reply, a bounce or
the daily digest, the subject and the body were the same string. That is what
this replaces.

Two rules shape everything here.

**One source, two outputs.** A message is a list of blocks; the same list renders
to plain text and to HTML. Writing them separately is how they drift, and the
plain part is not decorative: it is what the mail-command parser reads, what a
watch shows, and what survives a client that strips everything else.

**The console is the design authority.** The palette, the type scale and the
density come from ``app/web/static/css/tokens.css``, whose stated view is "an
instrument panel, not a marketing page". A message about the console should look
like the console.

What the medium dictates rather than taste, checked against how clients actually
behave in 2026:

* Gmail preserves an embedded ``<style>`` block for mail between two Gmail
  accounts, which is exactly this case - but critical properties are inlined as
  well, because "preserved" is not "guaranteed".
* Tables for layout. No flex, no grid.
* Gmail on Android *partially inverts* for dark mode: it flips light grounds and
  leaves some text alone. So no pure ``#ffffff`` or ``#000000`` anywhere, status
  is carried by a rule and a word rather than by a fill, and every cell states
  both its colour and its ground so neither is left to a client's guess.
* No images, no web fonts, no shadows, no gradients, no animation.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from typing import Literal

#: The light theme from `tokens.css`, unchanged. Light rather than the console's
#: dark-first palette because a dark email is what clients invert *badly*: they
#: flip the ground and leave the text, and the message disappears.
INK = "#12151b"
MUTED = "#5f6874"
RULE = "#dfe3ea"
GROUND = "#f7f8fa"      # --surface-2, never #ffffff: see the inversion note
PANEL = "#fdfdfe"       # a hair off white, so a client that inverts has a step
ACCENT = "#2a63cc"
OK = "#17784f"
WARN = "#8a6112"
BAD = "#c0362d"

Tone = Literal["plain", "ok", "warn", "bad", "accent"]

_TONE_COLOUR: dict[str, str] = {
    "plain": INK,
    "ok": OK,
    "warn": WARN,
    "bad": BAD,
    "accent": ACCENT,
}

SANS = (
    "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, "
    "'Helvetica Neue', Arial, sans-serif"
)
MONO = "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"


# --- blocks ----------------------------------------------------------------
#
# Deliberately few. A vocabulary of six things that each mean something is what
# keeps fourteen different emails looking like one product; a vocabulary of
# twenty is a stylesheet nobody can hold in their head.


@dataclass(slots=True)
class Lead:
    """One sentence saying what this message is. Every email has exactly one."""

    text: str


@dataclass(slots=True)
class Figures:
    """The numbers that decide whether the rest is worth reading.

    ``(value, label, tone)``. Rendered as a row on a phone and as a row on a
    desktop - three or four at most, because a row of eight numbers is a table
    pretending not to be one.
    """

    items: list[tuple[str, str, Tone]]


@dataclass(slots=True)
class Table:
    """A real table, which is what you asked for.

    ``align`` marks the columns that hold numbers, so they sit right and read
    down the column - the console's own rule, because numbers are compared.
    """

    headers: list[str]
    rows: list[list[str]]
    numeric: set[int] = field(default_factory=set)
    caption: str = ""


@dataclass(slots=True)
class Rows:
    """Label and value pairs. For settings and plans, where a table's header row
    would say nothing."""

    items: list[tuple[str, str]]


@dataclass(slots=True)
class Status:
    """Something that needs a decision, marked by a left rule and a word.

    Never by a background fill alone: Gmail's dark mode inverts grounds, and a
    warning that depends on being yellow stops being a warning.
    """

    tone: Tone
    text: str


@dataclass(slots=True)
class Note:
    """Muted, secondary. The sentence you read only if the numbers surprised you."""

    text: str


Block = Lead | Figures | Table | Rows | Status | Note


@dataclass(slots=True)
class Message:
    """A notification, ready to send.

    ``subject`` is written rather than lifted from the body - the whole point.
    """

    subject: str
    blocks: list[Block]
    title: str = ""
    #: Shown last, in a muted rule-off block. The command list, mostly.
    footer: list[Block] = field(default_factory=list)

    @property
    def text(self) -> str:
        return to_text(self.blocks + self.footer)

    @property
    def html(self) -> str:
        return to_html(self)


# --- plain text ------------------------------------------------------------


def _pad(value: str, width: int, right: bool = False) -> str:
    return value.rjust(width) if right else value.ljust(width)


def to_text(blocks: list[Block]) -> str:
    """The written plain-text part.

    Not the HTML with its tags removed. This is what the command parser reads and
    what a watch renders, so it is laid out for reading rather than salvaged.
    """
    out: list[str] = []
    for block in blocks:
        if isinstance(block, Lead | Note):
            # The distinction is visual - a lead reads as body, a note as an
            # aside - and plain text has no way to say it. Both are paragraphs.
            out += [block.text, ""]
        elif isinstance(block, Status):
            out += [f"[{block.tone.upper()}] {block.text}" if block.tone != "plain"
                    else block.text, ""]
        elif isinstance(block, Figures):
            width = max((len(label) for _, label, _ in block.items), default=0)
            out += [f"  {_pad(label, width)}  {value}" for value, label, _ in block.items]
            out.append("")
        elif isinstance(block, Rows):
            width = max((len(label) for label, _ in block.items), default=0)
            out += [f"  {_pad(label, width)}  {value}" for label, value in block.items]
            out.append("")
        elif isinstance(block, Table):
            out += _table_text(block)
    # One trailing blank, never a run of them.
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


def _table_text(table: Table) -> list[str]:
    columns = list(zip(table.headers, *table.rows, strict=False)) if table.rows else [
        (h,) for h in table.headers
    ]
    widths = [max(len(str(cell)) for cell in column) for column in columns]
    lines = []
    if table.caption:
        lines.append(table.caption)
    lines.append(
        "  " + "  ".join(
            _pad(head, widths[i], i in table.numeric) for i, head in enumerate(table.headers)
        )
    )
    lines.append("  " + "  ".join("-" * w for w in widths))
    for row in table.rows:
        lines.append(
            "  " + "  ".join(
                _pad(str(cell), widths[i], i in table.numeric) for i, cell in enumerate(row)
            )
        )
    lines.append("")
    return lines


# --- html ------------------------------------------------------------------

_STYLE = f"""
  body {{ margin:0; padding:0; background:{GROUND}; }}
  .wrap {{ width:100%; background:{GROUND}; }}
  .card {{ width:100%; max-width:560px; background:{PANEL};
           border:1px solid {RULE}; border-radius:10px; }}
  .pad {{ padding:20px 22px; }}
  h1 {{ margin:0 0 4px; font:600 19px/1.3 {SANS}; color:{INK}; }}
  p  {{ margin:0 0 12px; font:400 15px/1.55 {SANS}; color:{INK}; }}
  .note {{ font:400 13px/1.5 {SANS}; color:{MUTED}; margin:0 0 12px; }}
  table.data {{ border-collapse:collapse; width:100%; margin:0 0 16px; }}
  table.data th {{ font:600 12px/1.4 {SANS}; color:{MUTED}; text-align:left;
                   text-transform:uppercase; letter-spacing:.04em;
                   padding:0 10px 6px 0; border-bottom:1px solid {RULE}; }}
  table.data td {{ font:400 14px/1.5 {SANS}; color:{INK};
                   padding:7px 10px 7px 0; border-bottom:1px solid {RULE};
                   font-variant-numeric:tabular-nums; }}
  .num {{ text-align:right; font-family:{MONO}; }}
  .fig-v {{ font:600 22px/1.2 {SANS}; color:{INK};
            font-variant-numeric:tabular-nums; }}
  .fig-k {{ font:400 12px/1.4 {SANS}; color:{MUTED}; }}
  .rule {{ border-left:3px solid {RULE}; padding:2px 0 2px 12px; margin:0 0 14px; }}
  .foot {{ border-top:1px solid {RULE}; }}
"""


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def _figures_html(block: Figures) -> str:
    cells = "".join(
        f'<td style="padding:0 18px 0 0;vertical-align:top;">'
        f'<div class="fig-v" style="font:600 22px/1.2 {SANS};'
        f'color:{_TONE_COLOUR[tone]};font-variant-numeric:tabular-nums;">{_e(value)}</div>'
        f'<div class="fig-k" style="font:400 12px/1.4 {SANS};color:{MUTED};">{_e(label)}</div>'
        "</td>"
        for value, label, tone in block.items
    )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
        f'style="margin:0 0 18px;"><tr>{cells}</tr></table>'
    )


def _table_html(block: Table) -> str:
    head = "".join(
        f'<th style="font:600 12px/1.4 {SANS};color:{MUTED};text-align:'
        f'{"right" if i in block.numeric else "left"};text-transform:uppercase;'
        f'letter-spacing:.04em;padding:0 10px 6px 0;border-bottom:1px solid {RULE};">'
        f"{_e(head_text)}</th>"
        for i, head_text in enumerate(block.headers)
    )
    body = "".join(
        "<tr>"
        + "".join(
            f'<td style="font:400 14px/1.5 {SANS};color:{INK};padding:7px 10px 7px 0;'
            f"border-bottom:1px solid {RULE};font-variant-numeric:tabular-nums;"
            f'text-align:{"right" if i in block.numeric else "left"};'
            f'{f"font-family:{MONO};" if i in block.numeric else ""}">{_e(cell)}</td>'
            for i, cell in enumerate(row)
        )
        + "</tr>"
        for row in block.rows
    )
    caption = (
        f'<div class="note" style="font:400 13px/1.5 {SANS};color:{MUTED};'
        f'margin:0 0 6px;">{_e(block.caption)}</div>'
        if block.caption
        else ""
    )
    return (
        caption
        + '<table class="data" role="presentation" cellpadding="0" cellspacing="0" '
        'border="0" style="border-collapse:collapse;width:100%;margin:0 0 16px;">'
        f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
    )


def _block_html(block: Block) -> str:
    if isinstance(block, Lead):
        return (
            f'<p style="margin:0 0 14px;font:400 15px/1.55 {SANS};color:{INK};">'
            f"{_e(block.text)}</p>"
        )
    if isinstance(block, Note):
        return (
            f'<p style="margin:0 0 12px;font:400 13px/1.5 {SANS};color:{MUTED};">'
            f"{_e(block.text)}</p>"
        )
    if isinstance(block, Status):
        colour = _TONE_COLOUR[block.tone]
        return (
            f'<div style="border-left:3px solid {colour};padding:2px 0 2px 12px;'
            f'margin:0 0 14px;"><span style="font:600 14px/1.5 {SANS};color:{colour};">'
            f"{_e(block.text)}</span></div>"
        )
    if isinstance(block, Figures):
        return _figures_html(block)
    if isinstance(block, Table):
        return _table_html(block)
    rows = "".join(
        f'<tr><td style="font:400 13px/1.6 {SANS};color:{MUTED};'
        f'padding:2px 14px 2px 0;white-space:nowrap;">{_e(label)}</td>'
        f'<td style="font:400 14px/1.6 {SANS};color:{INK};padding:2px 0;'
        f'font-variant-numeric:tabular-nums;">{_e(value)}</td></tr>'
        for label, value in block.items
    )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
        f'style="margin:0 0 16px;">{rows}</table>'
    )


def to_html(message: Message) -> str:
    """The HTML part: one card, one column, 560px, tables all the way down."""
    body = "".join(_block_html(b) for b in message.blocks)
    foot = (
        '<tr><td class="pad foot" style="padding:16px 22px 20px;'
        f'border-top:1px solid {RULE};">'
        + "".join(_block_html(b) for b in message.footer)
        + "</td></tr>"
        if message.footer
        else ""
    )
    title = (
        f'<h1 style="margin:0 0 10px;font:600 19px/1.3 {SANS};color:{INK};">'
        f"{_e(message.title)}</h1>"
        if message.title
        else ""
    )
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light">'
        f"<style>{_STYLE}</style></head>"
        f'<body style="margin:0;padding:0;background:{GROUND};">'
        '<table role="presentation" class="wrap" cellpadding="0" cellspacing="0" '
        f'border="0" width="100%" style="background:{GROUND};">'
        '<tr><td align="center" style="padding:18px 12px;">'
        '<table role="presentation" class="card" cellpadding="0" cellspacing="0" '
        f'border="0" width="560" style="width:100%;max-width:560px;background:{PANEL};'
        f'border:1px solid {RULE};border-radius:10px;">'
        f'<tr><td class="pad" style="padding:22px 22px 6px;">{title}{body}</td></tr>'
        f"{foot}"
        "</table></td></tr></table></body></html>"
    )
