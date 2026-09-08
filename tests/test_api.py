"""The HTTP surface, and the contract between it and the browser.

Seven working endpoints had no UI at all and one the workflow depended on did
not exist, which nothing caught because nothing ever compared the two. The last
test here does exactly that.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.ui_source import HTML, JS


@pytest.fixture
def api_app(app_db):  # type: ignore[no-untyped-def]
    return create_app()


@pytest.fixture
def client(api_app):  # type: ignore[no-untyped-def]
    with TestClient(api_app) as test_client:
        yield test_client


class TestEverythingAnswers:
    @pytest.mark.parametrize(
        "path",
        [
            "/api/health",
            "/api/health/live",
            "/api/dashboard",
            "/api/stats",
            "/api/defaults",
            "/api/events",
            "/api/sources",
            "/api/recipients",
            "/api/recipients/suspects",
            "/api/campaigns",
            "/api/templates",
            "/api/blocklist",
            "/api/suppression",
            "/api/export.csv",
        ],
    )
    def test_get_endpoints_answer_on_an_empty_database(self, client, path: str) -> None:  # type: ignore[no-untyped-def]
        """An empty install must not 500 anywhere - it is the first thing you see."""
        response = client.get(path)
        assert response.status_code == 200, response.text

    def test_the_page_and_its_assets_are_served(self, client) -> None:  # type: ignore[no-untyped-def]
        assert client.get("/").status_code == 200
        assert client.get("/static/app.js").status_code == 200
        assert client.get("/static/app.css").status_code == 200


class TestDashboardShape:
    def test_it_reports_outcomes_not_just_machinery(self, client) -> None:  # type: ignore[no-untyped-def]
        """Replies, list health and overall progress are the point of the page and
        were entirely absent from it."""
        data = client.get("/api/dashboard").json()
        for key in (
            "replies", "bounces", "progress", "today", "window",
            "next_send_at", "active_campaign", "queued", "followups", "health", "events",
        ):
            assert key in data, f"dashboard is missing {key}"
        assert {"total", "rate", "recent"} <= set(data["replies"])
        assert {"contacted", "remaining", "percent", "blocked"} <= set(data["progress"])
        assert {"due_today", "due_this_week", "scheduled"} <= set(data["followups"])

    def test_it_carries_the_series_the_charts_need(self, client) -> None:  # type: ignore[no-untyped-def]
        """Served with the page rather than from their own endpoint, so the
        numbers and the picture can never be a poll apart."""
        charts = client.get("/api/dashboard").json()["charts"]
        # `variants` is deliberately not here. The dashboard's copy of that chart
        # was removed - only the Stats one narrows with the filters, so the pair
        # could report different numbers for one campaign - and the endpoint went
        # on building the series for every fifteen second poll with nothing to
        # draw it. The series the dashboard actually draws is the whole set.
        assert set(charts) == {"daily", "statuses"}
        # Every day in the window, including the empty ones: charting only the
        # days with rows draws an axis that silently skips quiet weeks.
        assert len(charts["daily"]) == 30
        assert {"day", "sent", "bounced", "failed", "replied"} <= set(charts["daily"][0])

    def test_warnings_are_separate_from_blockers(self, client) -> None:  # type: ignore[no-untyped-def]
        """An unconfigured notification channel must be visible without being
        counted as a reason the campaign cannot send."""
        health = client.get("/api/dashboard").json()["health"]
        assert "warnings" in health
        assert health["ready"] == (not health["problems"])


class TestNotificationReadiness:
    def test_a_missing_whatsapp_key_does_not_make_the_app_not_ready(self, client) -> None:  # type: ignore[no-untyped-def]
        readiness = client.get("/api/health").json()["send_readiness"]
        assert not [p for p in readiness["problems"] if "callmebot" in p.lower()]

    def test_the_test_button_names_the_channels(self, client) -> None:  # type: ignore[no-untyped-def]
        """With more than one channel configured, "delivered" alone does not say
        which one to go and look at."""
        body = client.post("/api/notify/test").json()
        assert {"delivered", "backend", "configured", "unconfigured", "hint"} <= set(body)


class TestBlocklistEndpoints:
    def test_add_list_and_remove(self, client) -> None:  # type: ignore[no-untyped-def]
        added = client.post(
            "/api/blocklist", json={"pattern": "@competitor.com", "reason": "rival"}
        )
        assert added.status_code == 200
        assert added.json()["pattern"] == "competitor.com"

        listed = client.get("/api/blocklist").json()
        assert [e["pattern"] for e in listed["entries"]] == ["competitor.com"]

        removed = client.delete("/api/blocklist/competitor.com")
        assert removed.status_code == 200
        assert client.get("/api/blocklist").json()["total"] == 0

    def test_a_meaningless_pattern_is_refused(self, client) -> None:  # type: ignore[no-untyped-def]
        assert client.post("/api/blocklist", json={"pattern": "  "}).status_code == 422


class TestTemplateEditing:
    def test_a_template_can_be_edited_and_rendered(self, client) -> None:  # type: ignore[no-untyped-def]
        template = client.get("/api/templates").json()["templates"][0]
        saved = client.put(
            f"/api/templates/{template['id']}",
            json={
                "name": template["name"],
                "subject": "Application - {{ role }}",
                "body": "Hello from {{ sender_name }}.\n",
                "variant": template["variant"],
                "step": template["step"],
                "active": True,
            },
        )
        assert saved.status_code == 200

        rendered = client.post(
            f"/api/templates/{template['id']}/render?email=rh@groupe-acmetel.net"
        ).json()
        assert rendered["company"] == "Groupe Acmetel"
        assert "Hello from" in rendered["body"]

    def test_every_template_reports_its_approval_state(self, client) -> None:  # type: ignore[no-untyped-def]
        for template in client.get("/api/templates").json()["templates"]:
            approval = template["approval"]
            assert approval["state"] in ("approved", "stale", "tested", "untested")
            assert approval["usable"] is (approval["state"] == "approved")

    def test_approving_an_untested_template_is_refused(self, client) -> None:  # type: ignore[no-untyped-def]
        """The whole point: you cannot vouch for something you have not read."""
        template = client.get("/api/templates").json()["templates"][0]
        response = client.post(f"/api/templates/{template['id']}/approve")
        assert response.status_code == 409
        assert "send the template" in response.json()["detail"]

    def test_editing_the_wording_drops_approval(self, client) -> None:  # type: ignore[no-untyped-def]
        template = client.get("/api/templates").json()["templates"][0]
        saved = client.put(
            f"/api/templates/{template['id']}",
            json={
                "name": template["name"],
                "subject": template["subject"],
                "body": "Completely different wording.\n",
                "variant": template["variant"],
                "step": template["step"],
                "active": True,
            },
        )
        assert saved.json()["approval"]["usable"] is False

    def test_a_template_that_cannot_render_is_refused(self, client) -> None:  # type: ignore[no-untyped-def]
        """Rendering uses StrictUndefined, so an unknown variable would otherwise
        raise inside the worker on every tick, for ever."""
        template = client.get("/api/templates").json()["templates"][0]
        response = client.put(
            f"/api/templates/{template['id']}",
            json={
                "name": template["name"],
                "subject": "Hi",
                "body": "Hello {{ first_name }}",
                "variant": "a",
                "step": 0,
                "active": True,
            },
        )
        assert response.status_code == 422
        assert "first_name" in response.json()["detail"]


class TestCampaignEdits:
    """P9/P10. There was no PATCH and no DELETE, and changing a campaign's
    template was a side effect of pressing Preview."""

    def test_patch_renames_a_draft(self, client: TestClient) -> None:
        created = client.post("/api/campaigns", json={"name": "typo"}).json()
        response = client.patch(f"/api/campaigns/{created['id']}", json={"name": "TN startups"})
        assert response.status_code == 200
        assert response.json()["name"] == "TN startups"

    def test_patch_rejects_an_unknown_template(self, client: TestClient) -> None:
        created = client.post("/api/campaigns", json={"name": "c"}).json()
        response = client.patch(f"/api/campaigns/{created['id']}", json={"template_id": 999})
        assert response.status_code == 409

    def test_delete_removes_a_draft(self, client: TestClient) -> None:
        created = client.post("/api/campaigns", json={"name": "mistake"}).json()
        assert client.delete(f"/api/campaigns/{created['id']}").status_code == 200
        assert client.get(f"/api/campaigns/{created['id']}").status_code == 404

    def test_preview_no_longer_changes_the_template(self, client: TestClient) -> None:
        """The only way to repoint a campaign used to be to generate a preview.

        Nothing said so, and it fired whenever Preview was pressed with a
        different item selected in the dropdown.
        """
        created = client.post("/api/campaigns", json={"name": "c", "template_id": 1}).json()
        client.post(
            f"/api/campaigns/{created['id']}/preview", json={"template_id": 2, "sample_size": 1}
        )
        assert client.get(f"/api/campaigns/{created['id']}").json()["template_id"] == 1


class TestCampaignSourcePicker:
    """Building a campaign from whole files, without leaving the campaign.

    The endpoint the picker reads reports what each file would *really*
    contribute: suspects, blocked addresses and anyone already contacted are
    subtracted, and each is broken out so a file offering 12 of 103 says why.
    """

    def test_it_lists_files_with_honest_counts(self, client: TestClient) -> None:
        created = client.post("/api/campaigns", json={"name": "c"}).json()
        body = client.get(f"/api/campaigns/{created['id']}/sources").json()
        assert "sources" in body and "totals" in body
        for row in body["sources"]:
            # Blocked is its own number, not folded into "contacted": one means
            # "they have heard from me", the other "I decided never to write".
            assert {"available", "suspect", "blocked", "contacted", "selected"} <= set(row)

    def test_a_file_already_added_is_marked(self, client: TestClient, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.models import Source

        with app_db.session_scope() as session:
            session.add(Source(filename="picked.pdf", sha256="x", kind="pdf"))

        created = client.post("/api/campaigns", json={"name": "c"}).json()
        client.post(
            f"/api/campaigns/{created['id']}/selection",
            json={"mode": "include_source", "source": "picked.pdf"},
        )
        body = client.get(f"/api/campaigns/{created['id']}/sources").json()
        assert body["selected"] == ["picked.pdf"]


class TestSuspectReview:
    """The doubtful addresses in one file, so they can be judged not counted."""

    def test_it_lists_a_files_suspects_with_what_was_in_the_file(  # type: ignore[no-untyped-def]
        self, client: TestClient, app_db
    ) -> None:
        from app.db.models import Recipient, RecipientSource, Source

        with app_db.session_scope() as session:
            source = Source(filename="doubt.pdf", sha256="x", kind="pdf")
            session.add(source)
            session.flush()
            recipient = Recipient(
                email="maybe@unsure.tn",
                source_id=source.id,
                domain="unsure.tn",
                local_part="maybe",
                quality="suspect",
                raw="maybe@unsure,tn",
                suspect_reason="comma for dot",
            )
            session.add(recipient)
            session.flush()
            session.add(
                RecipientSource(
                    recipient_id=recipient.id, source_id=source.id, quality="suspect"
                )
            )

        created = client.post("/api/campaigns", json={"name": "c"}).json()
        body = client.get(
            f"/api/campaigns/{created['id']}/suspects", params={"source": "doubt.pdf"}
        ).json()
        assert len(body["suspects"]) == 1
        row = body["suspects"][0]
        # The raw string is what the judgement is made on.
        assert row["raw"] == "maybe@unsure,tn"
        assert row["reason"] == "comma for dot"
        assert row["blocked"] is False and row["chosen"] is False

    def test_a_clean_file_offers_nothing_to_review(self, client: TestClient) -> None:
        created = client.post("/api/campaigns", json={"name": "c"}).json()
        body = client.get(
            f"/api/campaigns/{created['id']}/suspects", params={"source": "nothing.pdf"}
        ).json()
        assert body["suspects"] == []


class TestInboxScan:
    def test_it_reports_imap_being_off_rather_than_failing(self, client) -> None:  # type: ignore[no-untyped-def]
        response = client.post("/api/inbox/scan")
        assert response.status_code in (200, 409)


class TestTheLivenessProbe:
    """A healthy worker must never be reported as dead.

    It was, once a day. The probe derived its own patience from the batch pause
    and landed on 1800s, while the worker legitimately sleeps up to an hour once
    the day's allowance is spent - so every afternoon Docker read a 503 and
    restarted a container that was doing exactly what it should.
    """

    def test_it_waits_longer_than_the_worker_can_sleep(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.api.routes_health import _stale_after
        from app.sending.scheduler import MAX_IDLE_SLEEP_SECONDS
        from app.settings import get_settings

        with app_db.session_scope() as session:
            limit = _stale_after(session, get_settings())

        assert limit > MAX_IDLE_SLEEP_SECONDS, (
            f"the probe gives up after {limit}s but the worker may sleep "
            f"{MAX_IDLE_SLEEP_SECONDS}s - that is the restart loop again"
        )

    def test_a_long_batch_pause_still_widens_it(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The idle sleep is a floor, not a replacement. A campaign configured to
        pause for hours between batches must still not be called stuck."""
        from app.api.routes_health import _stale_after
        from app.campaigns import service
        from app.db.models import CampaignSchedule, Template
        from app.settings import get_settings

        with app_db.session_scope() as session:
            template = session.query(Template).filter(Template.name == "en_initial").one()
            campaign = service.create_campaign(session, "slow", template.id)
            session.flush()
            campaign.schedule = CampaignSchedule(
                campaign_id=campaign.id, batch_pause_minutes=240
            )
            session.flush()
            limit = _stale_after(session, get_settings())

        assert limit >= 240 * 60, f"a four-hour pause is not a fault, but {limit}s says so"


class TestUiContract:
    """Every endpoint the browser calls must exist, and every endpoint that
    exists should be reachable from somewhere."""

    def _ui_paths(self) -> set[str]:
        source = JS
        paths = set()
        for raw in re.findall(r"api\(\s*[`'\"]([^`'\"]+)", source):
            path = raw.split("?")[0]
            # Normalise template literals: /campaigns/${id}/queue -> /campaigns/{}/queue
            path = re.sub(r"\$\{[^}]+\}", "{}", path)
            if path.startswith("/"):
                paths.add(path)
        return paths

    def _routes(self, client) -> set[str]:  # type: ignore[no-untyped-def]
        """From the OpenAPI schema rather than ``app.routes``: this FastAPI
        defers flattening included routers, so the attribute is empty."""
        schema = client.get("/openapi.json").json()
        return {
            re.sub(r"\{[^}]+\}", "{}", path).removeprefix("/api")
            for path in schema["paths"]
            if path.startswith("/api")
        }

    def test_the_ui_never_calls_an_endpoint_that_does_not_exist(self, client) -> None:  # type: ignore[no-untyped-def]
        routes = self._routes(client)
        assert routes, "no API routes were found - the introspection is broken"
        missing = {
            path for path in self._ui_paths()
            # `/campaigns/{}/${action}` resolves at runtime to pause/resume/stop.
            if path not in routes and not path.endswith("/{}")
        }
        assert not missing, f"the UI calls endpoints that do not exist: {sorted(missing)}"

    def test_the_features_that_had_no_ui_now_have_one(self, client) -> None:  # type: ignore[no-untyped-def]
        """These all worked and were unreachable from the browser."""
        source = JS
        for path in (
            "/recipients/bulk",
            "/blocklist",
            "/inbox/scan",
            "/defaults",
            "/templates/",
        ):
            assert path in source, f"{path} is still unreachable from the UI"
        assert "/clone" in source
        assert "export.csv" in HTML

    def test_the_approval_controls_are_wired_up(self, client) -> None:  # type: ignore[no-untyped-def]
        source = JS
        for fragment in ("/test", "/approve", "/revoke"):
            assert fragment in source, f"template {fragment} has no button"

    def test_every_chart_has_somewhere_to_render(self, client) -> None:  # type: ignore[no-untyped-def]
        """A chart function with no container silently draws nothing.

        `chart-variants` is deliberately absent. It drew the same variantChart
        as `st-variants` on Stats, and only the Stats one narrows with the
        filters, so the pair could report different numbers for one campaign.
        The dashboard keeps `chart-statuses`, which is not a duplicate: it covers
        the whole corpus including addresses never contacted, and no chart on
        Stats describes that.
        """
        markup = HTML
        for container in (
            "chart-daily", "chart-statuses", "t-approval",
            # Bounces were counted globally and nowhere else.
            "st-bounce-source", "st-deliverability",
        ):
            assert f'id="{container}"' in markup, f"{container} is missing from the page"
