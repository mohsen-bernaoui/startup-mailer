"""Template rendering and seeding.

Templates live in the database so they can be edited without a redeploy; the
files under ``app/sending/templates/`` are the defaults that get seeded on first
boot.  Rendering is Jinja2 with autoescape off - these are plain-text emails, and
HTML escaping would mangle apostrophes in company names.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from jinja2 import BaseLoader, Environment, StrictUndefined
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Template
from app.extract.tlds import consumer_domains, consumer_names, suffixes2
from app.settings import Settings

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"

_env = Environment(loader=BaseLoader(), undefined=StrictUndefined, autoescape=False)

#: Seeded on first boot.  ``step`` 0 is the initial mail; 1 and 2 are follow-ups.
#: Two step-0 variants ship so the A/B comparison has something to compare.
DEFAULT_TEMPLATES = (
    ("en_initial", "a", 0),
    ("en_initial_b", "b", 0),
    ("en_followup1", "a", 1),
    ("en_followup2", "a", 2),
)


@dataclass(frozen=True, slots=True)
class RenderedEmail:
    subject: str
    body: str


#: Subdomains that are infrastructure, never the company name.
_INFRA_LABELS = frozenset(
    {"www", "mail", "smtp", "webmail", "mx", "email", "e", "m", "imap", "pop", "post", "srv"}
)

#: Acronyms that read badly title-cased; kept upper.
_MAX_ACRONYM = 3


def company_from_domain(domain: str) -> str:
    """The company's name from its domain, or ``""`` when the domain does not
    carry one.

    Taking the first label - the previous behaviour - produced "Planet", "Gmail",
    "Gnet" and "Www" for 22% of this corpus, i.e. it named the mailbox provider
    or a subdomain rather than the company. That is the single clearest tell of a
    mass mailing, in the one sentence meant to prove the message is not one.

    An empty string is a deliberate answer, not a failure: the templates fall
    back to wording with no company name at all, which reads far better than a
    confidently wrong one.
    """
    domain = domain.strip().lower().strip(".")
    if not domain or "." not in domain:
        return ""
    if domain in consumer_domains():
        return ""

    labels = domain.split(".")

    # Drop the public suffix: "com.tn" and "co.uk" are two labels, most are one.
    if len(labels) >= 3 and ".".join(labels[-2:]) in suffixes2():
        labels = labels[:-2]
    else:
        labels = labels[:-1]

    while labels and labels[0] in _INFRA_LABELS:
        labels = labels[1:]
    if not labels:
        return ""

    name = re.sub(r"[-_]+", " ", labels[-1]).strip()
    if not name or name.isdigit():
        return ""
    if name.replace(" ", "") in consumer_names():
        return ""
    return " ".join(
        word.upper() if len(word) <= _MAX_ACRONYM and word.isalpha() else word.capitalize()
        for word in name.split()
    )


def render(template: Template, email: str, settings: Settings) -> RenderedEmail:
    """Render one message.

    ``company`` is empty for consumer and ISP domains; templates branch on it so
    the message simply omits the name rather than inventing one.
    """
    domain = email.split("@", 1)[1] if "@" in email else ""
    context = {
        "sender_name": settings.sender_name,
        "role": settings.target_role,
        "reply_to": settings.reply_to or settings.gmail_user,
        "email": email,
        "domain": domain,
        "company": company_from_domain(domain),
    }
    subject = _env.from_string(template.subject).render(**context).strip()
    body = _env.from_string(template.body).render(**context).strip() + "\n"
    # Conditionals leave ragged spacing behind; collapse it so the message never
    # arrives with a double space or a stranded blank line mid-sentence.
    body = re.sub(r"[ \t]+\n", "\n", re.sub(r"[ \t]{2,}", " ", body))
    return RenderedEmail(subject=subject, body=re.sub(r"\n{3,}", "\n\n", body))


#: The address a test render pretends to be writing to.  A real-looking company
#: domain, because the whole point is to see the message a company will see -
#: including the greeting built from the domain.
MOCK_EMAIL = "rh@groupe-acmetel.com.tn"

#: The second case worth seeing: a mailbox provider, where ``company`` is empty
#: and the templates must fall back to wording that names no company at all.
#: Roughly a fifth of this corpus is on such domains, so the fallback is not an
#: edge case - it is what a large minority of recipients actually receive.
MOCK_EMAIL_NO_COMPANY = "contact@gmail.com"


def content_hash(template: Template) -> str:
    """Fingerprint of the words that get sent.

    Approval is of specific text, not of a database row, so this covers exactly
    the two fields a reader judges.  ``name``, ``variant``, ``step`` and
    ``active`` are deliberately excluded: renaming a template or switching it off
    does not change a single character of what a recipient reads, and revoking
    approval for that would train you to click past the warning.
    """
    digest = hashlib.sha256()
    digest.update(template.subject.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(template.body.encode("utf-8"))
    return digest.hexdigest()


def is_approved(template: Template) -> bool:
    """True when this exact text was sent to you and then approved."""
    return bool(template.approved_at) and template.approved_hash == content_hash(template)


def approval_state(template: Template) -> str:
    """``approved`` | ``stale`` | ``tested`` | ``untested``, for the UI.

    ``stale`` is its own state rather than being folded into ``untested``:
    "you edited this after approving it" and "you have never seen this" call for
    different words, and collapsing them makes an edit look like a mistake.
    """
    if template.approved_at and template.approved_hash == content_hash(template):
        return "approved"
    if template.approved_at:
        return "stale"
    if template.test_sent_at:
        return "tested"
    return "untested"


def validate(template: Template, settings: Settings) -> str:
    """Render against a sample address; return the error, or ``""``.

    Rendering uses ``StrictUndefined``, so a template referring to a variable
    that does not exist raises at send time. Without this check an edit could
    wedge the worker on every tick.
    """
    # Both branches: a template can be valid with a company name and broken
    # without one.
    try:
        render(template, "rh@example-company.tn", settings)
        render(template, "someone@gmail.com", settings)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return ""


def seed_defaults(session: Session) -> int:
    """Install the bundled templates on a fresh database.

    A **bootstrap**, not a repair. This used to seed by name on every boot, which
    meant a template you deleted came back the next time the container restarted:
    the delete appeared to work and then silently undid itself.

    The trade-off is deliberate and worth stating. A template added to
    ``DEFAULT_TEMPLATES`` in a future version will not appear in an existing
    install, because the table is no longer empty. Write it by hand, or empty the
    table to re-bootstrap. That is a smaller surprise than a resurrected message.
    """
    if session.execute(select(func.count(Template.id))).scalar_one():
        return 0

    added = 0
    for name, variant, step in DEFAULT_TEMPLATES:
        existing = session.execute(
            select(Template).where(Template.name == name)
        ).scalars().first()
        if existing is not None:
            continue
        subject_file = TEMPLATE_DIR / f"{name}.subject.txt.j2"
        body_file = TEMPLATE_DIR / f"{name}.body.txt.j2"
        if not (subject_file.exists() and body_file.exists()):
            continue
        session.add(
            Template(
                name=name,
                variant=variant,
                step=step,
                subject=subject_file.read_text(encoding="utf-8").strip(),
                body=body_file.read_text(encoding="utf-8"),
                active=True,
            )
        )
        added += 1
    session.flush()
    return added


#: The order that decides which template wins when several sit at the same step.
#:
#: Arbitrary would be worse than any particular choice: ``templates_in_play``
#: uses this to pick the template the *approval gate* checks, and the worker uses
#: it to pick the one it *sends*. Unordered, those two could disagree, and the
#: gate would approve one message while a different one went out - precisely the
#: failure the gate exists to prevent. It never mattered while one template
#: existed per step; being able to create them is what makes it matter.
FOLLOWUP_ORDER = (Template.variant, Template.id)


def followup_template(session: Session, step: int) -> Template | None:
    """The template a follow-up at ``step`` will use, chosen deterministically."""
    return (
        session.execute(
            select(Template)
            .where(Template.step == step, Template.active.is_(True))
            .order_by(*FOLLOWUP_ORDER)
        )
        .scalars()
        .first()
    )
