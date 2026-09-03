"""What a campaign produced, in words.

Three moments report on a finished campaign - it completing, you stopping it, and
the results arriving a week later once replies have had time to land. Written
separately they would drift into three vocabularies for the same numbers, so
they share one formatter here.

The first line is the headline, because that is what becomes the email subject:
``email_self._subject`` promotes it and truncates at 90 characters. Everything
after it is the body, and WhatsApp gets the whole thing as one message.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

#: How long to wait before reporting the reply rate.  Replies arrive over days -
#: ``FOLLOWUP_DAYS`` defaults to 7,21 for exactly that reason - so a rate quoted
#: the moment the queue empties is always about zero and says nothing.
RESULTS_AFTER_DAYS = 7


def _when(stamp: str | None) -> str:
    if not stamp:
        return ""
    try:
        return datetime.fromisoformat(stamp).strftime("%a %d %b")
    except ValueError:
        return ""


def _span(outcome: dict[str, Any]) -> str:
    """"over 3 days, Thu 04 to Mon 07 Sep", or a single day named plainly."""
    first, last = _when(outcome["first_send"]), _when(outcome["last_send"])
    if not first:
        return ""
    days = outcome["days"]
    if days <= 1 or first == last:
        return f" on {first}"
    return f" over {days} days, {first} to {last}"


def _rate(part: int, whole: int) -> str:
    return f"{part / whole * 100:.1f}%" if whole else "0.0%"


def _variants(outcome: dict[str, Any]) -> list[str]:
    """One line per message, so the comparison is readable on a phone.

    Only when there is something to compare: a single message with its own reply
    rate repeated underneath the headline is noise.
    """
    rows = [v for v in outcome.get("variants", []) if v["sent"]]
    if len(rows) < 2:
        return []
    width = max(len(v["template"]) for v in rows)
    return [
        f"  {v['template']:<{width}}  {v['sent']} sent · {v['replied']} "
        f"{'reply' if v['replied'] == 1 else 'replies'} · {_rate(v['replied'], v['sent'])}"
        for v in rows
    ]


def finished(outcome: dict[str, Any]) -> str:
    """The moment the queue empties. What went out, not how it did.

    Deliberately does not quote a reply rate: at this instant it is always about
    zero, and printing it would make a successful campaign look like a failure.
    It says when the real number is coming instead.
    """
    head = (
        f"Campaign #{outcome['id']} '{outcome['name']}' finished - "
        f"{outcome['sent']} sent"
    )
    if outcome["failed"]:
        head += f", {outcome['failed']} failed"
    if outcome["skipped"]:
        head += f", {outcome['skipped']} skipped"
    if outcome["dry_run"]:
        head += " (dry run - nothing was actually mailed)"

    lines = [head]
    span = _span(outcome)
    if span:
        lines.append(f"Sent{span}." + (
            f" {outcome['bounced']} bounced so far." if outcome["bounced"] else ""
        ))

    scheduled = outcome["followups"]["scheduled"]
    if scheduled:
        due = _when(outcome["followups"]["next_due"])
        lines.append(
            f"{scheduled} follow-up{'' if scheduled == 1 else 's'} scheduled"
            + (f", the first on {due}." if due else ".")
        )

    if outcome["sent"] and not outcome["dry_run"]:
        lines.append(
            f"Replies take time - I will send the results in {RESULTS_AFTER_DAYS} days."
        )
    return "\n".join(lines)


def stopped(outcome: dict[str, Any]) -> str:
    """You pressed Stop. Worth a record of what had already gone out."""
    head = (
        f"Campaign #{outcome['id']} '{outcome['name']}' stopped - "
        f"{outcome['sent']} sent"
    )
    if outcome["pending"]:
        head += f", {outcome['pending']} never sent"
    lines = [head]
    span = _span(outcome)
    if span:
        lines.append(f"Sent{span}.")
    if outcome["followups"]["scheduled"]:
        lines.append(
            f"{outcome['followups']['scheduled']} follow-up(s) are still scheduled for "
            "the people who were contacted."
        )
    return "\n".join(lines)


def results(outcome: dict[str, Any]) -> str:
    """A week later, when the reply rate finally means something."""
    replied, sent = outcome["replied"], outcome["sent"]
    head = (
        f"Campaign #{outcome['id']} '{outcome['name']}' results - "
        f"{replied} {'reply' if replied == 1 else 'replies'} from {sent} sent "
        f"({_rate(replied, sent)})"
    )
    lines = [head]

    # Each clause is its own sentence, so each starts with a capital. Capitalising
    # only the first left "2 bounced (6.2%). sent over 3 days." on the page.
    # `capitalize()` would lowercase the rest, which ruins "Thu 04 to Mon 07 Sep".
    detail = []
    if outcome["bounced"]:
        detail.append(f"{outcome['bounced']} bounced ({_rate(outcome['bounced'], sent)})")
    span = _span(outcome)
    if span:
        detail.append(f"sent{span}".strip())
    if detail:
        lines.append(". ".join(d[:1].upper() + d[1:] for d in detail) + ".")

    sent_followups = outcome["followups"]["sent"]
    if sent_followups:
        lines.append(f"{sent_followups} follow-up(s) went out in that time.")

    lines.extend(_variants(outcome))
    return "\n".join(lines)
