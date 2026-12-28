"""What each notification actually says.

One function per message, each returning a :class:`~app.notify.render.Message`
with a written subject and a list of blocks. The blocks render to plain text and
to HTML from one description, so the two cannot say different things.

The rule for a subject, applied everywhere here: it carries **the number that
decides whether you open it**. Promoting the first line of the body - which is
what this replaces - produced an inbox where the subject and the body were the
same sentence, so nothing could be triaged without opening it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.notify.render import Figures, Lead, Message, Note, Rows, Status, Table

#: Reply to any of our notifications with one of these.  Kept here rather than in
#: the parser so the help text and the grammar are written once; `commands.py`
#: imports it to decide what it understands.
COMMANDS: tuple[tuple[str, str], ...] = (
    ("stats", "every campaign: what is running, what finished, what is idle"),
    ("stats <name>", "one campaign in detail, with the addresses that replied"),
    ("<name>", "the same thing, if the name is not also a command"),
    ("pause [name]", "hold a campaign without ending it"),
    ("stop [name]", "end it for good and release its addresses"),
    ("help", "this list"),
)


def _pct(part: int, whole: int) -> str:
    return f"{part / whole * 100:.1f}%" if whole else "0.0%"


def _what_came(reply: dict[str, Any]) -> str:
    """One word or two for the digest's reply table. A guess says that it is one."""
    if reply["automatic"]:
        return "automatic"
    if reply.get("guess"):
        return f"maybe {reply['guess']}".replace("_", " ")
    return str(reply["kind"]).replace("_", " ")


def _short(stamp: str | None) -> str:
    if not stamp:
        return "—"
    try:
        return datetime.fromisoformat(stamp).strftime("%a %d %b, %H:%M")
    except ValueError:
        return "—"


def _command_block() -> Table:
    return Table(
        headers=["Reply with", "and you get"],
        rows=[[command, what] for command, what in COMMANDS],
        caption="Reply to this message — the answer comes back in this thread.",
    )


# --- the control thread ----------------------------------------------------


def control_thread(*, state: dict[str, Any], campaigns: list[dict[str, Any]]) -> Message:
    """The message every command is answered from.

    Sent when the application starts. It is the only email that exists to be
    replied to rather than read, so the command table is the content and the
    status is the preamble.
    """
    running = [c for c in campaigns if c["state"] == "running"]
    blocks: list[Any] = [
        Lead(
            "This thread is the remote control. Reply to it and I answer here — "
            "no app, no login, works from a phone."
        ),
        Rows([
            ("Sending", "yes" if state.get("ready") else "not ready"),
            ("Campaigns", f"{len(campaigns)} total, {len(running)} running"),
            ("Today", f"{state.get('sent_today', 0)} of {state.get('ceiling', 0)} sent"),
            ("Window", state.get("window", "—")),
        ]),
    ]
    if running:
        blocks.append(Status("ok", f"Running now: {running[0]['name']}"))
    elif state.get("problems"):
        blocks.append(Status("warn", state["problems"][0]))
    else:
        blocks.append(Note("Nothing is sending at the moment."))

    return Message(
        subject="Startup Mailer is running — reply “help” for commands",
        title="Remote control",
        blocks=blocks,
        footer=[_command_block(), Note(
            "A new thread like this one arrives each time the app restarts. "
            "Older threads keep working for 30 days."
        )],
    )


def command_help() -> Message:
    return Message(
        subject="Commands",
        title="What I understand",
        blocks=[Lead("Reply with any of these. The answer comes back in this thread.")],
        footer=[_command_block()],
    )


# --- command answers -------------------------------------------------------

#: States that mean the campaign is doing something right now.
LIVE = ("running", "queued", "paused")


def stats_overview(campaigns: list[dict[str, Any]]) -> Message:
    """Everything, in the order you care about it.

    Active first, then what has finished recently, then the names of the rest -
    a campaign you started and abandoned is exactly what you want named when you
    ask what is going on, and it is what a list built from sends alone drops.
    """
    live = [c for c in campaigns if c["state"] in LIVE]
    done = [c for c in campaigns if c["state"] in ("done", "stopped")]
    idle = [c for c in campaigns if c["state"] == "draft"]

    total_sent = sum(c["sent"] for c in campaigns)
    total_replied = sum(c["replied"] for c in campaigns)

    blocks: list[Any] = [
        Figures([
            (str(len(live)), "active", "accent" if live else "plain"),
            (f"{total_sent:,}", "sent", "plain"),
            (f"{total_replied:,}", "replies", "ok" if total_replied else "plain"),
            (_pct(total_replied, total_sent), "reply rate", "plain"),
        ]),
    ]

    if live:
        blocks.append(Table(
            headers=["Campaign", "State", "Sent", "Replies"],
            rows=[[c["name"], c["state"], f"{c['sent']:,}", str(c["replied"])] for c in live],
            numeric={2, 3},
            caption="Active",
        ))
    else:
        blocks.append(Note("Nothing is running."))

    if done:
        blocks.append(Table(
            headers=["Campaign", "State", "Sent", "Replies"],
            rows=[[c["name"], c["state"], f"{c['sent']:,}", str(c["replied"])]
                  for c in done[:8]],
            numeric={2, 3},
            caption="Finished",
        ))
    if idle:
        # Names only. A draft has no numbers worth a table row, and leaving it out
        # entirely is how you forget it exists.
        blocks.append(Note("Drafts: " + ", ".join(c["name"] for c in idle[:12])))

    return Message(
        subject=(
            f"{len(live)} active · {total_sent:,} sent · {total_replied} replies"
            if campaigns else "No campaigns yet"
        ),
        title="All campaigns",
        blocks=blocks,
        footer=[Note("Reply with a campaign name for its detail, or “help” for the list.")],
    )


def campaign_stats(outcome: dict[str, Any]) -> Message:
    """One campaign, in the detail the screen shows."""
    sent, replied = outcome["sent"], outcome["replied"]
    blocks: list[Any] = [
        Figures([
            (f"{sent:,}", "sent", "plain"),
            (str(replied), "replies", "ok" if replied else "plain"),
            (_pct(replied, sent), "reply rate", "plain"),
            (str(outcome["bounced"]), "bounced",
             "bad" if outcome["bounce_rate"] > 0.05 else "plain"),
        ]),
        Rows([
            ("State", outcome["state"]),
            ("Queue", f"{outcome['pending']:,} pending · {outcome['skipped']} skipped"),
            ("Ran", f"{outcome['days']} day(s)" if outcome["days"] else "not yet"),
            ("Follow-ups", f"{outcome['followups']['scheduled']} scheduled, "
                           f"{outcome['followups']['sent']} sent"),
        ]),
    ]

    automatic = outcome.get("replies_auto", 0)
    if outcome.get("replies_total"):
        blocks.append(Note(
            f"{outcome['replies_total']} messages came back — {replied} from a person, "
            f"{automatic} automatic. Only the people are in the rate."
        ))
    repliers = outcome.get("repliers") or []
    if repliers:
        blocks.append(Table(
            headers=["Who replied", "When", "What"],
            rows=[
                [r["email"], _short(r["received_at"]), _what_came(r)]
                for r in repliers[:15]
            ],
            caption="Newest first",
        ))
    if outcome["bounce_rate"] > 0.05:
        blocks.append(Status(
            "bad",
            f"Bounce rate {_pct(outcome['bounced'], sent)} — above the 5% that puts "
            "a Gmail account at risk.",
        ))

    return Message(
        subject=f"{outcome['name']} — {sent:,} sent, {replied} replies "
                f"({_pct(replied, sent)})",
        title=outcome["name"],
        blocks=blocks,
        footer=[Note("Reply “pause” or “stop” to control this campaign.")],
    )


def campaign_paused(
    *,
    campaign_id: int,
    name: str,
    reason: str,
    bounced: int,
    contacted: int,
    window_days: int,
    check: str = "",
    hourly: tuple[int, int] | None = None,
    clears_at: str = "",
    auto_resume: bool = False,
) -> Message:
    """A campaign that stopped itself.

    The most consequential message this application sends, and until now the only
    one that arrived uncomposed: the event-alert bridge could pass a kind and a
    string and nothing else, so the subject was the first line of the body cut at
    ninety characters - *"…over the last 7 days (10/159) - above the 5"* - and
    there was no HTML part at all.

    The subject carries the rate, because on a phone that is the number that
    decides whether this is read now or after lunch. ``reason`` is kept verbatim
    in the ``Status`` block rather than reworded: it names which of the three
    checks fired, and rewriting it here would be a second account of the same
    decision.

    ``check`` decides which figures are shown. Always reporting the week read
    calm at exactly the wrong moment: an hourly spike on a campaign whose weekly
    rate is fine produced *"paused - 2.0% bounce over 7 days"* above a reason
    saying 25% in the last hour - accurate in every part, and reassuring in the
    two places that are read first.

    ``clears_at`` answers the question the alert provokes and could not
    previously answer. It is a moment rather than a date because the window is a
    rolling seven days: the block lifts partway through a day, and can close
    again the same morning as clean sends age out.
    """
    spike = check == "hourly" and hourly is not None
    window = "the last hour" if spike else (
        f"{window_days} days" if window_days != 1 else "day"
    )
    shown_bounced, shown_contacted = (
        hourly if (spike and hourly is not None) else (bounced, contacted)
    )
    rate = _pct(shown_bounced, shown_contacted)

    blocks: list[Any] = [
        Lead(
            f"Campaign #{campaign_id} paused itself. Nothing more will be sent "
            "from it until it starts again."
        ),
        Figures([
            (rate, f"bounced, {window}" if spike else f"bounced, last {window}", "bad"),
            (str(shown_bounced), "bounced", "bad"),
            (f"{shown_contacted:,}", "contacted", "plain"),
        ]),
        Status("bad", reason),
    ]
    # The week beside the hour, when the hour is what fired. One says what just
    # happened, the other says what the account is judged on, and a spike alert
    # that hides a healthy week reads far worse than it is.
    if spike and contacted:
        blocks.append(Note(
            f"Over the last {window_days} days it is {_pct(bounced, contacted)} "
            f"({bounced}/{contacted}), which is the rate the account is judged on."
        ))

    if clears_at:
        when = _short(clears_at)
        blocks.append(Status(
            "warn",
            f"On current numbers the bounce rate comes back under the line at {when}"
            + (", and it will start again on its own." if auto_resume
               else ". Resume it from the Campaigns screen from then."),
        ))

    return Message(
        subject=f"{name} paused — {rate} bounce rate over {window.replace('the ', '')}",
        title=f"{name} stopped itself",
        blocks=blocks,
        footer=[Note(
            "Resuming before then costs a delivery attempt and changes nothing: "
            "the guard is re-checked after every one, so it stops again "
            "immediately while the rate is still above the line."
        )],
    )


def command_refused(reason: str, *, known: list[str] | None = None) -> Message:
    """An answer, where there used to be silence.

    A refused command wrote an event nobody reads. On a channel whose whole
    point is that you are away from the screen, that is indistinguishable from
    the message never arriving.
    """
    blocks: list[Any] = [Status("warn", reason)]
    if known:
        blocks.append(Note("Campaigns I know: " + ", ".join(known[:12])))
    return Message(
        subject="I did not understand that",
        title="Not done",
        blocks=blocks,
        footer=[_command_block()],
    )


def command_applied(command: str, campaign_name: str, state: str) -> Message:
    return Message(
        subject=f"{campaign_name} {command}d",
        title=f"{campaign_name} — {command}d",
        blocks=[
            Status("ok", f"Done. The campaign is now {state}."),
            Note("Resuming stays in the console: starting mail going out again is "
                 "a decision worth being at a keyboard for."),
        ],
    )
