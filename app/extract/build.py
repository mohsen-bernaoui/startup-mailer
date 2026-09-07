"""Walk the input corpus, extract addresses, and report per source file.

Two phases, because the local-part repair rule needs corpus-wide evidence: we
cannot decide whether ``sampleaccel.com`` glued onto the front of a local part is
junk until we know ``sampleaccel.com`` is a domain this corpus produced.

Phase 1 reads every file once and keeps the raw candidate strings.
Phase 2 resolves them all against the learned domain set.

Provenance is kept throughout - which file each address came from - because that
is what the campaign builder's file picker needs and what the original flat
``{"emails": [...]}`` output could not answer.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from app.extract.candidate import Candidate, Quality
from app.extract.matcher import find_raw_candidates, resolve_candidate
from app.extract.readers import UnsupportedFormat, read_file
from app.extract.readers.base import supported_extensions

#: Pseudo-sources for the two flat JSON files the old script produced.  Ingesting
#: them means nothing already collected is lost, even for input files that have
#: since been deleted.
LEGACY_PREFIX = "legacy:"


@dataclass(slots=True)
class SourceResult:
    """Everything extracted from one input file."""

    name: str
    sha256: str
    kind: str
    candidates: list[Candidate] = field(default_factory=list)
    duplicate_of: str | None = None

    def by_quality(self, quality: Quality) -> list[Candidate]:
        return [c for c in self.candidates if c.quality is quality]

    @property
    def counts(self) -> dict[str, int]:
        tally = Counter(c.quality.value for c in self.candidates)
        return {q.value: tally.get(q.value, 0) for q in Quality}

    def to_json(self) -> dict[str, object]:
        return {
            "sha256": self.sha256,
            "kind": self.kind,
            "duplicate_of": self.duplicate_of,
            "counts": self.counts,
            "clean": sorted(c.email for c in self.by_quality(Quality.CLEAN)),
            "repaired": [
                {"raw": c.raw, "fixed": c.email, "rule": c.rule}
                for c in sorted(self.by_quality(Quality.REPAIRED), key=lambda c: c.email)
            ],
            "suspect": [
                {"raw": c.raw, "guess": c.email, "reason": c.reason}
                for c in sorted(self.by_quality(Quality.SUSPECT), key=lambda c: c.raw)
            ],
        }


@dataclass(slots=True)
class ExtractionResult:
    sources: dict[str, SourceResult] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    generated_at: str = ""

    @property
    def all_candidates(self) -> list[Candidate]:
        return [c for source in self.sources.values() for c in source.candidates]

    @property
    def stats(self) -> dict[str, int]:
        tally = Counter(c.quality.value for c in self.all_candidates)
        unique = {c.email for c in self.all_candidates if c.sendable}
        return {
            "sources": len(self.sources),
            "errors": len(self.errors),
            "clean": tally.get(Quality.CLEAN.value, 0),
            "repaired": tally.get(Quality.REPAIRED.value, 0),
            "suspect": tally.get(Quality.SUSPECT.value, 0),
            "unique_sendable": len(unique),
        }

    def to_json(self) -> dict[str, object]:
        return {
            "generated_at": self.generated_at,
            "stats": self.stats,
            "errors": self.errors,
            "sources": {name: source.to_json() for name, source in sorted(self.sources.items())},
        }


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def raw_from_file(path: Path) -> set[str]:
    """Every address-shaped run in one file, unrepaired.

    Public because ``app.extract.manual`` reads an uploaded file the same way a
    corpus file is read - the alternative was a second walk that could drift
    from this one, and then two answers to "what is in this file?".
    """
    raw: set[str] = set()
    for chunk in read_file(path):
        raw |= find_raw_candidates(chunk)
    return raw


def _raw_from_legacy_json(path: Path) -> set[str]:
    """Read a flat ``{"emails": [...]}`` file (or a bare list) as raw candidates."""
    data = json.loads(path.read_text(encoding="utf-8"))
    values = data.get("emails", []) if isinstance(data, dict) else data
    return {str(v) for v in values if isinstance(v, str) and "@" in v}


def extract(
    input_dir: Path,
    legacy_files: Iterable[Path] = (),
) -> ExtractionResult:
    """Run both phases over ``input_dir`` plus any legacy JSON exports."""
    result = ExtractionResult(generated_at=datetime.now(UTC).isoformat(timespec="seconds"))
    supported = supported_extensions()

    # --- phase 1: read every file once, keep raw candidate strings ----------
    raw_by_source: dict[str, set[str]] = {}
    seen_hashes: dict[str, str] = {}

    for path in sorted(p for p in input_dir.iterdir() if p.is_file()):
        name = path.name
        if path.suffix.lower() not in supported:
            result.errors[name] = f"UnsupportedFormat: no reader for {path.suffix!r}"
            continue

        digest = sha256_of(path)
        source = SourceResult(name=name, sha256=digest, kind=path.suffix.lower().lstrip("."))

        if digest in seen_hashes:
            # Byte-identical duplicate: record it, but do not double count.
            source.duplicate_of = seen_hashes[digest]
            result.sources[name] = source
            continue
        seen_hashes[digest] = name

        try:
            raw_by_source[name] = raw_from_file(path)
        except UnsupportedFormat as exc:
            result.errors[name] = f"UnsupportedFormat: {exc}"
            continue
        except Exception as exc:
            result.errors[name] = f"{type(exc).__name__}: {exc}"
            continue
        result.sources[name] = source

    for path in legacy_files:
        if not path.exists():
            continue
        name = f"{LEGACY_PREFIX}{path.name}"
        try:
            raw_by_source[name] = _raw_from_legacy_json(path)
        except Exception as exc:
            result.errors[name] = f"{type(exc).__name__}: {exc}"
            continue
        result.sources[name] = SourceResult(name=name, sha256=sha256_of(path), kind="json")

    # --- phase 2: learn domains, then resolve with that evidence ------------
    every_raw = {raw for values in raw_by_source.values() for raw in values}
    first_pass = [resolve_candidate(raw) for raw in every_raw]
    known_domains = frozenset(
        c.domain for c in first_pass if c.quality is Quality.CLEAN and c.domain
    )

    for name, raws in raw_by_source.items():
        result.sources[name].candidates = [
            resolve_candidate(raw, known_domains) for raw in sorted(raws)
        ]

    return result


def write_report(result: ExtractionResult, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(result.to_json(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return destination


def format_report(result: ExtractionResult) -> str:
    """A human-readable summary, printed by the CLI after an extract run."""
    lines: list[str] = []
    width = max((len(n) for n in result.sources), default=10)
    for name, source in sorted(result.sources.items()):
        counts = source.counts
        note = f"  (duplicate of {source.duplicate_of})" if source.duplicate_of else ""
        lines.append(
            f"  {name:<{width}}  clean {counts['clean']:>5}"
            f"  repaired {counts['repaired']:>4}"
            f"  suspect {counts['suspect']:>4}{note}"
        )
    if result.errors:
        lines.append("")
        lines.append("  errors:")
        lines.extend(f"    {name}: {message}" for name, message in sorted(result.errors.items()))

    stats = result.stats
    lines.append("")
    lines.append(
        f"  {stats['sources']} sources, {stats['errors']} errors | "
        f"clean {stats['clean']}, repaired {stats['repaired']}, suspect {stats['suspect']} | "
        f"{stats['unique_sendable']} unique sendable addresses"
    )
    return "\n".join(lines)
