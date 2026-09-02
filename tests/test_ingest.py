"""Loading extraction results into the database.

The provenance test is the important one: an address that appears in three files
belongs to all three. Storing only the first meant "select everything in this
file" returned a subset - 88 of `STARTUPSTECH.pdf`'s 103 addresses - which
silently broke the feature the whole tool is built around.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from app.campaigns.selection import _ids_for_source
from app.db.models import Recipient, RecipientSource, RecipientStatus, Send, SendStatus, Source
from app.db.repositories import RecipientFilter, count_recipients, source_summary
from app.extract.build import ExtractionResult, SourceResult
from app.extract.candidate import Candidate, Quality
from app.extract.ingest import ingest


def result_with(**by_source: list[tuple[str, Quality]]) -> ExtractionResult:
    result = ExtractionResult(generated_at=datetime.now().isoformat())
    for name, entries in by_source.items():
        filename = name.replace("__", ".")
        source = SourceResult(name=filename, sha256=f"hash-{filename}", kind="pdf")
        source.candidates = [
            Candidate(raw=email, email=email, quality=quality) for email, quality in entries
        ]
        result.sources[filename] = source
    return result


class TestProvenance:
    def test_an_address_belongs_to_every_file_it_appears_in(self, app_db) -> None:  # type: ignore[no-untyped-def]
        shared = "rh@shared.tn"
        result = result_with(
            a__pdf=[(shared, Quality.CLEAN), ("only-a@x.tn", Quality.CLEAN)],
            b__pdf=[(shared, Quality.CLEAN), ("only-b@y.tn", Quality.CLEAN)],
            c__pdf=[(shared, Quality.CLEAN)],
        )
        with app_db.session_scope() as session:
            ingest(session, result)

        with app_db.session_scope() as session:
            for filename in ("a.pdf", "b.pdf", "c.pdf"):
                ids = _ids_for_source(session, filename)
                emails = {
                    session.get(Recipient, rid).email  # type: ignore[union-attr]
                    for rid in ids
                }
                assert shared in emails, f"{shared} is missing from {filename}"

            assert count_recipients(session, RecipientFilter(source="a.pdf")) == 2
            assert count_recipients(session, RecipientFilter(source="c.pdf")) == 1

    def test_source_counts_include_shared_addresses(self, app_db) -> None:  # type: ignore[no-untyped-def]
        result = result_with(
            a__pdf=[("x@a.tn", Quality.CLEAN), ("shared@s.tn", Quality.CLEAN)],
            b__pdf=[("shared@s.tn", Quality.CLEAN)],
        )
        with app_db.session_scope() as session:
            ingest(session, result)
        with app_db.session_scope() as session:
            summary = {row["filename"]: row for row in source_summary(session)}
            assert summary["a.pdf"]["available"] == 2
            assert summary["b.pdf"]["available"] == 1, "a shared address still counts here"

    def test_re_ingesting_does_not_duplicate_membership(self, app_db) -> None:  # type: ignore[no-untyped-def]
        result = result_with(a__pdf=[("x@a.tn", Quality.CLEAN)])
        with app_db.session_scope() as session:
            ingest(session, result)
        with app_db.session_scope() as session:
            ingest(session, result)
        with app_db.session_scope() as session:
            assert session.query(RecipientSource).count() == 1


class TestUpsert:
    def test_new_addresses_are_created(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            report = ingest(session, result_with(a__pdf=[("x@a.tn", Quality.CLEAN)]))
            assert report.created == 1

    def test_a_contacted_address_is_never_downgraded(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Re-extraction must not undo what the send history knows."""
        with app_db.session_scope() as session:
            ingest(session, result_with(a__pdf=[("x@a.tn", Quality.CLEAN)]))
        with app_db.session_scope() as session:
            recipient = session.query(Recipient).one()
            recipient.status = RecipientStatus.SENT.value
            session.add(
                Send(recipient_id=recipient.id, status=SendStatus.SENT.value, step=0)
            )

        with app_db.session_scope() as session:
            report = ingest(session, result_with(a__pdf=[("x@a.tn", Quality.SUSPECT)]))
            assert report.protected == 1
        with app_db.session_scope() as session:
            recipient = session.query(Recipient).one()
            assert recipient.status == RecipientStatus.SENT.value
            assert recipient.quality == "clean", "a fresh guess does not overrule history"

    def test_a_triage_decision_survives_re_extraction(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            ingest(session, result_with(a__pdf=[("x@a.tn", Quality.SUSPECT)]))
        with app_db.session_scope() as session:
            recipient = session.query(Recipient).one()
            recipient.quality = "clean"
            recipient.triage_note = "approved manually"

        with app_db.session_scope() as session:
            ingest(session, result_with(a__pdf=[("x@a.tn", Quality.SUSPECT)]))
        with app_db.session_scope() as session:
            assert session.query(Recipient).one().quality == "clean"

    def test_quality_improvements_are_applied(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            ingest(session, result_with(a__pdf=[("x@a.tn", Quality.SUSPECT)]))
        with app_db.session_scope() as session:
            ingest(session, result_with(a__pdf=[("x@a.tn", Quality.CLEAN)]))
        with app_db.session_scope() as session:
            assert session.query(Recipient).one().quality == "clean"

    def test_source_metadata_is_refreshed(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            ingest(session, result_with(a__pdf=[("x@a.tn", Quality.CLEAN)]))
        with app_db.session_scope() as session:
            source = session.query(Source).one()
            assert source.sha256 == "hash-a.pdf"
            assert source.counts["clean"] == 1


@pytest.mark.parametrize("quality", [Quality.CLEAN, Quality.REPAIRED, Quality.SUSPECT])
def test_every_quality_is_ingested(app_db, quality: Quality) -> None:  # type: ignore[no-untyped-def]
    with app_db.session_scope() as session:
        ingest(session, result_with(a__pdf=[("x@a.tn", quality)]))
    with app_db.session_scope() as session:
        assert session.query(Recipient).one().quality == quality.value
