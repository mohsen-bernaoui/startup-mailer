"""Shared IMAP access to the Gmail mailbox."""

from __future__ import annotations

import contextlib
import email
import imaplib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr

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


@contextmanager
def mailbox(settings: Settings, folder: str = "INBOX") -> Iterator[imaplib.IMAP4_SSL]:
    """Connect, select ``folder``, and always log out."""
    if not (settings.gmail_user and settings.gmail_app_password):
        raise ImapError("IMAP needs GMAIL_USER and GMAIL_APP_PASSWORD")
    try:
        connection = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, timeout=60)
    except OSError as exc:
        raise ImapError(f"cannot reach {settings.imap_host}: {exc}") from exc
    try:
        connection.login(settings.gmail_user, settings.gmail_app_password)
        connection.select(folder)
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


def body_text(message: Message, limit: int = 20000) -> str:
    """Flatten a message to searchable text, attachments excluded.

    The ``message/delivery-status`` case is the one that matters and the one that
    was missing.  That part holds the machine-readable verdict of a bounce -
    ``Status: 5.1.1``, ``Final-Recipient:`` - but it is a container whose
    sub-parts carry everything in *headers* with empty bodies, so
    ``get_payload(decode=True)`` returns nothing for all of them.  Reading it as
    a body silently produced a bounce report with no status and no recipient,
    leaving the parser to guess from prose.  Its headers are rendered explicitly.
    """
    chunks: list[str] = []

    def total() -> int:
        return sum(len(c) for c in chunks)

    for part in message.walk():
        if part.get_content_type() == "message/delivery-status":
            for block in part.get_payload():
                if isinstance(block, Message):
                    chunks.append("\n".join(f"{key}: {value}" for key, value in block.items()))
            if total() > limit:
                break
            continue

        if part.get_content_maintype() == "multipart":
            continue
        if part.get_filename():
            continue
        if part.get_content_type() not in ("text/plain", "text/html"):
            continue

        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            chunks.append(payload.decode("utf-8", errors="replace"))
        elif isinstance(payload, str):
            chunks.append(payload)
        if total() > limit:
            break

    return "\n".join(chunks)[:limit]
