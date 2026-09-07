"""Adding addresses that are in no file.

Until this existed an address could enter the database exactly one way: put a
file on the server and re-scan the whole corpus. "Also write to this person" was
not something the product could do, and the wizard's individual pick refuses an
address it cannot already find.

The tests are weighted toward the two directions this has to fail in. It must
not quietly drop what you typed - the per-company cap did exactly that to three
of five addresses at one firm - and it must not quietly send to a typo, because
a bounce is what costs sender reputation. Both failures look identical from the
screen unless the add reports per address, so most of what is asserted here is
what came back, not only what was stored.
"""

from __future__ import annotations

import pytest

from app.campaigns import service
from app.campaigns.selection import resolve_selection
from app.db.models import (
    Campaign,
    CampaignSchedule,
    CampaignState,
    Event,
    QueueEntry,
    QueueState,
    Recipient,
    RecipientSource,
    RecipientStatus,
    Send,
    SendStatus,
    Source,
    Template,
)
from app.extract import manual
from app.extract.readers import UnsupportedFormat
from app.settings import get_settings


def _campaign(session, name: str = "manual") -> Campaign:  # type: ignore[no-untyped-def]
    template = session.query(Template).filter(Template.name == "en_initial").one()
    campaign = service.create_campaign(session, name, template.id)
    campaign.dry_run = True
    session.flush()
    return campaign


def _add(session, text: str):  # type: ignore[no-untyped-def]
    return manual.add(session, manual.from_text(text, manual.known_domains(session)))


class TestReadingWhatYouTyped:
    def test_one_address(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            report = _add(session, "rh@example.tn")
            assert [c.email for c in report.added] == ["rh@example.tn"]
            assert session.query(Recipient).one().email == "rh@example.tn"

    def test_a_list_however_it_is_separated(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Commas, newlines, semicolons and spaces all arrive from somewhere.
        The matcher already reads every one of them; splitting on commas here
        would handle fewer cases than the parser that exists."""
        with app_db.session_scope() as session:
            report = _add(
                session, "rh@a.tn, jobs@b.tn;\ncontact@c.tn  recrutement@d.tn"
            )
            assert {c.email for c in report.added} == {
                "rh@a.tn", "jobs@b.tn", "contact@c.tn", "recrutement@d.tn"
            }

    def test_a_pasted_block_of_prose(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Signature blocks are how an address usually arrives - pasted out of
        somebody's email, surrounded by everything else they wrote."""
        with app_db.session_scope() as session:
            report = _add(session, """
                Cordialement,
                Sarah Ben Ali — Responsable RH
                sampleapps, Rue Ibn El Jazzar, Monastir
                Tel: +216 70 000 000
                sarah@sampleapps.com
            """)
            assert [c.email for c in report.added] == ["sarah@sampleapps.com"]

    def test_the_same_address_twice_is_one_address(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            report = _add(session, "rh@a.tn, RH@A.TN, rh@a.tn")
            assert [c.email for c in report.added] == ["rh@a.tn"]

    def test_a_typo_is_reported_not_queued(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """A malformed address is a certain bounce, and bounces are what this
        product spends its care on. It comes back with the text that produced
        it, which is the difference between a puzzle and a correction."""
        with app_db.session_scope() as session:
            report = _add(session, "rh@example")
            assert report.added == []
            assert [c.raw for c in report.rejected] == ["rh@example"]
            assert report.rejected[0].reason
            assert session.query(Recipient).count() == 0, (
                "a typo was stored as though somebody had scraped it"
            )

    def test_the_good_ones_survive_a_bad_one(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """One mistake in a pasted list must not cost the rest of it."""
        with app_db.session_scope() as session:
            report = _add(session, "rh@good.tn, jobs@nodomain, hello@fine.tn")
            assert {c.email for c in report.added} == {"rh@good.tn", "hello@fine.tn"}
            assert [c.raw for c in report.rejected] == ["jobs@nodomain"]

    def test_something_that_is_not_address_shaped_is_not_a_rejection(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """`broken@` and a bare `@` are not addresses anyone typed wrong, they
        are punctuation in the middle of pasted text. Reporting every one as a
        failed address would bury the typo that is actually worth fixing."""
        with app_db.session_scope() as session:
            report = _add(session, "rh@good.tn — see broken@ or @handle for details")
            assert [c.email for c in report.added] == ["rh@good.tn"]
            assert report.rejected == []

    def test_nothing_at_all_stores_nothing(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            report = _add(session, "no addresses here, just words")
            assert report.found == 0
            assert session.query(Source).count() == 0


class TestReadingAFile:
    def _upload(self, session, name: str, data: bytes):  # type: ignore[no-untyped-def]
        return manual.from_upload(name, data, manual.known_domains(session))

    @pytest.mark.parametrize("name", ["contacts.txt", "contacts.csv"])
    def test_the_two_formats_you_asked_for(self, app_db, name: str) -> None:  # type: ignore[no-untyped-def]
        body = b"company,email\nsampleapps,rh@sampleapps.com\nAcmetel,jobs@acmetel.com.tn\n"
        with app_db.session_scope() as session:
            found = self._upload(session, name, body)
            report = manual.add(session, found)
            assert {c.email for c in report.added} == {"rh@sampleapps.com", "jobs@acmetel.com.tn"}

    def test_and_every_other_format_the_corpus_reads(self, app_db, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The readers are registered already, so a spreadsheet costs nothing
        extra and refusing one would be an arbitrary rule to explain."""
        openpyxl = pytest.importorskip("openpyxl")
        workbook = openpyxl.Workbook()
        workbook.active.append(["sampleapps", "rh@sampleapps.com"])
        path = tmp_path / "list.xlsx"
        workbook.save(path)

        with app_db.session_scope() as session:
            found = self._upload(session, "list.xlsx", path.read_bytes())
            assert [c.email for c in found.candidates] == ["rh@sampleapps.com"]

    def test_a_format_with_no_reader_says_so(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """A file nothing could read looks exactly like a file with no addresses
        in it, and the two need different fixes."""
        with app_db.session_scope() as session:
            with pytest.raises(UnsupportedFormat) as caught:
                self._upload(session, "contacts.rtf", b"rh@a.tn")
            assert ".rtf" in str(caught.value)

    def test_a_french_file_is_not_lost_to_an_encoding_guess(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            found = self._upload(
                session, "fr.csv", "Société,rh@société-x.tn\nRH,rh@valid.tn\n".encode("cp1252")
            )
            assert "rh@valid.tn" in {c.email for c in found.candidates}

    def test_two_batches_in_the_same_second_are_two_sources(self) -> None:
        """The name was unique only to the second, so a second batch typed
        straight after the first overwrote its counts and both ended up filed
        under one name."""
        first = manual.from_text("rh@a.tn", frozenset())
        second = manual.from_text("jobs@b.tn", frozenset())
        assert first.name != second.name

    def test_but_the_same_text_twice_is_one_source(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Pasting the same list again is the same batch, added again."""
        with app_db.session_scope() as session:
            manual.add(session, manual.from_text("rh@a.tn", frozenset()))
            manual.add(session, manual.from_text("rh@a.tn", frozenset()))
            assert session.query(Source).count() == 1

    def test_re_adding_the_same_file_updates_it(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Re-uploading a corrected list should behave like re-running an
        extraction over a corrected file, not leave two sources behind."""
        with app_db.session_scope() as session:
            manual.add(session, self._upload(session, "list.txt", b"rh@a.tn"))
            manual.add(session, self._upload(session, "list.txt", b"rh@a.tn jobs@b.tn"))
            assert session.query(Source).count() == 1
            assert session.query(Recipient).count() == 2

    def test_an_upload_cannot_overwrite_a_corpus_file(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """`sources.filename` is unique. Without the prefix, uploading a file
        named after a scraped one would rewrite that file's counts."""
        with app_db.session_scope() as session:
            session.add(Source(filename="contacts.csv", sha256="corpus", kind="csv"))
            session.flush()
            manual.add(session, self._upload(session, "contacts.csv", b"rh@a.tn"))
            names = {s.filename for s in session.query(Source)}
            assert names == {"contacts.csv", "added:contacts.csv"}
            assert session.get(Source, 1).sha256 == "corpus"


class TestWhatIsStillRefused:
    def test_an_address_already_contacted_keeps_its_status(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The one-send-per-recipient promise is not weakened by a new way in."""
        with app_db.session_scope() as session:
            session.add(Recipient(
                email="rh@a.tn", domain="a.tn", local_part="rh",
                quality="clean", status=RecipientStatus.SENT.value,
            ))
            session.flush()
            report = _add(session, "rh@a.tn")
            assert report.ingested.protected == 1
            assert session.query(Recipient).one().status == RecipientStatus.SENT.value

    def test_a_blacklisted_address_stays_blacklisted(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Blocking is a decision somebody made on purpose. Typing the address
        in again is not a way to undo it by accident."""
        from app import blocklist

        with app_db.session_scope() as session:
            blocklist.add(session, "rh@a.tn", reason="asked not to be contacted")
            _add(session, "rh@a.tn")
            assert session.query(Recipient).one().status == RecipientStatus.BLOCKED.value

    def test_the_event_says_what_happened(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """`ingest` logs "Extraction: 1 clean, 0 repaired across 1 sources",
        which describes something that did not happen when you typed one
        address."""
        with app_db.session_scope() as session:
            _add(session, "rh@a.tn")
            kinds = {e.kind for e in session.query(Event)}
            assert "addresses.added" in kinds
            assert "extract.completed" not in kinds


class TestTypedAddressesAreTreatedAsDeliberate:
    def _corpus(self, session, emails: list[str]) -> None:  # type: ignore[no-untyped-def]
        """A scraped file, with the membership rows ingest actually writes -
        `_ids_for_source` joins through `recipient_sources`, not `source_id`."""
        source = Source(filename="demo.pdf", sha256="x", kind="pdf")
        session.add(source)
        session.flush()
        for email in emails:
            local, domain = email.split("@")
            recipient = Recipient(
                email=email, source_id=source.id, domain=domain, local_part=local,
                quality="clean", status=RecipientStatus.NEW.value,
            )
            session.add(recipient)
            session.flush()
            session.add(RecipientSource(
                recipient_id=recipient.id, source_id=source.id, quality="clean"
            ))
        session.flush()

    def test_five_at_one_company_all_send(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """`max_per_domain_per_campaign` defaults to 2, so this used to store
        five addresses and silently queue two - with the other three reported as
        ordinary per-company trimming, which is not what happened."""
        with app_db.session_scope() as session:
            campaign = _campaign(session)
            report = _add(
                session,
                "rh@sampleapps.com, jobs@sampleapps.com, sarah@sampleapps.com, "
                "ahmed@sampleapps.com, contact@sampleapps.com",
            )
            service.add_selection(
                session, campaign, service.SelectionMode.INCLUDE_SOURCE,
                {"source": report.source, "picked": True},
            )
            chosen, summary = resolve_selection(session, campaign, per_domain_cap=2)
            assert len(chosen) == 5, "the cap thinned out addresses that were typed by name"
            assert summary.per_domain_trimmed == 0

    def test_but_the_cap_still_applies_to_a_scraped_file(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The exemption is for what you typed, not a way to switch the cap off
        for the campaign it lands in."""
        with app_db.session_scope() as session:
            self._corpus(session, [
                f"person{n}@scraped.tn" for n in range(5)
            ])
            campaign = _campaign(session)
            service.add_selection(
                session, campaign, service.SelectionMode.INCLUDE_SOURCE,
                {"source": "demo.pdf"},
            )
            report = _add(session, "rh@typed.tn, jobs@typed.tn, hr@typed.tn")
            service.add_selection(
                session, campaign, service.SelectionMode.INCLUDE_SOURCE,
                {"source": report.source, "picked": True},
            )
            chosen, _ = resolve_selection(session, campaign, per_domain_cap=2)
            by_domain: dict[str, int] = {}
            for recipient in chosen:
                by_domain[recipient.domain] = by_domain.get(recipient.domain, 0) + 1
            assert by_domain["scraped.tn"] == 2
            assert by_domain["typed.tn"] == 3

    def test_a_hand_added_address_does_not_displace_a_scraped_one(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Exempt from the cap means outside it, not first in the queue for it."""
        with app_db.session_scope() as session:
            self._corpus(session, ["rh@shared.tn", "jobs@shared.tn"])
            campaign = _campaign(session)
            service.add_selection(
                session, campaign, service.SelectionMode.INCLUDE_SOURCE,
                {"source": "demo.pdf"},
            )
            report = _add(session, "sarah@shared.tn")
            service.add_selection(
                session, campaign, service.SelectionMode.INCLUDE_SOURCE,
                {"source": report.source, "picked": True},
            )
            chosen, _ = resolve_selection(session, campaign, per_domain_cap=2)
            assert {r.email for r in chosen} == {
                "rh@shared.tn", "jobs@shared.tn", "sarah@shared.tn"
            }

    def test_one_per_domain_yields_too(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            campaign = _campaign(session)
            report = _add(session, "rh@one.tn, jobs@one.tn")
            service.add_selection(
                session, campaign, service.SelectionMode.INCLUDE_SOURCE,
                {"source": report.source, "picked": True},
            )
            chosen, _ = resolve_selection(session, campaign, one_per_domain=True)
            assert len(chosen) == 2

    def test_a_plain_source_is_still_capped(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The flag has to be what does it - an `include_source` without
        `picked` must behave exactly as it did before this existed."""
        with app_db.session_scope() as session:
            self._corpus(session, [f"p{n}@x.tn" for n in range(4)])
            campaign = _campaign(session)
            service.add_selection(
                session, campaign, service.SelectionMode.INCLUDE_SOURCE,
                {"source": "demo.pdf"},
            )
            chosen, summary = resolve_selection(session, campaign, per_domain_cap=2)
            assert len(chosen) == 2
            assert summary.per_domain_trimmed == 2


class TestAddingToACampaign:
    def _ready(self, session, state: str) -> Campaign:  # type: ignore[no-untyped-def]
        """A campaign with everything the approval gates want, in ``state``."""
        campaign = _campaign(session)
        session.add(CampaignSchedule(
            campaign_id=campaign.id, daily_quota=20, window_start="09:00",
            window_end="17:00", weekdays="mon,tue,wed,thu,fri", per_domain_cap=2,
        ))
        report = _add(session, "first@seed.tn")
        service.add_selection(
            session, campaign, service.SelectionMode.INCLUDE_SOURCE,
            {"source": report.source, "picked": True},
        )
        service.build_queue(session, campaign, get_settings())
        campaign.previewed_at = campaign.created_at
        campaign.state = state
        session.flush()
        return campaign

    def _found(self, session, text: str):  # type: ignore[no-untyped-def]
        return manual.from_text(text, manual.known_domains(session))

    def test_a_draft_just_takes_them(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            campaign = self._ready(session, CampaignState.DRAFT.value)
            outcome = service.add_addresses(
                session, campaign, self._found(session, "rh@new.tn"), get_settings()
            )
            assert outcome.paused is False and outcome.resumed is False
            session.expire_all()        # see the note in the test below
            queued = {
                session.get(Recipient, e.recipient_id).email
                for e in session.query(QueueEntry)
            }
            assert "rh@new.tn" in queued

    def test_a_running_campaign_is_paused_and_started_again(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            campaign = self._ready(session, CampaignState.RUNNING.value)
            outcome = service.add_addresses(
                session, campaign, self._found(session, "rh@new.tn"), get_settings()
            )
            assert outcome.paused and outcome.resumed
            assert outcome.blocked_by == []
            # `queued`, not `running`: resume hands the campaign back and the
            # worker promotes it on its next tick.
            assert campaign.state == CampaignState.QUEUED.value

    def test_and_the_addresses_it_already_had_are_still_there(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Rebuilding the send list deletes every pending row and writes them
        again. `resolve_selection` drops anything UNREACHABLE, and `queued` is
        deliberately not in that tuple - if it ever were, this feature would
        quietly empty a campaign mid-flight."""
        with app_db.session_scope() as session:
            campaign = self._ready(session, CampaignState.RUNNING.value)
            service.add_addresses(
                session, campaign, self._found(session, "rh@new.tn"), get_settings()
            )
            session.expire_all()        # see the note in the test below
            queued = {
                session.get(Recipient, e.recipient_id).email
                for e in session.query(QueueEntry)
            }
            assert queued == {"first@seed.tn", "rh@new.tn"}

    def test_what_has_already_been_sent_is_untouched(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            campaign = self._ready(session, CampaignState.RUNNING.value)
            entry = session.query(QueueEntry).first()
            entry.state = QueueState.SENT.value
            session.flush()

            service.add_addresses(
                session, campaign, self._found(session, "rh@new.tn"), get_settings()
            )
            # Read back from the database rather than from the session's memory:
            # `materialize` deletes the pending rows with a bulk statement, which
            # leaves the identity map holding a view of the queue that no longer
            # matches what is stored.
            session.expire_all()
            states = [e.state for e in session.query(QueueEntry)]
            assert QueueState.SENT.value in states
            assert len(states) == 2, "the address that was already sent to lost its row"

    def test_a_refused_resume_is_loud(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The campaign is paused and sending has stopped. Swallowing the reason
        would make that look exactly like a campaign that is fine."""
        with app_db.session_scope() as session:
            campaign = self._ready(session, CampaignState.RUNNING.value)
            campaign.template_id = None         # a gate that cannot be satisfied
            session.flush()

            outcome = service.add_addresses(
                session, campaign, self._found(session, "rh@new.tn"), get_settings()
            )
            assert outcome.paused and not outcome.resumed
            assert outcome.blocked_by, "a stopped campaign with no stated reason"
            assert campaign.state == CampaignState.PAUSED.value

    def test_the_preview_stamp_survives(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """`add_selection` clears it and `resume` refuses without it. The gate
        means "you have read the message that will go out", and adding
        recipients does not change the message."""
        with app_db.session_scope() as session:
            campaign = self._ready(session, CampaignState.RUNNING.value)
            before = campaign.previewed_at
            service.add_addresses(
                session, campaign, self._found(session, "rh@new.tn"), get_settings()
            )
            assert campaign.previewed_at == before

    def test_a_finished_campaign_refuses(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            campaign = self._ready(session, CampaignState.DONE.value)
            with pytest.raises(service.CampaignError):
                service.add_addresses(
                    session, campaign, self._found(session, "rh@new.tn"), get_settings()
                )

    def test_the_same_batch_twice_does_not_duplicate_the_selection(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Re-uploading a corrected list should read as one line in the
        selection, not two saying the same thing."""
        with app_db.session_scope() as session:
            campaign = self._ready(session, CampaignState.DRAFT.value)
            for _ in range(2):
                service.add_addresses(
                    session, campaign,
                    manual.from_text("rh@twice.tn", frozenset()), get_settings(),
                )
            sources = [
                (s.payload or {}).get("source") for s in campaign.selections
            ]
            assert len(sources) == len(set(sources))

    def test_a_finished_campaign_is_refused_before_anything_is_written(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The refusal has to come first. Storing the addresses and then
        refusing would leave a batch nobody asked for, and on a running campaign
        it would pause for an edit that was never going to land."""
        with app_db.session_scope() as session:
            campaign = self._ready(session, CampaignState.STOPPED.value)
            before = session.query(Recipient).count()
            with pytest.raises(service.CampaignError):
                service.add_addresses(
                    session, campaign, self._found(session, "rh@new.tn"), get_settings()
                )
            assert session.query(Recipient).count() == before

    def test_nothing_usable_leaves_the_campaign_as_it_was(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """A typo must not cost you a running campaign."""
        with app_db.session_scope() as session:
            campaign = self._ready(session, CampaignState.RUNNING.value)
            outcome = service.add_addresses(
                session, campaign, self._found(session, "rh@example"), get_settings()
            )
            assert outcome.added["rejected"]
            assert outcome.resumed
            assert campaign.state == CampaignState.QUEUED.value
            assert len(campaign.selections) == 1, "an empty batch was attached anyway"


class TestThroughTheApi:
    @pytest.fixture
    def client(self, app_db):  # type: ignore[no-untyped-def]
        from fastapi.testclient import TestClient

        from app.main import create_app

        with TestClient(create_app()) as client:
            yield client

    def _draft(self, client) -> int:  # type: ignore[no-untyped-def]
        templates = client.get("/api/templates").json()["templates"]
        initial = next(t for t in templates if t["step"] == 0)
        created = client.post(
            "/api/campaigns", json={"name": "api", "template_id": initial["id"]}
        )
        return int(created.json()["id"])

    def test_typed_addresses(self, client) -> None:  # type: ignore[no-untyped-def]
        campaign_id = self._draft(client)
        response = client.post(
            f"/api/campaigns/{campaign_id}/addresses", json={"text": "rh@api.tn"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["added"] == ["rh@api.tn"]

    def test_an_uploaded_file(self, client) -> None:  # type: ignore[no-untyped-def]
        campaign_id = self._draft(client)
        response = client.post(
            f"/api/campaigns/{campaign_id}/addresses/file",
            files={"file": ("list.csv", b"name,email\nA,rh@upload.tn\n", "text/csv")},
        )
        assert response.status_code == 200, response.text
        assert response.json()["added"] == ["rh@upload.tn"]

    def test_an_unreadable_file_is_a_400_with_the_reason(self, client) -> None:  # type: ignore[no-untyped-def]
        campaign_id = self._draft(client)
        response = client.post(
            f"/api/campaigns/{campaign_id}/addresses/file",
            files={"file": ("list.rtf", b"rh@a.tn", "application/rtf")},
        )
        assert response.status_code == 400
        assert ".rtf" in response.json()["detail"]

    def test_an_empty_box_is_refused(self, client) -> None:  # type: ignore[no-untyped-def]
        campaign_id = self._draft(client)
        response = client.post(
            f"/api/campaigns/{campaign_id}/addresses", json={"text": "   "}
        )
        assert response.status_code == 400

    def test_an_oversized_upload_is_refused(self, client) -> None:  # type: ignore[no-untyped-def]
        """A hand-assembled list is small. A mis-picked file should be rejected
        rather than parsed for a minute."""
        from app.api.routes_campaigns import MAX_UPLOAD_BYTES

        campaign_id = self._draft(client)
        response = client.post(
            f"/api/campaigns/{campaign_id}/addresses/file",
            files={"file": ("big.txt", b"x" * (MAX_UPLOAD_BYTES + 1), "text/plain")},
        )
        assert response.status_code == 413

    def test_the_batch_shows_up_as_a_selection(self, client) -> None:  # type: ignore[no-untyped-def]
        campaign_id = self._draft(client)
        client.post(f"/api/campaigns/{campaign_id}/addresses", json={"text": "rh@api.tn"})
        selections = client.get(f"/api/campaigns/{campaign_id}").json()["selections"]
        assert len(selections) == 1
        assert selections[0]["mode"] == "include_source"
        assert selections[0]["payload"]["picked"] is True


def test_a_send_row_does_not_stop_the_address_being_added(app_db) -> None:  # type: ignore[no-untyped-def]
    """Adding is not sending. An address with history is stored and reported,
    and the selection is what refuses to mail it again."""
    with app_db.session_scope() as session:
        recipient = Recipient(
            email="rh@a.tn", domain="a.tn", local_part="rh",
            quality="clean", status=RecipientStatus.SENT.value,
        )
        session.add(recipient)
        session.flush()
        session.add(Send(recipient_id=recipient.id, step=0, status=SendStatus.SENT.value))
        session.flush()

        campaign = _campaign(session)
        report = _add(session, "rh@a.tn")
        service.add_selection(
            session, campaign, service.SelectionMode.INCLUDE_SOURCE,
            {"source": report.source, "picked": True},
        )
        chosen, summary = resolve_selection(session, campaign, per_domain_cap=2)
        assert chosen == []
        assert summary.already_contacted == 1
