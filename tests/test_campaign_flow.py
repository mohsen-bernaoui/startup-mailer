"""Selection, materialisation and the approval gates, against a real database.

The unit tests cover the rules; these cover the promises that only hold when the
pieces are wired together - that a hand-picked address survives, that an
already-contacted one cannot be selected, and that a campaign cannot start
without a preview.
"""

from __future__ import annotations

from collections import Counter

import pytest

from app.campaigns import service
from app.campaigns.materialize import materialize
from app.campaigns.schedule import ScheduleRequest
from app.campaigns.selection import resolve_selection
from app.db.models import (
    Campaign,
    CampaignSchedule,
    CampaignState,
    QueueEntry,
    QueueState,
    Recipient,
    RecipientSource,
    RecipientStatus,
    SelectionMode,
    Send,
    Source,
    Template,
)
from app.extract.tlds import is_consumer_domain
from app.settings import get_settings

CORPUS = [
    ("rh@acmetel.com.tn", "clean"),
    ("recrutement@acmetel.com.tn", "clean"),
    ("ahmed@acmetel.com.tn", "clean"),
    ("nadia@acmetel.com.tn", "clean"),
    ("contact@sampleisp.tn", "clean"),
    ("jobs@demoisp.tn", "clean"),
    ("info@demoisp.tn", "repaired"),
    ("maybe@unsure.tn", "suspect"),
    ("noreply@sampleisp.tn", "clean"),
]


@pytest.fixture
def seeded(app_db):  # type: ignore[no-untyped-def]
    """One source file with a small, deliberately awkward set of addresses."""
    with app_db.session_scope() as session:
        source = Source(filename="demo.pdf", sha256="x", kind="pdf")
        session.add(source)
        session.flush()
        for email, quality in CORPUS:
            local, domain = email.split("@")
            recipient = Recipient(
                email=email,
                source_id=source.id,
                domain=domain,
                local_part=local,
                quality=quality,
                status=RecipientStatus.NEW.value,
            )
            session.add(recipient)
            session.flush()
            # Membership lives in the join table, the way ingest writes it.
            session.add(
                RecipientSource(
                    recipient_id=recipient.id, source_id=source.id, quality=quality
                )
            )
    return app_db


def _new_campaign(session, name: str = "test") -> Campaign:  # type: ignore[no-untyped-def]
    template = session.query(Template).filter(Template.name == "en_initial").one()
    campaign = service.create_campaign(session, name, template.id)
    campaign.dry_run = True
    return campaign


class TestSelection:
    def test_whole_source_excludes_suspects_and_says_so(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """The count has to be reported, not silently zero: it is how you know a
        file's suspects are waiting in triage rather than simply absent."""
        with seeded.session_scope() as session:
            campaign = _new_campaign(session)
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
            )
            chosen, summary = resolve_selection(session, campaign, per_domain_cap=5)
            assert "maybe@unsure.tn" not in {r.email for r in chosen}
            assert summary.suspect_skipped == 1

    def test_suspects_can_be_opted_into(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            campaign = _new_campaign(session)
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
            )
            chosen, summary = resolve_selection(
                session, campaign, include_suspect=True, per_domain_cap=5
            )
            assert "maybe@unsure.tn" in {r.email for r in chosen}
            assert summary.suspect_skipped == 0

    def test_individual_picks(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            campaign = _new_campaign(session)
            for email in ("rh@acmetel.com.tn", "jobs@demoisp.tn"):
                service.add_selection(
                    session, campaign, SelectionMode.INCLUDE_ONE, {"email": email}
                )
            chosen, summary = resolve_selection(session, campaign, per_domain_cap=5)
            assert {r.email for r in chosen} == {"rh@acmetel.com.tn", "jobs@demoisp.tn"}
            assert summary.selected == 2

    def test_exclusions_subtract_from_an_include(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            campaign = _new_campaign(session)
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
            )
            service.add_selection(
                session, campaign, SelectionMode.EXCLUDE_ONE, {"email": "contact@sampleisp.tn"}
            )
            chosen, summary = resolve_selection(session, campaign, per_domain_cap=5)
            assert "contact@sampleisp.tn" not in {r.email for r in chosen}
            assert summary.excluded == 1

    def test_filter_selection(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            campaign = _new_campaign(session)
            service.add_selection(
                session,
                campaign,
                SelectionMode.INCLUDE_FILTER,
                {"source": "demo.pdf", "quality": ["clean"], "domain": "demoisp.tn"},
            )
            chosen, _ = resolve_selection(session, campaign, per_domain_cap=5)
            assert {r.email for r in chosen} == {"jobs@demoisp.tn"}

    def test_already_contacted_addresses_are_dropped(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            session.query(Recipient).filter(
                Recipient.email == "rh@acmetel.com.tn"
            ).one().status = RecipientStatus.SENT.value
            campaign = _new_campaign(session)
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
            )
            chosen, summary = resolve_selection(session, campaign, per_domain_cap=5)
            assert "rh@acmetel.com.tn" not in {r.email for r in chosen}
            assert summary.already_contacted == 1

    def test_per_domain_cap_prefers_role_addresses(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            campaign = _new_campaign(session)
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
            )
            chosen, summary = resolve_selection(session, campaign, per_domain_cap=2)
            acmetel = sorted(r.email for r in chosen if r.domain == "acmetel.com.tn")
            # Four addresses at acmetel, capped at two, and the two role
            # addresses win over the two personal ones.
            assert acmetel == ["recrutement@acmetel.com.tn", "rh@acmetel.com.tn"]
            assert summary.per_domain_trimmed == 2

    def test_one_per_domain_mode(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            campaign = _new_campaign(session)
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
            )
            chosen, _ = resolve_selection(session, campaign, one_per_domain=True)
            # Company domains collapse to one address each; provider domains do
            # not, because each address there is a different company.
            companies = [r.domain for r in chosen if not is_consumer_domain(r.domain)]
            assert len(set(companies)) == len(companies)

    def test_provider_domains_are_not_treated_as_one_company(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The cap used to keep 2 addresses at sampleisp.tn - a Tunisian ISP - and
        discard the other 346, which were 346 unrelated businesses. Across the
        corpus that silently removed 1,290 prospects."""
        with app_db.session_scope() as session:
            source = Source(filename="isp.pdf", sha256="y", kind="pdf")
            session.add(source)
            session.flush()
            for index in range(6):
                for domain in ("sampleisp.tn", "realcompany.tn"):
                    recipient = Recipient(
                        email=f"person{index}@{domain}",
                        source_id=source.id,
                        domain=domain,
                        local_part=f"person{index}",
                        quality="clean",
                        status=RecipientStatus.NEW.value,
                    )
                    session.add(recipient)
                    session.flush()
                    session.add(
                        RecipientSource(
                            recipient_id=recipient.id, source_id=source.id, quality="clean"
                        )
                    )

            campaign = _new_campaign(session, "isp")
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "isp.pdf"}
            )
            chosen, summary = resolve_selection(session, campaign, per_domain_cap=2)
            by_domain = Counter(r.domain for r in chosen)

            assert by_domain["sampleisp.tn"] == 6, "an ISP is not one company"
            assert by_domain["realcompany.tn"] == 2, "a real company is still capped"
            assert summary.isp_exempt == 6


class TestMaterialize:
    def test_builds_a_numbered_queue(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            campaign = _new_campaign(session)
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
            )
            queued, _ = materialize(session, campaign, per_domain_cap=5)
            assert queued > 0
            positions = [entry.position for entry in campaign.queue]
            assert positions == sorted(positions)

    def test_rebuilding_leaves_settled_entries_alone(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            campaign = _new_campaign(session)
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
            )
            materialize(session, campaign, per_domain_cap=5)
            first = campaign.queue[0]
            first.state = QueueState.SENT.value
            sent_recipient = first.recipient_id
            session.flush()

            materialize(session, campaign, per_domain_cap=5)
            still_sent = [e for e in campaign.queue if e.state == QueueState.SENT.value]
            assert len(still_sent) == 1
            assert still_sent[0].recipient_id == sent_recipient


class TestApprovalGates:
    def test_cannot_approve_without_a_preview(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _new_campaign(session)
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
            )
            service.set_schedule(
                session, campaign, ScheduleRequest(daily_quota=10), settings, 10
            )
            service.build_queue(session, campaign, settings)

            check = service.check_approval(session, campaign, settings)
            assert not check.ok
            assert any("preview" in problem for problem in check.problems)
            with pytest.raises(service.CampaignError, match="preview"):
                service.approve(session, campaign, settings)

    def test_approves_once_every_gate_is_satisfied(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _prepare(session, settings)
            service.approve(session, campaign, settings)
            assert campaign.state == CampaignState.QUEUED.value
            # Queued recipients are flagged so another campaign cannot claim them.
            assert all(
                entry.recipient.status == RecipientStatus.QUEUED.value
                for entry in campaign.queue
                if entry.state == QueueState.PENDING.value
            )

    def test_stop_releases_the_queued_addresses(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _prepare(session, settings)
            service.approve(session, campaign, settings)
            service.stop(session, campaign)
            assert campaign.state == CampaignState.STOPPED.value
            assert all(
                entry.recipient.status == RecipientStatus.NEW.value
                for entry in campaign.queue
                if entry.state == QueueState.PENDING.value
            )

    def test_kill_switch_stops_everything(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _prepare(session, settings)
            service.approve(session, campaign, settings)
            assert service.kill_all(session, "test") == 1
            assert campaign.state == CampaignState.STOPPED.value

    def test_large_campaigns_need_a_typed_confirmation(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        settings.confirm_threshold = 1  # every campaign counts as large
        with seeded.session_scope() as session:
            campaign = _prepare(session, settings)
            with pytest.raises(service.CampaignError, match="Type"):
                service.approve(session, campaign, settings, confirmation="wrong")
            check = service.check_approval(session, campaign, settings)
            service.approve(session, campaign, settings, confirmation=check.confirmation_token)
            assert campaign.state == CampaignState.QUEUED.value

    def test_a_draft_cannot_be_edited_once_approved(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _prepare(session, settings)
            service.approve(session, campaign, settings)
            # Queued, not paused: the worker can claim it on any tick, so an
            # edit would race with it starting. Pausing first is the way in.
            with pytest.raises(service.CampaignError, match="Pause it first"):
                service.add_selection(
                    session, campaign, SelectionMode.INCLUDE_ONE, {"email": "jobs@demoisp.tn"}
                )


def _prepare(session, settings):  # type: ignore[no-untyped-def]
    """A campaign with every gate satisfied except approval itself."""
    from datetime import datetime

    campaign = _new_campaign(session)
    service.add_selection(session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"})
    service.set_schedule(session, campaign, ScheduleRequest(daily_quota=10), settings, 10)
    service.build_queue(session, campaign, settings)
    campaign.previewed_at = datetime.now()
    session.flush()
    return campaign


class TestCampaignEditing:
    """A campaign's name, template and flags were write-once.

    Set in the create call and unreachable after it: a campaign named wrongly,
    or with A/B ticked by mistake, was permanent. The four test campaigns left
    by earlier sessions had to be removed with raw SQL, because the product
    offered no way.
    """

    def test_a_clone_carries_every_schedule_field(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """P8. ``start_date`` was the one field the clone dropped.

        Asserted column by column rather than for the single field that was
        wrong, so the next one added cannot be forgotten the same way: a
        campaign held back to start next Monday, cloned, began the moment it was
        approved - silently.
        """
        from datetime import date, timedelta

        # Derived from the real clock, never a literal. This pinned
        # `date(2026, 9, 10)`, passed for as long as that was still ahead, and
        # began failing the morning it was not: `validate` refuses a start date
        # in the past and reads the real `date.today()`. The identical mistake is
        # documented in `test_schedule.py`, which is the argument for deriving it
        # here too - a test that expires on a calendar date is worse than no
        # test, because it fails for a reason that has nothing to do with the
        # code it guards.
        start = date.today() + timedelta(days=7)

        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _new_campaign(session, "original")
            service.set_schedule(
                session,
                campaign,
                ScheduleRequest(
                    daily_quota=17,
                    window_start="10:00",
                    window_end="16:30",
                    weekdays="tue,thu",
                    delay_seconds=45,
                    jitter=0.5,
                    batch_size=3,
                    batch_pause_minutes=12,
                    per_domain_cap=2,
                    start_date=start,
                    timezone="Africa/Tunis",
                ),
                settings,
                10,
            )
            clone = service.clone_campaign(session, campaign)

            columns = [
                c.name for c in CampaignSchedule.__table__.columns if c.name != "campaign_id"
            ]
            assert "start_date" in columns  # the field that was dropped
            for column in columns:
                assert getattr(clone.schedule, column) == getattr(campaign.schedule, column), (
                    f"clone lost {column}"
                )

    def test_a_draft_can_be_renamed_and_retoggled(self, seeded) -> None:  # type: ignore[no-untyped-def]
        with seeded.session_scope() as session:
            campaign = _new_campaign(session, "typo")
            service.update_campaign(session, campaign, name="TN startups", ab_test=True)
            assert campaign.name == "TN startups"
            assert campaign.ab_test is True

    def test_changing_the_template_reopens_both_gates(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """A preview taken before the change no longer shows what would be sent,
        and a queue built before it carries the wrong template on every row."""
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _prepare(session, settings)
            assert campaign.previewed_at is not None
            assert campaign.queue_built_at is not None

            other = session.query(Template).filter(Template.name == "en_initial_b").one()
            service.update_campaign(session, campaign, template_id=other.id)
            assert campaign.previewed_at is None
            assert campaign.queue_built_at is None

    def test_a_running_campaign_cannot_be_edited(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _prepare(session, settings)
            service.approve(session, campaign, settings)
            with pytest.raises(service.CampaignError, match="Pause it first"):
                service.update_campaign(session, campaign, name="too late")

    def test_a_draft_that_never_sent_can_be_deleted(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _prepare(session, settings)
            campaign_id = campaign.id
            queued = {
                r.email
                for r in session.query(Recipient).filter(
                    Recipient.status == RecipientStatus.QUEUED.value
                )
            }
            service.delete_campaign(session, campaign)
            assert session.get(Campaign, campaign_id) is None
            # The addresses it had reserved go back to the pool rather than
            # staying `queued` for ever with no campaign to release them.
            for email in queued:
                recipient = session.query(Recipient).filter(Recipient.email == email).one()
                assert recipient.status == RecipientStatus.NEW.value

    def test_a_campaign_that_sent_is_kept(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _prepare(session, settings)
            recipient = session.query(Recipient).filter(Recipient.email == "jobs@demoisp.tn").one()
            session.add(
                Send(
                    campaign_id=campaign.id,
                    recipient_id=recipient.id,
                    template_id=campaign.template_id,
                    status="sent",
                )
            )
            session.flush()
            with pytest.raises(service.CampaignError, match="send log"):
                service.delete_campaign(session, campaign)


class TestPreviewShowsEverything:
    """The preview rendered step 0 and nothing else.

    So the follow-ups - the messages most likely to irritate somebody who did
    not answer the first - went to strangers having been read by nobody, and
    under rotation only the pinned variant was ever shown. The README admitted
    this in prose; nothing enforced it.
    """

    def test_every_message_in_play_is_rendered(self, seeded) -> None:  # type: ignore[no-untyped-def]
        from fastapi.testclient import TestClient

        from app.main import create_app

        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _new_campaign(session, "preview me")
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
            )
            campaign_id = campaign.id
            expected = {t.name for t in service.templates_in_play(session, campaign, settings)}

        assert len(expected) > 1, "this test proves nothing with one template in play"

        with TestClient(create_app()) as client:
            body = client.post(
                f"/api/campaigns/{campaign_id}/preview", json={"sample_size": 1}
            ).json()

        rendered = {m["name"] for m in body["messages"]}
        assert rendered == expected, "the preview and the approval gate disagree"
        # Each says when it lands, because a follow-up read with no idea it
        # arrives three weeks later reads like a duplicate.
        assert all(m["when"] for m in body["messages"])
        assert body["samples"] == body["messages"][0]["samples"]

    def test_rotation_previews_every_variant(self, seeded) -> None:  # type: ignore[no-untyped-def]
        from fastapi.testclient import TestClient

        from app.main import create_app

        with seeded.session_scope() as session:
            campaign = _new_campaign(session, "rotating")
            campaign.ab_test = True
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
            )
            campaign_id = campaign.id

        with TestClient(create_app()) as client:
            body = client.post(
                f"/api/campaigns/{campaign_id}/preview", json={"sample_size": 1}
            ).json()

        initial = {m["name"] for m in body["messages"] if m["step"] == 0}
        assert initial == {"en_initial", "en_initial_b"}


def _a_future_date():  # type: ignore[no-untyped-def]
    """A start date the validator will accept whenever this suite is run."""
    from datetime import date as _date
    from datetime import timedelta

    return _date.today() + timedelta(days=30)


class TestTheNumberedStepsCanBeFollowed:
    """The campaign screen numbers four steps and locks each until the one
    before it is satisfied. Following them in that order used to be impossible.

    Step 1 built the send list. Step 3 cleared ``queue_built_at`` on every
    save - not only when the per-company cap moved - so step 4 answered "the
    selection changed since the send list was built" for a selection nobody had
    touched. The only way through was to go back to step 1 after scheduling,
    which nothing on the screen said.
    """

    def _walk(self, session, settings, **schedule):  # type: ignore[no-untyped-def]
        from datetime import datetime

        campaign = _new_campaign(session, "in order")
        service.add_selection(
            session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "demo.pdf"}
        )
        service.build_queue(session, campaign, settings)          # step 1
        campaign.previewed_at = datetime.now()                    # step 2
        session.flush()
        service.set_schedule(                                     # step 3
            session, campaign, ScheduleRequest(daily_quota=10, **schedule), settings, 10
        )
        return campaign

    def test_in_order_the_readiness_check_is_satisfied(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = self._walk(session, settings)
            problems = service.check_approval(session, campaign, settings).problems  # step 4
            assert problems == [], f"the numbered steps do not lead anywhere: {problems}"

    def test_changing_only_the_timing_keeps_the_send_list(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """Quota, window, weekdays, delay, batches and start date all change
        *when* a message goes out. None of them changes who is in the list."""
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = self._walk(session, settings)
            stamp = campaign.queue_built_at
            assert stamp is not None
            service.set_schedule(
                session,
                campaign,
                ScheduleRequest(
                    daily_quota=25, window_start="08:00", window_end="18:00",
                    weekdays="mon,wed,fri", delay_seconds=120, batch_size=3,
                    batch_pause_minutes=20, start_date=_a_future_date(),
                ),
                settings,
                10,
            )
            assert campaign.queue_built_at == stamp

    def test_changing_the_per_company_cap_does_invalidate_it(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """It is the one schedule field that decides *who* is selected - the
        queue really is stale, and saying so is the whole point."""
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = self._walk(session, settings, per_domain_cap=2)
            assert campaign.queue_built_at is not None
            service.set_schedule(
                session, campaign, ScheduleRequest(daily_quota=10, per_domain_cap=4), settings, 10
            )
            assert campaign.queue_built_at is None

    def test_the_reason_given_does_not_blame_the_selection(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = self._walk(session, settings, per_domain_cap=2)
            service.set_schedule(
                session, campaign, ScheduleRequest(daily_quota=10, per_domain_cap=4), settings, 10
            )
            problems = service.check_approval(session, campaign, settings).problems
            assert any("send list is out of date" in p for p in problems)
            assert not any("selection changed" in p for p in problems)


class TestEditingAPausedCampaign:
    """A paused campaign is a live campaign that is definitionally not sending,
    which is exactly the state you enter *because* something needs changing.

    It used to be as untouchable as a running one, so the answer to "it is
    sending in the wrong hours" was stop it and clone it - abandoning the
    campaign that holds the send progress.
    """

    def _paused(self, session, settings, reason=""):  # type: ignore[no-untyped-def]
        campaign = _prepare(session, settings)
        service.approve(session, campaign, settings)
        service.pause(session, campaign, reason)
        return campaign

    def test_nothing_can_send_while_it_is_paused(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """The premise the whole feature rests on: the worker looks only at
        `running` then `queued`, so a paused campaign cannot be picked up."""
        from app.db.repositories import next_queued_campaign, running_campaign

        settings = get_settings()
        with seeded.session_scope() as session:
            self._paused(session, settings)
            assert running_campaign(session) is None
            assert next_queued_campaign(session) is None

    def test_every_aspect_can_be_changed(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = self._paused(session, settings)

            service.update_campaign(session, campaign, name="renamed while paused")
            assert campaign.name == "renamed while paused"

            service.set_schedule(
                session,
                campaign,
                ScheduleRequest(daily_quota=25, window_start="08:00", window_end="18:00"),
                settings,
                10,
            )
            assert campaign.schedule.daily_quota == 25

            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_ONE, {"email": "jobs@demoisp.tn"}
            )
            service.build_queue(session, campaign, settings)
            assert campaign.queue_built_at is not None

    def test_rebuilding_keeps_what_already_sent(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """`materialize` preserves every non-pending entry and continues the
        position numbering, which is what makes editing a live campaign safe."""
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = self._paused(session, settings)
            entries = list(
                session.query(QueueEntry).filter(QueueEntry.campaign_id == campaign.id)
            )
            entries[0].state = QueueState.SENT.value
            settled = entries[0].recipient_id
            session.flush()

            service.build_queue(session, campaign, settings)

            survivor = (
                session.query(QueueEntry)
                .filter(QueueEntry.campaign_id == campaign.id, QueueEntry.recipient_id == settled)
                .one()
            )
            assert survivor.state == QueueState.SENT.value, "a sent entry was rebuilt away"
            positions = [
                e.position
                for e in session.query(QueueEntry).filter(QueueEntry.campaign_id == campaign.id)
            ]
            assert len(positions) == len(set(positions)), "two entries share a position"

    def test_a_queued_campaign_says_to_pause_first(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """Not editable - the worker can claim it on any tick - but the refusal
        names the one-click way in rather than sending you to clone."""
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _prepare(session, settings)
            service.approve(session, campaign, settings)
            with pytest.raises(service.CampaignError, match="Pause it first"):
                service.update_campaign(session, campaign, name="nope")


class TestResumeIsASecondApproval:
    """Resume used to check nothing beyond the state. Harmless while a paused
    campaign was frozen; the moment it became editable, an unapproved message
    swapped in while paused would go straight out."""

    def _paused(self, session, settings):  # type: ignore[no-untyped-def]
        campaign = _prepare(session, settings)
        service.approve(session, campaign, settings)
        service.pause(session, campaign)
        return campaign

    def test_an_unapproved_message_blocks_the_resume(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = self._paused(session, settings)
            campaign.dry_run = False
            other = session.query(Template).filter(Template.name == "en_initial_b").one()
            service.update_campaign(session, campaign, template_id=other.id)

            with pytest.raises(service.CampaignError, match="en_initial_b"):
                service.resume(session, campaign, settings)
            assert campaign.state == CampaignState.PAUSED.value, "refused but resumed anyway"

    def test_a_stale_send_list_blocks_the_resume(self, seeded) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = self._paused(session, settings)
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_ONE, {"email": "jobs@demoisp.tn"}
            )
            with pytest.raises(service.CampaignError, match="send list"):
                service.resume(session, campaign, settings)

    def test_resume_reserves_recipients_added_while_paused(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """`approve` calls mark_queued; resume did not, so anyone added to a
        paused campaign stayed `new` and another campaign could take them."""
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = self._paused(session, settings)
            check = service.resume(session, campaign, settings)
            assert campaign.state == CampaignState.QUEUED.value
            assert check.total > 0
            stranded = (
                session.query(Recipient)
                .join(QueueEntry, QueueEntry.recipient_id == Recipient.id)
                .filter(
                    QueueEntry.campaign_id == campaign.id,
                    QueueEntry.state == QueueState.PENDING.value,
                    Recipient.status == RecipientStatus.NEW.value,
                )
                .count()
            )
            assert stranded == 0, f"{stranded} recipient(s) left unreserved by resume"

    def test_resume_and_approve_ask_the_same_questions(self, seeded) -> None:  # type: ignore[no-untyped-def]
        """One shared gate list, so the two can never disagree about what safe
        means. Only the state line differs."""
        settings = get_settings()
        with seeded.session_scope() as session:
            campaign = _prepare(session, settings)
            approval = service.check_approval(session, campaign, settings)
            service.approve(session, campaign, settings)
            service.pause(session, campaign)
            resume = service.check_resume(session, campaign, settings)
            assert approval.problems == resume.problems == []
            assert resume.requires_confirmation is False
