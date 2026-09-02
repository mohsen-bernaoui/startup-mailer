"""Find address candidates in raw source text and resolve them to addresses.

Extraction is two-phase on purpose.  Phase one pulls raw strings out of every
file; phase two resolves them, and needs the set of domains the whole corpus
produced in order to run the local-part repair (see :mod:`app.extract.repair`).
Callers that only have one blob of text can use :func:`find_candidates`, which
does both with no cross-file evidence.
"""

from __future__ import annotations

import re

from app.extract.candidate import Candidate, Quality
from app.extract.repair import repair_domain, repair_local, strip_leading_noise
from app.extract.validate import invalid_reason

#: Deliberately permissive: it captures the glued mess so the repair rules can
#: trim it.  A stricter pattern would silently drop repairable addresses, which
#: is how the original script lost data.
_CANDIDATE_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._%+\-]*@[A-Za-z0-9][A-Za-z0-9.\-]*",
)

_LOCAL_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789._+-")
_DOMAIN_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789.-")

#: Unicode variants of "@" and separators that survive PDF extraction.
_NORMALISE = {
    "＠": "@",  # fullwidth commercial at
    "@": "@",
    "․": ".",  # one dot leader
    "．": ".",  # fullwidth full stop
    " ": " ",  # non-breaking space
    "​": " ",  # zero-width space
    "‐": "-",
    "‑": "-",
    "–": "-",
    "—": "-",
}


def normalise(text: str) -> str:
    """Fold the unicode variants PDFs emit and drop ``mailto:`` prefixes."""
    for bad, good in _NORMALISE.items():
        text = text.replace(bad, good)
    return re.sub(r"(?i)\bmailto:\s*", " ", text)


def find_raw_candidates(text: str) -> set[str]:
    """Every plausible address-shaped run in ``text``, unrepaired.

    Two strategies, kept from the original script because they catch different
    damage.  The regex handles ordinary text; the ``@``-anchored walk handles
    runs where the character immediately before the local part is one the regex
    would not start on.
    """
    if not text:
        return set()

    # Normalise before the cheap "@" guard: a fullwidth "＠" is still an address
    # and would be dropped by an ASCII-only test.
    text = normalise(text)
    if "@" not in text:
        return set()

    found: set[str] = set(_CANDIDATE_RE.findall(text))

    lowered = text.lower()
    for pos, char in enumerate(lowered):
        if char != "@":
            continue
        start = pos
        while start > 0 and lowered[start - 1] in _LOCAL_CHARS:
            start -= 1
        end = pos
        limit = len(lowered) - 1
        while end < limit and lowered[end + 1] in _DOMAIN_CHARS:
            end += 1
        if end > pos and start < pos:
            found.add(text[start : end + 1])

    return {c for c in found if "@" in c}


def resolve_candidate(
    raw: str, known_domains: frozenset[str] | set[str] = frozenset()
) -> Candidate:
    """Turn one raw run into a :class:`Candidate`, repairing what can be repaired.

    Repairs are applied in order of how much we trust them.

    The evidence-backed ones - the domain rule, which only acts on a domain that
    provably does not end in a TLD, and the local rule, which needs a corpus
    domain welded to the front - run unconditionally.  The heuristic one,
    stripping a leading number, runs *only* if the address is still invalid
    afterwards.  That ordering is what stops ``2m.samplemetal@gmail.com`` becoming
    ``m.metalworks@gmail.com``: the address was never broken, so nothing guesses
    at it.
    """
    cleaned = raw.strip().strip(".,;:<>()[]\"'").lower()
    if cleaned.count("@") != 1:
        return Candidate(raw, cleaned, Quality.SUSPECT, reason="at-count")

    local, domain = cleaned.split("@", 1)
    rules: list[str] = []

    local, rule = repair_local(local, known_domains)
    if rule:
        rules.append(rule)

    repair = repair_domain(domain, known_domains)
    if not repair.ok:
        return Candidate(raw, cleaned, Quality.SUSPECT, reason=repair.reason)
    if repair.changed:
        rules.append(f"domain-junk:{repair.junk}")

    email = f"{local}@{repair.domain}"
    reason = invalid_reason(email)

    if reason is not None:
        # Only now is guessing warranted: the address is broken as it stands.
        stripped, rule = strip_leading_noise(local)
        if rule:
            retry = f"{stripped}@{repair.domain}"
            if invalid_reason(retry) is None:
                local, email, reason = stripped, retry, None
                rules.append(rule)

    if reason is not None:
        return Candidate(raw, email, Quality.SUSPECT, rule="|".join(rules), reason=reason)
    if not repair.verified:
        return Candidate(
            raw, email, Quality.SUSPECT, rule="|".join(rules), reason="unverified-domain-repair"
        )

    quality = Quality.CLEAN if email == cleaned else Quality.REPAIRED
    return Candidate(raw, email, quality, rule="|".join(rules))


def find_candidates(
    text: str, known_domains: frozenset[str] | set[str] = frozenset()
) -> list[Candidate]:
    """Convenience wrapper: raw scan plus resolution over a single blob of text."""
    return [resolve_candidate(raw, known_domains) for raw in sorted(find_raw_candidates(text))]


def learn_domains(candidates: list[Candidate]) -> frozenset[str]:
    """Domains confident enough to use as evidence for local-part repair."""
    return frozenset(c.domain for c in candidates if c.quality is Quality.CLEAN and c.domain)
