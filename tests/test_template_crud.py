"""Writing your own templates, and the five latent defects that made live.

Editing the four bundled templates was always possible; creating a fifth was
not, because nothing in the browser ever called ``POST /templates``. Every test
here reproduces something that was broken the moment it did - each was observed
against a real database before it was fixed, so none of them is hypothetical.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.campaigns import service
from app.db.models import Campaign, Recipient, Send, Template
from app.main import create_app
from app.sending.templates import followup_template, seed_defaults
from app.settings import get_settings

GOOD = {"subject": "Hello {{ company }}", "body": "Regards,\n{{ sender_name }}\n"}


@pytest.fixture
def client(app_db):  # type: ignore[no-untyped-def]
    with TestClient(create_app()) as test_client:
        yield test_client


class TestCreate:
    def test_unrenderable_template_is_refused(self, client: TestClient) -> None:
        """P1. ``create`` accepted what ``update`` had always rejected.

        Rendering uses ``StrictUndefined``, so ``{{ nonsense }}`` raises at send
        time. For a follow-up that is not even a visible error: the worker
        catches it and cancels the follow-up, so the message simply never
        arrives.
        """
        response = client.post(
            "/api/templates",
            json={"name": "broken", "subject": "Hi {{ nonsense }}", "body": "x", "step": 1},
        )
        assert response.status_code == 422
        assert "nonsense" in response.json()["detail"]

        listed = [t["name"] for t in client.get("/api/templates").json()["templates"]]
        assert "broken" not in listed

    def test_a_new_template_starts_switched_off(self, client: TestClient, app_db) -> None:  # type: ignore[no-untyped-def]
        """P5. An active step-0 draft blocks approval of every A/B campaign.

        ``templates_in_play`` demands every *active* initial template be
        approved, so a half-written one joined that set the instant it was
        saved. Starting inactive matches the order the product already insists
        on: write, test, approve, then activate.
        """
        created = client.post("/api/templates", json={"name": "half_written", **GOOD}).json()
        assert created["active"] is False

        with app_db.session_scope() as session:
            campaign = service.create_campaign(session, "ab", template_id=1)
            campaign.ab_test = True
            session.flush()
            names = {t.name for t in service.templates_in_play(session, campaign, get_settings())}
            assert "half_written" not in names

            draft = session.get(Template, created["id"])
            assert draft is not None
            draft.active = True
            session.flush()
            names = {t.name for t in service.templates_in_play(session, campaign, get_settings())}
            assert "half_written" in names

    def test_duplicate_name_is_a_conflict(self, client: TestClient) -> None:
        response = client.post("/api/templates", json={"name": "en_initial", **GOOD})
        assert response.status_code == 409

    def test_step_beyond_the_configured_offsets_warns(self, client: TestClient) -> None:
        """P7. Accepted, because offsets are configuration - but said out loud.

        With ``FOLLOWUP_DAYS=7,21`` only steps 1 and 2 are ever looked up, so a
        step-4 template is saved and never sent. Refusing it would be wrong: add
        a third offset and it becomes live.
        """
        response = client.post("/api/templates", json={"name": "far", "step": 4, **GOOD})
        assert response.status_code == 200
        assert "step 4" in response.json()["warning"]

        assert client.post("/api/templates", json={"name": "near", "step": 1, **GOOD}).json()[
            "warning"
        ] == ""


class TestRename:
    def test_renaming_onto_an_existing_name_is_a_conflict(self, client: TestClient) -> None:
        """P2. This used to be a 500, and a confusing one.

        ``templates.name`` is unique and ``update`` never checked it, so the
        IntegrityError surfaced during dependency teardown - *after* the handler
        had returned its 200.
        """
        response = client.put(
            "/api/templates/1", json={"name": "en_initial_b", "step": 0, **GOOD}
        )
        assert response.status_code == 409

    def test_renaming_to_an_unused_name_still_works(self, client: TestClient) -> None:
        response = client.put("/api/templates/1", json={"name": "my_pitch", "step": 0, **GOOD})
        assert response.status_code == 200
        assert response.json()["name"] == "my_pitch"


class TestDelete:
    def test_a_fresh_template_can_be_deleted(self, client: TestClient) -> None:
        """P3. There was no delete endpoint at all - ``DELETE`` returned 405."""
        created = client.post("/api/templates", json={"name": "scratch", **GOOD}).json()
        assert client.delete(f"/api/templates/{created['id']}").status_code == 200
        assert client.get("/api/templates").json()["templates"] != []
        assert "scratch" not in [
            t["name"] for t in client.get("/api/templates").json()["templates"]
        ]

    def test_deleting_stays_deleted_across_a_restart(self, client: TestClient, app_db) -> None:  # type: ignore[no-untyped-def]
        """P6. Seeding by name re-created it on the next boot.

        The delete appeared to work and then silently undid itself, which is
        worse than refusing to delete at all.
        """
        client.delete("/api/templates/1")
        with app_db.session_scope() as session:
            assert seed_defaults(session) == 0
        assert "en_initial" not in [
            t["name"] for t in client.get("/api/templates").json()["templates"]
        ]

    def test_a_template_that_has_sent_is_kept(self, client: TestClient, app_db) -> None:  # type: ignore[no-untyped-def]
        """The send log answers "which pitch did this company get" and cannot be
        reconstructed, so the refusal is the correct behaviour, not a limitation."""
        with app_db.session_scope() as session:
            campaign = Campaign(name="c", template_id=1)
            recipient = Recipient(
                email="rh@acmetel.com.tn", domain="acmetel.com.tn", local_part="rh", quality="clean"
            )
            session.add_all([campaign, recipient])
            session.flush()
            session.add(
                Send(
                    campaign_id=campaign.id,
                    recipient_id=recipient.id,
                    template_id=1,
                    status="sent",
                )
            )

        response = client.delete("/api/templates/1")
        assert response.status_code == 409
        assert "Switch it off instead" in response.json()["detail"]

    def test_a_template_a_live_campaign_uses_is_kept(self, client: TestClient, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            session.add(Campaign(name="live one", template_id=1, state="queued"))

        response = client.delete("/api/templates/1")
        assert response.status_code == 409
        assert "live one" in response.json()["detail"]


class TestFollowupChoice:
    def test_the_gate_and_the_sender_pick_the_same_template(  # type: ignore[no-untyped-def]
        self, client: TestClient, app_db
    ) -> None:
        """P4. Two active templates at one step made the choice arbitrary.

        ``templates_in_play`` decides which template the *approval gate* checks;
        ``followup_template`` decides which one the worker *sends*. Both used an
        unordered ``.first()``, so they could disagree - and the gate would
        approve one message while a different one went out.
        """
        client.post("/api/templates", json={"name": "followup1_b", "step": 1, **GOOD})
        with app_db.session_scope() as session:
            session.execute(
                Template.__table__.update()
                .where(Template.name == "followup1_b")
                .values(active=True, variant="a")
            )

        with app_db.session_scope() as session:
            campaign = service.create_campaign(session, "c", template_id=1)
            gate = {
                t.id
                for t in service.templates_in_play(session, campaign, get_settings())
                if t.step == 1
            }
            sender = followup_template(session, 1)
            assert sender is not None
            assert gate == {sender.id}
