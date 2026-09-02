"""The blacklist.

There used to be two mechanisms that did not agree: a ``BLOCKED`` recipient
status honoured when a selection was resolved, and ``data/suppression.txt``
honoured only by the worker at the instant of sending. So a blacklisted address
still looked selectable, still counted toward the selection, still entered the
queue and still appeared in the list you approved - and then vanished silently.
These tests pin the exclusion at every point it has to hold.
"""

from __future__ import annotations

import pytest

from app import blocklist
from app.campaigns import service
from app.campaigns.materialize import materialize
from app.campaigns.selection import resolve_selection
from app.db.models import (
    BlocklistEntry,
    Recipient,
    RecipientSource,
    RecipientStatus,
    SelectionMode,
    Source,
    Template,
)
from app.db.repositories import RecipientFilter, count_recipients

CORPUS = [
    "rh@acmetel.com.tn",
    "contact@acmetel.com.tn",
    "jobs@other.tn",
    "info@competitor.com",
    "sales@mail.competitor.com",
]


@pytest.fixture
def seeded(app_db):  # type: ignore[no-untyped-def]
    with app_db.session_scope() as session:
        source = Source(filename="demo.pdf", sha256="x", kind="pdf")
        session.add(source)
        session.flush()
        for email in CORPUS:
            local, domain = email.split("@")
            recipient = Recipient(
                email=email,
                source_id=source.id,
                domain=domain,
                local_part=local,
                quality="clean",
                status=RecipientStatus.NEW.value,
            )
            session.add(recipient)
            session.flush()
            session.add(
                RecipientSource(recipient_id=recipient.id, source_id=source.id, quality="clean")
            )
    return app_db


class TestNormalise:
    @pytest.mark.parametrize(
        ("raw", "expected", "kind"),
        [
            ("rh@x.tn", "rh@x.tn", "email"),
            ("RH@X.TN", "rh@x.tn", "email"),
            ("  rh@x.tn  ", "rh@x.tn", "email"),
            ("@competitor.com", "competitor.com", "domain"),
            ("competitor.com", "competitor.com", "domain"),
        ],
    )
    def test_forms(self, raw: str, expected: str, kind: str) -> None:
        assert blocklist.normalise(raw) == (expected, kind)

    def test_empty_is_refused(self) -> None:
        with pytest.raises(ValueError, match="empty"):
            blocklist.normalise("   ")


class TestMatching:
    def test_an_address_matches_only_itself(self) -> None:
        assert blocklist.matches("rh@x.tn", "email", "rh@x.tn")
        assert not blocklist.matches("rh@x.tn", "email", "other@x.tn")

    def test_a_domain_covers_everyone_at_it(self) -> None:
        assert blocklist.matches("x.tn", "domain", "anyone@x.tn")

    def test_a_domain_covers_its_subdomains(self) -> None:
        """Blocking competitor.com must not leave mail.competitor.com open."""
        assert blocklist.matches("competitor.com", "domain", "sales@mail.competitor.com")
        assert not blocklist.matches("competitor.com", "domain", "x@notcompetitor.com")


class TestBlockingIsVisibleEverywhere:
    def test_blocking_an_address_removes_it_from_selection(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            campaign = _campaign_over_source(session)
            before, _ = resolve_selection(session, campaign, per_domain_cap=5)
            assert "rh@acmetel.com.tn" in {r.email for r in before}

            blocklist.add(session, "rh@acmetel.com.tn", reason="asked me not to")

            after, summary = resolve_selection(session, campaign, per_domain_cap=5)
            assert "rh@acmetel.com.tn" not in {r.email for r in after}
            assert len(after) == len(before) - 1
            # Reported as blacklisted, not as "already contacted" - you excluded
            # it on purpose and the count should say so.
            assert summary.blacklisted == 1
            assert summary.already_contacted == 0

    def test_blocking_a_domain_removes_the_whole_company(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            campaign = _campaign_over_source(session)
            blocklist.add(session, "@acmetel.com.tn", reason="not hiring")
            after, _ = resolve_selection(session, campaign, per_domain_cap=5)
            assert not [r for r in after if r.domain.endswith("acmetel.com.tn")]

    def test_a_domain_entry_covers_subdomains(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            blocklist.add(session, "competitor.com")
            blocked = {
                r.email
                for r in session.query(Recipient).filter(
                    Recipient.status == RecipientStatus.BLOCKED.value
                )
            }
            assert blocked == {"info@competitor.com", "sales@mail.competitor.com"}

    def test_blocked_addresses_are_not_selectable_in_the_browser(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            before = count_recipients(session, RecipientFilter())
            blocklist.add(session, "rh@acmetel.com.tn")
            assert count_recipients(session, RecipientFilter()) == before - 1

    def test_a_blocked_address_never_reaches_the_queue(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """The whole point: the exclusion happens before you approve, not after."""
        with seeded.session_scope() as session:
            campaign = _campaign_over_source(session)
            blocklist.add(session, "rh@acmetel.com.tn")
            materialize(session, campaign, per_domain_cap=5)
            queued = {entry.recipient.email for entry in campaign.queue}
            assert "rh@acmetel.com.tn" not in queued


class TestLifting:
    def test_removing_an_entry_releases_the_recipient(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            blocklist.add(session, "rh@acmetel.com.tn")
            assert blocklist.remove(session, "rh@acmetel.com.tn") == 1
            recipient = (
                session.query(Recipient).filter(Recipient.email == "rh@acmetel.com.tn").one()
            )
            assert recipient.status == RecipientStatus.NEW.value

    def test_an_address_still_covered_by_a_domain_entry_stays_blocked(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """Lifting one entry must not silently undo a second decision."""
        with seeded.session_scope() as session:
            blocklist.add(session, "rh@acmetel.com.tn")
            blocklist.add(session, "@acmetel.com.tn")
            blocklist.remove(session, "rh@acmetel.com.tn")
            recipient = (
                session.query(Recipient).filter(Recipient.email == "rh@acmetel.com.tn").one()
            )
            assert recipient.status == RecipientStatus.BLOCKED.value

    def test_someone_who_opted_out_is_never_released(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            recipient = (
                session.query(Recipient).filter(Recipient.email == "rh@acmetel.com.tn").one()
            )
            blocklist.block_recipient(
                session, recipient, reason='replied "unsubscribe"', source=blocklist.OPTOUT
            )
            blocklist.remove(session, "rh@acmetel.com.tn")
            assert recipient.status == RecipientStatus.BLOCKED.value
            assert recipient.optout_phrase


class TestFilePortability:
    def test_a_hand_written_file_is_imported(self, app_db, tmp_path) -> None:  # type: ignore[no-untyped-def]
        path = tmp_path / "suppression.txt"
        path.write_text(
            "# a comment\nrh@x.tn\n@competitor.com\n\nplain.tn\n", encoding="utf-8"
        )
        with app_db.session_scope() as session:
            assert blocklist.import_file(session, path) == 3
            patterns = {e.pattern for e in blocklist.entries(session)}
            assert patterns == {"rh@x.tn", "competitor.com", "plain.tn"}

    def test_importing_twice_adds_nothing(self, app_db, tmp_path) -> None:  # type: ignore[no-untyped-def]
        path = tmp_path / "suppression.txt"
        path.write_text("rh@x.tn\n", encoding="utf-8")
        with app_db.session_scope() as session:
            blocklist.import_file(session, path)
        with app_db.session_scope() as session:
            assert blocklist.import_file(session, path) == 0
            assert len(blocklist.entries(session)) == 1

    def test_a_missing_file_is_not_an_error(self, app_db, tmp_path) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            assert blocklist.import_file(session, tmp_path / "absent.txt") == 0

    def test_export_round_trips(self, app_db, tmp_path) -> None:  # type: ignore[no-untyped-def]
        path = tmp_path / "suppression.txt"
        with app_db.session_scope() as session:
            blocklist.add(session, "rh@x.tn", reason="asked")
            blocklist.add(session, "@competitor.com")
            assert blocklist.export_file(session, path) == 2
        assert "rh@x.tn" in path.read_text(encoding="utf-8")

        with app_db.session_scope() as session:
            session.query(BlocklistEntry).delete()
            session.flush()
            assert blocklist.import_file(session, path) == 2


class TestSurvivesReExtraction:
    def test_a_blocked_address_stays_blocked_after_ingest(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """Re-running extraction must never resurrect someone you excluded."""
        with seeded.session_scope() as session:
            blocklist.add(session, "rh@acmetel.com.tn")
            recipient = (
                session.query(Recipient).filter(Recipient.email == "rh@acmetel.com.tn").one()
            )
            # Simulate an ingest that would otherwise reset the row.
            recipient.status = RecipientStatus.NEW.value
            session.flush()
            blocklist.apply_all(session)
            assert recipient.status == RecipientStatus.BLOCKED.value


def _campaign_over_source(session):  # type: ignore[no-untyped-def]
    template = session.query(Template).filter(Template.name == "en_initial").one()
    campaign = service.create_campaign(session, "blocklist test", template.id)
    campaign.dry_run = True
    service.add_selection(
        session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
    )
    return campaign


class TestTheFileRoundTripIsStable:
    """`export_file` writes the reason inline as "pattern  # reason", and
    `import_file` only skipped lines that *began* with a hash - so a whole
    exported line came back as the pattern. Each cycle produced another entry
    one comment longer than the last, which is what the live database looked
    like when this was found:

        contact@x.io
        contact@x.io  # already emailed
        contact@x.io  # already emailed  # from suppression.txt
    """

    def test_exporting_then_importing_adds_nothing(self, app_db, tmp_path) -> None:  # type: ignore[no-untyped-def]
        path = tmp_path / "suppression.txt"
        with app_db.session_scope() as session:
            blocklist.add(session, "contact@sampleflow.io", reason="already emailed")
            blocklist.add(session, "@competitor.com", reason="rival")
            blocklist.export_file(session, path)

        # Three full cycles: the corruption compounded, so once is not enough.
        for _ in range(3):
            with app_db.session_scope() as session:
                assert blocklist.import_file(session, path) == 0
                blocklist.export_file(session, path)

        with app_db.session_scope() as session:
            patterns = sorted(e.pattern for e in blocklist.entries(session))
            assert patterns == ["competitor.com", "contact@sampleflow.io"]

    def test_an_inline_comment_is_not_part_of_the_pattern(self, app_db, tmp_path) -> None:  # type: ignore[no-untyped-def]
        path = tmp_path / "suppression.txt"
        path.write_text("rh@x.tn  # they asked\n@y.tn # rival\n", encoding="utf-8")
        with app_db.session_scope() as session:
            assert blocklist.import_file(session, path) == 2
            assert sorted(e.pattern for e in blocklist.entries(session)) == ["rh@x.tn", "y.tn"]

    def test_a_whole_line_comment_is_still_skipped(self, app_db, tmp_path) -> None:  # type: ignore[no-untyped-def]
        path = tmp_path / "suppression.txt"
        path.write_text("# a heading\n\nrh@x.tn\n", encoding="utf-8")
        with app_db.session_scope() as session:
            assert blocklist.import_file(session, path) == 1
