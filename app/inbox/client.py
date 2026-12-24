"""Shared IMAP access to the Gmail mailbox."""

from __future__ import annotations

import contextlib
import email
import imaplib
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr
from html.parser import HTMLParser

from app.logging import get_logger
from app.settings import NOTIFICATION_HEADER, Settings

log = get_logger(__name__)

#: IMAP's SEARCH only has day granularity, so scans always re-read a little
#: history.  Both scanners are idempotent, so overlap is harmless.
LOOKBACK_DAYS = 7


class ImapError(RuntimeError):
    pass


#: Last resort if the server does not advertise a special-use folder.  English
#: only, and that is the point: guessing localised names is what this exists to
#: avoid.
_SENT_FALLBACKS = ("[Gmail]/Sent Mail", "Sent")


def sent_folder(connection: imaplib.IMAP4_SSL) -> str:
    """The name of the Sent folder, asked for rather than assumed.

    ``"[Gmail]/Sent Mail"`` is what an English account calls it; a French one
    says ``"[Gmail]/Messages envoyés"`` and a German one something else again.
    Hardcoding the English name works until it silently does not, and a
    reconciliation that reads an empty folder reports "nothing was lost" - the
    most dangerous possible wrong answer.

    RFC 6154 has the server tell us instead: the folder flagged ``\\Sent``.
    """
    status, data = connection.list()
    if status == "OK":
        for raw in data or []:
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            if "\\Sent" not in line:
                continue
            # `(\HasNoChildren \Sent) "/" "[Gmail]/Sent Mail"` - the name is the
            # last quoted field, and it is quoted precisely because it can
            # contain spaces and non-ASCII.
            if '"' in line:
                return line.rsplit('"', 2)[-2]
            return line.rsplit(" ", 1)[-1]

    for candidate in _SENT_FALLBACKS:
        status, _ = connection.select(f'"{candidate}"', readonly=True)
        if status == "OK":
            log.warning("imap.sent_folder_guessed", folder=candidate)
            return candidate
    raise ImapError(
        "cannot find the Sent folder: the server advertises no \\Sent mailbox "
        "and none of the usual names exist"
    )


#: Connect attempts before a scan gives up, and the pause between them.
#:
#: The container's DNS went away for fifty-three seconds and took three scans
#: down with it - and the alert about it, since that goes out over SMTP, which
#: needed the same DNS. One retry would have made the whole episode invisible.
#:
#: The retry is around the *connect* only. Re-running a session that had already
#: started reading would re-walk messages, and the mail-command scanner acts on
#: what it reads.
CONNECT_ATTEMPTS = 3
CONNECT_BACKOFF_SECONDS = 2.0


def _connect(settings: Settings) -> imaplib.IMAP4_SSL:
    last: OSError | None = None
    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        try:
            return imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, timeout=60)
        except OSError as exc:
            last = exc
            if attempt < CONNECT_ATTEMPTS:
                log.warning(
                    "imap.connect_retry",
                    host=settings.imap_host,
                    attempt=attempt,
                    error=str(exc),
                )
                time.sleep(CONNECT_BACKOFF_SECONDS * attempt)
    raise ImapError(
        f"cannot reach {settings.imap_host} after {CONNECT_ATTEMPTS} attempts: {last}"
    ) from last


@contextmanager
def mailbox(settings: Settings, folder: str = "INBOX") -> Iterator[imaplib.IMAP4_SSL]:
    """Connect, select ``folder``, and always log out."""
    if not (settings.gmail_user and settings.gmail_app_password):
        raise ImapError("IMAP needs GMAIL_USER and GMAIL_APP_PASSWORD")
    connection = _connect(settings)
    try:
        connection.login(settings.gmail_user, settings.gmail_app_password)
        # Read-only: scanning must not mark the owner's mail as read, or a reply
        # from a company looks already dealt with in Gmail.
        connection.select(folder, readonly=True)
        yield connection
    except imaplib.IMAP4.error as exc:
        raise ImapError(f"IMAP error: {exc}") from exc
    finally:
        with contextlib.suppress(imaplib.IMAP4.error, OSError):
            connection.logout()


def search_since(
    connection: imaplib.IMAP4_SSL, criteria: str, days: int = LOOKBACK_DAYS
) -> list[bytes]:
    since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
    status, data = connection.search(None, f'(SINCE "{since}" {criteria})')
    if status != "OK" or not data or not data[0]:
        return []
    ids: list[bytes] = data[0].split()
    return ids


def fetch(connection: imaplib.IMAP4_SSL, uid: bytes) -> Message | None:
    status, data = connection.fetch(uid.decode("ascii"), "(RFC822)")
    if status != "OK" or not data:
        return None
    for part in data:
        if isinstance(part, tuple) and part[1]:
            return email.message_from_bytes(part[1])
    return None


def is_own_mail(message: Message, settings: Settings) -> bool:
    """True for mail this application sent to itself.

    The ``email`` notification backend delivers into the very mailbox these
    scanners read, so our own alerts would otherwise be walked, parsed and
    counted on every scan.  The dangerous case - a notification being mistaken
    for a reply - is already prevented by the join against a ``SENT`` row, but
    relying on that is relying on an accident: it holds only for as long as you
    never mail yourself as a recipient.  The header makes it explicit, and the
    sender check covers anything sent before this existed.
    """
    if message.get(NOTIFICATION_HEADER):
        return True
    sender = parseaddr(message.get("From", ""))[1].strip().lower()
    if not sender:
        return False
    own = {a.strip().lower() for a in (settings.gmail_user, settings.reply_to) if a.strip()}
    return sender in own


#: The receiving server whose verdict we trust.  A sender can put whatever it
#: likes in an `Authentication-Results` header; only the one our own MX added
#: means anything, and reading the wrong one is the usual way this check is got
#: wrong.
_OUR_AUTHSERV = "mx.google.com"
_AUTH_FAILURES = ("=fail", "=softfail", "=permerror", "=temperror")


def spoofing_suspected(message: Message) -> str:
    """Why this message looks forged, or ``""``.

    Mail commands are authenticated by three independent things: the message
    never came from outside, the ``From`` is ours, and the ``In-Reply-To`` names
    a random token. This is the first of them.

    The rule is *reject on a recorded failure*, not *require a pass*, and that is
    an empirical decision rather than a preference. Gmail adds **no**
    authentication headers at all to mail you send from your own account to
    yourself - not ``Authentication-Results``, not ``Received-SPF``. Requiring a
    pass would refuse every genuine command.

    Absence is itself the evidence: a message injected from outside cannot avoid
    being stamped, because it arrives through Google's MX and is authenticated on
    the way in. So a bare message never came from outside, and a stamped one is
    judged on what the stamp says.
    """
    for raw in message.get_all("Authentication-Results") or []:
        header = str(raw)
        # Only our own server's verdict. A forged header naming someone else's
        # authserv-id is just text the sender wrote.
        if _OUR_AUTHSERV not in header.split(";")[0]:
            continue
        lowered = header.lower().replace(" ", "")
        for failure in _AUTH_FAILURES:
            for mechanism in ("spf", "dkim", "dmarc"):
                if f"{mechanism}{failure}" in lowered:
                    return f"{mechanism}{failure.replace('=', ' ')} at {_OUR_AUTHSERV}"
    return ""


def subject_of(message: Message) -> str:
    """The Subject header as text a person - or a regex - can read.

    Mail headers carry non-ASCII in RFC 2047 encoded words, so a French subject
    arrives as `=?Windows-1252?Q?R=E9ponse_automatique...`. Read raw, every
    accented subject in this corpus is invisible: the reply classifier searches
    the subject and matched none of them, and an out-of-office was only ever
    caught because it also carried an `Auto-Submitted` header. The stored
    subject was unreadable for the same reason.

    Decoding cannot be allowed to fail. A malformed encoded word is a reason to
    fall back to the raw header, not to abandon a message that may be a reply.
    """
    raw = message.get("Subject")
    if not raw:
        return ""
    try:
        return str(make_header(decode_header(str(raw)))).strip()
    except (UnicodeDecodeError, LookupError, ValueError):
        return str(raw).strip()


class _TextExtractor(HTMLParser):
    """Markup in, readable text out.

    ``convert_charrefs`` is left on, which is what turns ``l&#39;ensemble`` back
    into ``l'ensemble`` - and an apostrophe the matchers cannot see is an
    apostrophe that stops them matching.
    """

    #: Content that is not the message.  A stylesheet inlined into the body is
    #: several kilobytes of words that are not words.
    _SILENT = frozenset({"script", "style", "head", "title"})
    #: Tags that end a line of prose.  Without these the whole message collapses
    #: into one line and every sentence runs into the next.
    _BREAKS = frozenset({
        "br", "p", "div", "tr", "li", "td", "table", "blockquote",
        "h1", "h2", "h3", "h4", "h5", "h6",
    })

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._silent = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in self._SILENT:
            self._silent += 1
        elif tag in self._BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SILENT:
            self._silent = max(0, self._silent - 1)
        elif tag in self._BREAKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._silent:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    """The words out of an HTML body, or the markup back if it will not parse.

    Falling back to the raw document matters more than the tidy result: a
    message that will not parse may still be a reply, and the matchers have
    always had to cope with markup anyway.
    """
    parser = _TextExtractor()
    try:
        parser.feed(markup)
        parser.close()
    # Broad on purpose: a parse failure must never cost a reply.
    except Exception as exc:
        log.warning("inbox.html_unreadable", error=str(exc))
        return markup

    lines = [
        # \xa0 is what `&nbsp;` becomes, and it is not a space to `\s` in every
        # position that matters.
        _RUNS_OF_SPACE.sub(" ", line).strip()
        for line in "".join(parser.parts).splitlines()
    ]
    kept: list[str] = []
    for line in lines:
        if line or (kept and kept[-1]):     # at most one blank line in a row
            kept.append(line)
    return "\n".join(kept).strip()


_RUNS_OF_SPACE = re.compile(r"[ \t\xa0]+")

#: Raw bytes read before the walk gives up.  Larger than the text budget because
#: markup is mostly not text: an eight-kilobyte HTML mail can be four hundred
#: characters of prose, and stopping at the text limit would cut it in half.
#: This exists only so a pathological message cannot be walked forever.
_RAW_CEILING = 8


def body_text(message: Message, limit: int = 20000) -> str:
    """Flatten a message to searchable text, attachments excluded.

    Plain text is preferred and HTML is converted when there is none. Both used
    to be concatenated raw, which is merely wasteful for a message carrying both
    - the plain part is there, so the matchers see it - and blinding for an
    HTML-only one, where every pattern met markup instead of prose. That is most
    corporate mail: 2,850 characters of ``<div style=…>`` around four hundred
    characters of French, with a refusal split in half by a ``<b>``.

    It is not only about classifying. ``d[ée]sabonn?(er|ez)`` cannot match across
    a tag either, and the templates promise that replying to stop works - a
    promise that quietly depended on the sender not using HTML.

    The ``message/delivery-status`` case is the one that matters for bounces.
    That part holds the machine-readable verdict - ``Status: 5.1.1``,
    ``Final-Recipient:`` - but it is a container whose sub-parts carry everything
    in *headers* with empty bodies, so ``get_payload(decode=True)`` returns
    nothing for all of them. Reading it as a body silently produced a bounce
    report with no status and no recipient, leaving the parser to guess from
    prose. Its headers are rendered explicitly, and kept whichever body wins.
    """
    status: list[str] = []
    plain: list[str] = []
    markup: list[str] = []
    read = 0

    for part in message.walk():
        if part.get_content_type() == "message/delivery-status":
            for block in part.get_payload():
                if isinstance(block, Message):
                    status.append("\n".join(f"{key}: {value}" for key, value in block.items()))
            read = sum(len(c) for c in (*status, *plain, *markup))
            if read > limit * _RAW_CEILING:
                break
            continue

        if part.get_content_maintype() == "multipart":
            continue
        if part.get_filename():
            continue
        content_type = part.get_content_type()
        if content_type not in ("text/plain", "text/html"):
            continue

        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            # The declared charset, not a guess: a French body sent as
            # Windows-1252 decodes to mojibake under UTF-8, and mojibake matches
            # none of the accented patterns. An unknown charset name falls back
            # rather than losing the message.
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
        elif isinstance(payload, str):
            text = payload
        else:
            continue

        (plain if content_type == "text/plain" else markup).append(text)
        read += len(text)
        if read > limit * _RAW_CEILING:
            break

    body = plain if plain else [html_to_text("\n".join(markup))] if markup else []
    return "\n".join([*status, *body])[:limit]
