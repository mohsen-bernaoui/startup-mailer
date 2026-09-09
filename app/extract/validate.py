"""Structural validation of an address.

Ported from the original ``Script.py`` ``is_valid_email``, whose rules were
sound; what changed is that the corpus-specific junk words moved out to
``app/vendor/junk_words.txt`` and TLD checking now uses the real IANA list
instead of "two or more letters".
"""

from __future__ import annotations

import re
from hashlib import sha256

from app.extract.tlds import junk_words, tlds

LOCAL_RE = re.compile(r"^[a-z0-9._+-]+$")
LABEL_RE = re.compile(r"^[a-z0-9-]+$")

MAX_LOCAL = 64
MAX_DOMAIN = 255
MAX_LABEL = 63

#: Digit runs this long are phone numbers or reference codes welded onto text.
LONG_DIGIT_RUN = re.compile(r"\d{8,}")
#: "12abc@..." - a number glued to the front of a name.
DIGITS_THEN_LETTERS = re.compile(r"^\d+[a-z]+@")
#: "+33..." / "-33..." - a phone number that swallowed the address.
LEADING_PHONE = re.compile(r"^[+\-]\d+")


def invalid_reason(email: str) -> str | None:
    """Return why ``email`` is unusable, or ``None`` if it is structurally fine."""
    if not email or len(email) < 5:  # shortest possible is a@b.co
        return "too-short"
    if email.count("@") != 1:
        return "at-count"

    local, domain = email.split("@")

    if not local:
        return "empty-local"
    if len(local) > MAX_LOCAL:
        return "local-too-long"
    if local.startswith(".") or local.endswith("."):
        return "local-dot-edge"
    if ".." in local:
        return "local-double-dot"
    if not LOCAL_RE.match(local):
        return "local-charset"
    if local.isdigit():
        return "local-all-digits"

    if not domain:
        return "empty-domain"
    if len(domain) > MAX_DOMAIN:
        return "domain-too-long"
    if "." not in domain:
        return "domain-no-dot"

    labels = domain.split(".")
    if len(labels) < 2:
        return "domain-too-few-labels"
    for label in labels:
        if not label:
            return "domain-empty-label"
        if len(label) > MAX_LABEL:
            return "domain-label-too-long"
        if not LABEL_RE.match(label):
            return "domain-label-charset"
        if label.startswith("-") or label.endswith("-"):
            return "domain-label-hyphen-edge"

    if labels[-1] not in tlds():
        return "unknown-tld"

    if LEADING_PHONE.match(email):
        return "leading-phone"
    if DIGITS_THEN_LETTERS.match(email):
        return "digits-then-letters"
    if LONG_DIGIT_RUN.search(email):
        return "long-digit-run"
    for word in junk_words():
        if word in email:
            return f"junk-word:{word}"

    return None


def is_valid(email: str) -> bool:
    return invalid_reason(email) is None


#: Characters of SHA-256 kept for a public identifier.
#:
#: Eight hex digits is four billion values. Against the 9,222 addresses in this
#: corpus the birthday probability of any collision is about one in a hundred
#: thousand, and it stays under a percent past a hundred thousand addresses -
#: comfortable for a list that is scraped by hand. Short enough to read down a
#: column, type from a phone, or quote in a message.
PUBLIC_ID_LENGTH = 8


def public_id(email: str) -> str:
    """A stable identifier for an address, derived from the address itself.

    ``Recipient.id`` is a sequence number: correct inside one database and
    meaningless outside it. Re-extract the corpus or restore from a backup and
    every row gets a different one, so "chase this company" written down last
    week points at somebody else today.

    This does not move. The same address produces the same identifier in any
    database, for ever, which is what makes it safe to put in an export, a note
    or a notification - and it names a company without carrying their address in
    a subject line.

    Lower-cased and trimmed first, because ``RH@Example.TN `` and
    ``rh@example.tn`` are one mailbox and an identifier that disagreed with that
    would be worse than no identifier at all.

    Deliberately not reversible. It identifies, it does not encode: anyone
    holding one can confirm an address they already have, and cannot recover one
    they do not.
    """
    return sha256(email.strip().lower().encode("utf-8")).hexdigest()[:PUBLIC_ID_LENGTH]
