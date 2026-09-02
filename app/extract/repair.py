"""Undo the damage PDF text extraction does to email addresses.

Scraped PDF tables have no separator between cells, so ``pypdf`` returns runs
like ``admi.mpt@sampleisp.tncomposants`` where the real address is
``admi.mpt@sampleisp.tn`` and ``composants`` is the next column's heading.  The same
gluing happens on the left: ``sampleaccel.comconact@sampleaccel.com`` is the tail of
one record welded onto the head of the next.

Two rules, deliberately asymmetric in how aggressive they are:

* the **domain** rule is confident, because a domain has to end in a real TLD and
  anything after that TLD is provably not part of it;
* the **local part** rule is timid, because a local part has no such anchor.  It
  only fires with corroborating evidence from elsewhere in the corpus.

That asymmetry is not fastidiousness.  A naive local-part rule that trims at any
``.<tld>`` boundary mangles 585 perfectly good addresses in this corpus -
``john.smith@samplecosmetics.com`` becomes ``ith@samplecosmetics.com``, because ``.re``
is a TLD.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.extract.tlds import headings, suffixes2, tld_prefixes, tlds


@dataclass(frozen=True, slots=True)
class DomainRepair:
    """Outcome of trimming a domain.  ``domain`` is empty when unresolvable.

    ``verified`` says whether we have a reason to believe this particular cut,
    beyond it being syntactically possible: the result is a domain the corpus
    produced cleanly elsewhere, or what we removed is a known junk word.  An
    unverified cut is still returned - it is our best reading - but the caller
    routes it to triage instead of the send queue.
    """

    domain: str
    junk: str = ""
    reason: str = ""
    verified: bool = True

    @property
    def ok(self) -> bool:
        return bool(self.domain)

    @property
    def changed(self) -> bool:
        return bool(self.junk)


def repair_domain(
    domain: str, known_domains: frozenset[str] | set[str] = frozenset()
) -> DomainRepair:
    """Find where the real domain ends and glued text begins.

    The first question is whether anything is wrong at all: a domain whose last
    label is a real TLD is intact, full stop.  That check has to come first,
    because ``jouy.inra.fr`` contains ``in`` (India) at the head of its middle
    label, and a rule that looks for cut points before checking for intactness
    happily truncates it to ``jouy.in``.

    Only once the domain is known to be damaged do we look for the boundary.
    Every possible cut is enumerated and then ranked, preferring one that
    reproduces a domain the corpus produced cleanly elsewhere - the same
    evidence-first principle as :func:`repair_local`.  ``gmail.comreda.maaroufi``
    has two plausible cuts, ``gmail.com`` and ``gmail.comreda.ma``; the first
    wins because ``gmail.com`` is a domain we have actually seen.
    """
    domain = domain.strip().strip(".").lower()
    if not domain:
        return DomainRepair("", reason="empty-domain")

    labels = domain.split(".")
    if len(labels) < 2:
        return DomainRepair("", reason="no-dot-in-domain")

    if labels[-1] in tlds():
        return DomainRepair(domain)

    candidates = _cut_candidates(labels)
    if not candidates:
        return DomainRepair("", reason="unknown-tld")

    # Checked before anything else, because a swallowed TLD is indistinguishable
    # from a tidy repair by shape alone: "sampleconsult.industrie" splits neatly into
    # "consilium.in" + "dustrie", and India being a real TLD makes that look
    # clean when the address is in fact gone.
    if any(_heading_verdict(c.junk) == _SWALLOWED for c in candidates):
        return DomainRepair("", reason="domain-swallowed-by-heading")

    for candidate in candidates:
        if candidate.domain in known_domains:
            return candidate

    for candidate in candidates:
        # The removed text being a whole column heading is itself evidence that
        # the cut landed in the right place.
        if _heading_verdict(candidate.junk) == _VERIFIED:
            return candidate

    # No corroboration at all.  Take the cut that changes the least - the one
    # furthest to the right - and mark it unverified so it goes to triage.
    return DomainRepair(
        candidates[-1].domain, junk=candidates[-1].junk, reason="unverified", verified=False
    )


_VERIFIED = "verified"
_SWALLOWED = "swallowed"

#: Below this length a fragment is too generic to attribute to a heading.
_MIN_FRAGMENT = 3


def _heading_verdict(junk: str) -> str | None:
    """Classify trailing junk against the known column headings.

    A *whole* heading means the domain survived and we trimmed correctly
    (``sampleisp.tn`` + ``Composants``).  A *tail* of a heading means the heading
    started earlier, inside what we kept as the TLD, so the domain was truncated
    in the source and nothing can be recovered (``gnet.t`` + ``Commerce`` was
    read as ``gnet.tc`` + ``ommerce``).
    """
    fragment = junk.replace(".", "")
    if not fragment:
        return None
    known = headings()
    if any(fragment == heading or fragment.startswith(heading) for heading in known):
        return _VERIFIED
    if len(fragment) >= _MIN_FRAGMENT and any(
        len(fragment) < len(heading) and heading.endswith(fragment) for heading in known
    ):
        return _SWALLOWED
    return None


def _cut_candidates(labels: list[str]) -> list[DomainRepair]:
    """Every place this damaged domain could plausibly end, leftmost first."""
    known = tlds()
    two_label = suffixes2()
    found: list[DomainRepair] = []

    for i in range(1, len(labels)):
        label = labels[i]

        if label in known:
            # A whole-label TLD in the middle only ends the domain if it forms a
            # two-label public suffix with what follows ("acmetel.com" + "tnsampletal"
            # -> "acmetel.com.tn").  Otherwise it is part of the name: brand gTLDs
            # like "google" and "yahoo" are real TLDs.
            extended = _extend_two_label(labels, i, two_label)
            if extended is not None:
                found.append(extended)
            continue

        prefix = next(iter(tld_prefixes(label)), None)
        if prefix is not None:
            junk = _join_junk(label[len(prefix) :], labels[i + 1 :])
            found.append(DomainRepair(".".join([*labels[:i], prefix]), junk=junk))

    return found


def _extend_two_label(labels: list[str], i: int, two_label: frozenset[str]) -> DomainRepair | None:
    """Continue across a two-label public suffix, or return ``None``.

    Every TLD prefix of the next label is tried, longest first, so ``tnt`` is
    considered before ``tn`` and rejected because ``com.tnt`` is not a public
    suffix while ``com.tn`` is.
    """
    if i + 1 >= len(labels):
        return None
    nxt = labels[i + 1]
    for tld2 in tld_prefixes(nxt):
        if f"{labels[i]}.{tld2}" in two_label:
            junk = _join_junk(nxt[len(tld2) :], labels[i + 2 :])
            return DomainRepair(".".join([*labels[: i + 1], tld2]), junk=junk)
    return None


def _join_junk(tail: str, rest: list[str]) -> str:
    parts = [p for p in [tail, *rest] if p]
    return ".".join(parts)


def repair_local(local: str, known_domains: frozenset[str] | set[str]) -> tuple[str, str]:
    """Strip a previous record's domain off the front of a local part.

    ``sample-edu.eusam.taylor`` -> ``sam.taylor``, but only because
    ``sample-edu.eu`` is a domain this corpus produced elsewhere.  Returns
    ``(local_part, rule)``; ``rule`` is empty when nothing changed.

    That corroboration requirement is the whole safety mechanism.  Trimming at
    any ``.<tld>`` boundary without it mangles 585 good addresses in this corpus
    - ``john.smith`` becomes ``kik``, because ``.re`` is a TLD - and a wrong
    trim here silently mails a stranger, which is worse than keeping an odd
    address.
    """
    local = local.strip().lower()
    if "." not in local or not known_domains:
        return local, ""

    # Walk the dots left to right; the earliest cut that names a domain we know
    # is the real boundary, since junk is appended after it.
    for dot in (i for i, ch in enumerate(local) if ch == "."):
        label = local[dot + 1 :]
        for tld in tld_prefixes(label):
            end = dot + 1 + len(tld)
            rest = local[end:]
            if not rest or not rest[0].isalpha():
                continue
            if local[:end] in known_domains:
                return rest, "glued-previous-domain"
    return local, ""


def strip_leading_noise(local: str) -> tuple[str, str]:
    """Remove a leading number or punctuation run welded onto a local part.

    Two sources of this in the corpus: phone numbers from the adjacent column
    (``+14180000000alex.martin``) and row numbers from numbered PDF tables
    (``0admin``, ``02ist``, ``595contact``).  Both are the same shape - digits
    then a name - so one rule handles them.

    The guard is what keeps this safe: the remainder must be at least three
    characters and start with a letter.  So ``3r@demoisp.tn`` is left alone rather
    than reduced to a one-character local part, and the result is reported as
    ``REPAIRED`` so it shows up in triage rather than passing silently.
    """
    original = local
    local = local.strip().lower()

    # Leading non-alphanumerics ("+", "-", ".") are never valid at the start.
    local = re.sub(r"^[^a-z0-9]+", "", local)

    trimmed = local.lstrip("0123456789")
    if trimmed != local and len(trimmed) >= 3 and trimmed[0].isalpha():
        local = trimmed

    return local, "leading-noise" if local != original else ""
