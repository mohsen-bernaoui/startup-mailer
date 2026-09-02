"""IANA TLD list and two-label public suffixes.

The repair rule in :mod:`app.extract.repair` is only as good as this data: it
decides where a real domain ends and glued-on junk begins.  The list is vendored
so builds and tests work offline; the Dockerfile refreshes it at build time.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

VENDOR_DIR = Path(__file__).resolve().parent.parent / "vendor"

TLDS_FILE = VENDOR_DIR / "tlds.txt"
SUFFIXES2_FILE = VENDOR_DIR / "suffixes2.txt"
JUNK_WORDS_FILE = VENDOR_DIR / "junk_words.txt"
HEADINGS_FILE = VENDOR_DIR / "headings.txt"
CONSUMER_DOMAINS_FILE = VENDOR_DIR / "consumer_domains.txt"


def _load_lines(path: Path) -> frozenset[str]:
    if not path.exists():  # pragma: no cover - packaging guard
        raise FileNotFoundError(f"vendored data file missing: {path}")
    out: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip().lower()
        if line and not line.startswith("#"):
            out.add(line)
    return frozenset(out)


@lru_cache(maxsize=1)
def tlds() -> frozenset[str]:
    """Every IANA top-level domain, lowercase, punycode entries excluded."""
    return _load_lines(TLDS_FILE)


@lru_cache(maxsize=1)
def suffixes2() -> frozenset[str]:
    """Two-label public suffixes such as ``com.tn`` or ``co.uk``."""
    return _load_lines(SUFFIXES2_FILE)


@lru_cache(maxsize=1)
def junk_words() -> frozenset[str]:
    """Garbled fragments that invalidate an address wherever they appear in it."""
    return _load_lines(JUNK_WORDS_FILE)


@lru_cache(maxsize=1)
def headings() -> frozenset[str]:
    """Scraped column headings, matched only against a domain's trailing junk."""
    return _load_lines(HEADINGS_FILE)


@lru_cache(maxsize=1)
def consumer_domains() -> frozenset[str]:
    """Full mailbox-provider domains, matched exactly."""
    return frozenset(e for e in _load_lines(CONSUMER_DOMAINS_FILE) if "." in e)


@lru_cache(maxsize=1)
def consumer_names() -> frozenset[str]:
    """Provider brand names, matched against a domain's registrable label.

    The corpus is full of scraped variants - ``gmail.co``, ``orange.tn``,
    ``sampleisp.net`` - that an exact-domain list will never cover.
    """
    return frozenset(e for e in _load_lines(CONSUMER_DOMAINS_FILE) if "." not in e)


def is_tld(label: str) -> bool:
    return label.lower() in tlds()


def tld_prefixes(label: str) -> list[str]:
    """Every known TLD that is a prefix of ``label``, longest first.

    Longest-first ordering is load-bearing.  ``"comstages"`` must yield ``"com"``
    before ``"co"``; taking the shortest match instead turns
    ``samplesys.comstages`` into ``samplesys.co`` rather than ``samplesys.com``.
    """
    label = label.lower()
    known = tlds()
    return [label[:n] for n in range(len(label), 1, -1) if label[:n] in known]


def longest_tld_prefix(label: str) -> str | None:
    found = tld_prefixes(label)
    return found[0] if found else None
