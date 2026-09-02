"""The unit of extraction: one address candidate and what we concluded about it."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Quality(StrEnum):
    """How much we trust an extracted address.

    ``CLEAN``    matched and validated with no edits.
    ``REPAIRED`` we removed glued-on junk; the result is structurally valid.
    ``SUSPECT``  we could not resolve it; kept for manual triage, never sent by
                 default.
    """

    CLEAN = "clean"
    REPAIRED = "repaired"
    SUSPECT = "suspect"


@dataclass(frozen=True, slots=True)
class Candidate:
    """An address found in source text.

    ``raw`` is exactly what appeared in the file, ``email`` is what we would send
    to.  For ``SUSPECT`` candidates ``email`` is the best guess and ``reason``
    says why it is not trusted.
    """

    raw: str
    email: str
    quality: Quality
    rule: str = ""
    reason: str = ""

    @property
    def local_part(self) -> str:
        return self.email.split("@", 1)[0] if "@" in self.email else ""

    @property
    def domain(self) -> str:
        return self.email.split("@", 1)[1] if "@" in self.email else ""

    @property
    def sendable(self) -> bool:
        return self.quality in (Quality.CLEAN, Quality.REPAIRED)
