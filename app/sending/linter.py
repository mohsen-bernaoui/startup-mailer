"""Score a message against what actually gets cold outreach answered.

This product measures everything about *sending* - rates, bounces, kinds,
windows - and nothing about the messages themselves, which is the one input the
owner fully controls. A campaign can be paced perfectly and still be ignored,
and until now nothing on any screen would say why.

The checks come from published cold-outreach research, and each carries the
figure it was chosen for so a score is arguable rather than a verdict handed
down. They are consistently counter-intuitive: shorter wins, plainer wins,
boring subject lines win, and the instinct to introduce yourself first is the
single most common mistake.

It scores and does not rewrite. Same rule as every other measurement here - show
the number, leave the decision. Nothing in this module reads or writes the
database, and nothing acts on the result: a low score has never stopped a send
and must not start.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Under this many words gets markedly more replies; over it, the message reads
#: as a pitch. Research puts the optimum at 25-75 words and reports 83% more
#: replies under 75.
BODY_WORDS_MAX = 75
BODY_WORDS_MIN = 25

#: Two-word subject lines get about 60% more opens than five-word ones, and
#: going from two to four words costs 17.5% of replies. Short and boring wins,
#: because it reads as internal mail rather than as a pitch.
SUBJECT_WORDS_MAX = 4

#: Third-to-fifth grade reading level is reported at 67% more replies. Above
#: about grade 8 a message reads as written for a document, not a person.
GRADE_MAX = 8.0

#: The reader's situation should dominate over the writer's. Not a hard rule -
#: an application is inherently about the applicant - but a message with no
#: "you" in it at all is a monologue.
MIN_YOU_RATIO = 0.4

#: Openings that announce the sender before giving the reader a reason to care.
#: The most-cited mistake in cold outreach, and both shipped templates open with
#: one.
_WEAK_OPENINGS = (
    "my name is",
    "i am writing",
    "i hope this",
    "i wanted to reach out",
    "allow me to introduce",
    "i am a ",
)

#: Words that read as sales or trip spam heuristics. Deliberately short: a long
#: list produces false alarms on ordinary prose, and a linter nobody trusts is a
#: linter nobody reads.
_SALESY = (
    "leverage", "synergy", "best-in-class", "cutting-edge", "world-class",
    "act now", "limited time", "guarantee", "risk-free", "100% free",
)

_WORD_RE = re.compile(r"[A-Za-zÀ-ɏ']+")
_SENTENCE_RE = re.compile(r"[.!?]+")
_VOWELS = "aeiouyàâäéèêëîïôöùûüy"

#: A salutation is not the opening. Every real message begins "Hello," and the
#: line that matters is the one after it - testing the literal first characters
#: found nothing on the very template this check exists to catch.
_GREETING_RE = re.compile(r"^(hello|hi|dear|bonjour|madame|monsieur|good\s+\w+)\b[^\n]*,?\s*$")

_YOURS = ("you", "your", "yours", "you're", "yourself")
_MINE = ("i", "me", "my", "mine", "myself", "we", "our", "us")


@dataclass(frozen=True, slots=True)
class Note:
    """One observation. ``ok`` is the difference between a fact and a problem."""

    check: str
    ok: bool
    detail: str


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text)


def _syllables(word: str) -> int:
    """Rough syllable count - vowel groups, with a silent trailing 'e'.

    Approximate on purpose. Flesch-Kincaid is itself an approximation, and a
    dictionary would add a dependency to sharpen a number whose job is to say
    "this reads long" rather than to be exact to a decimal.
    """
    lowered = word.lower()
    groups = 0
    previous_vowel = False
    for char in lowered:
        vowel = char in _VOWELS
        if vowel and not previous_vowel:
            groups += 1
        previous_vowel = vowel
    if lowered.endswith("e") and groups > 1:
        groups -= 1
    return max(1, groups)


def reading_grade(text: str) -> float:
    """Flesch-Kincaid grade level. 0.0 for anything too short to judge."""
    words = _words(text)
    sentences = [s for s in _SENTENCE_RE.split(text) if s.strip()]
    if len(words) < 10 or not sentences:
        return 0.0
    syllables = sum(_syllables(word) for word in words)
    return round(
        0.39 * (len(words) / len(sentences)) + 11.8 * (syllables / len(words)) - 15.59,
        1,
    )


def first_sentence(body: str) -> str:
    """The opening line that carries meaning, past any salutation.

    "Hello," is not an opening; the sentence after it is, and that is the one the
    reader decides on.
    """
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or _GREETING_RE.match(stripped.lower()):
            continue
        return stripped
    return ""


def _pronoun_balance(words: list[str]) -> tuple[int, int]:
    lowered = [word.lower() for word in words]
    return (
        sum(1 for word in lowered if word in _YOURS),
        sum(1 for word in lowered if word in _MINE),
    )


def score(
    subject: str, body: str, *, sender_name: str = "", step: int = 0
) -> dict[str, object]:
    """Grade one **rendered** message.

    Rendered, not the template source: ``{% if company %}`` is not four words,
    and a score taken off the source would count Jinja as prose and read the
    conditional branches twice.

    ``step`` decides whether a ``Re:`` is honest. On an initial message it is a
    forgery; on a follow-up it is the truth, because follow-ups carry
    ``In-Reply-To`` and thread onto the message they continue. Without this the
    linter would flag the very subject line that was just made accurate.
    """
    words = _words(body)
    subject_words = _words(subject)
    yours, mine = _pronoun_balance(words)
    grade = reading_grade(body)
    lowered_body = body.lower()
    opening = first_sentence(body).lower()
    lowered_subject = subject.lower()

    notes: list[Note] = [
        Note(
            "length",
            BODY_WORDS_MIN <= len(words) <= BODY_WORDS_MAX,
            f"{len(words)} words. Under {BODY_WORDS_MAX} is reported at 83% more "
            f"replies; under {BODY_WORDS_MIN} usually means nothing was said.",
        ),
        Note(
            "subject length",
            1 <= len(subject_words) <= SUBJECT_WORDS_MAX,
            f"{len(subject_words)} words. Two beats five by about 60% on opens, "
            "and short lowercase subjects read as internal mail rather than a pitch.",
        ),
        Note(
            "reading level",
            0 < grade <= GRADE_MAX,
            f"grade {grade or '—'}. Third to fifth grade is reported at 67% more "
            "replies - plainer, not simpler.",
        ),
        Note(
            "whose world",
            yours >= mine * MIN_YOU_RATIO,
            f"{yours} you/your against {mine} I/we. An application is about you, "
            "but a message with no 'you' in it is a monologue.",
        ),
        Note(
            "opening",
            not any(opening.startswith(bad) for bad in _WEAK_OPENINGS),
            "Opening with who you are is the most-cited mistake in cold outreach - "
            "the reader has no reason to care yet.",
        ),
        Note(
            "plain language",
            not any(term in lowered_body for term in _SALESY),
            "No sales vocabulary or spam-trigger words.",
        ),
    ]

    if sender_name:
        notes.append(Note(
            "name in subject",
            sender_name.lower() not in lowered_subject,
            "Your own name in the subject reads as automation and is reported at "
            "12% fewer replies. Context beats identity there.",
        ))

    # The one item here about honesty rather than performance, and it is checked
    # because it used to be true of this product: the follow-ups said "Re:" while
    # carrying no threading headers at all, so the recipient got a new
    # conversation claiming to answer one that was not there.
    #
    # On a follow-up it is now accurate - `thread_of` supplies In-Reply-To and
    # the References chain - so only an initial message can fail this.
    claims_reply = lowered_subject.startswith(("re:", "fwd:", "fw:"))
    notes.append(Note(
        "honest subject",
        not claims_reply or step > 0,
        "A subject beginning \"Re:\" claims to answer something. True on a "
        "follow-up, which threads onto the message it continues; a forgery on a "
        "first message, and one filters read.",
    ))

    passed = sum(1 for note in notes if note.ok)
    return {
        "score": round(passed / len(notes), 4),
        "passed": passed,
        "total": len(notes),
        "words": len(words),
        "subject_words": len(subject_words),
        "grade": grade,
        "you": yours,
        "me": mine,
        "notes": [
            {"check": note.check, "ok": note.ok, "detail": note.detail} for note in notes
        ],
    }
