"""Triage decisions, and getting back from them.

A decision used to be final in practice. Dropping an address set it to
``blocked`` and stamped a note, and both of those excluded it from the only
screen that listed suspects - so a mis-drop, or a typo typed into a correction,
could not be found again, let alone undone.

The dangerous half of fixing that is the restore path: a dropped address and a
blacklisted one both sit at ``blocked``, so a careless "put it back" would also
undo an opt-out. Those tests are the point of this file.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import blocklist
from app.db.models import Recipient, RecipientStatus, Source
from app.main import create_app


@pytest.fixture
def client(app_db):  # type: ignore[no-untyped-def]
    with app_db.session_scope() as session:
        source = Source(filename="demo.pdf", sha256="x", kind="pdf")
        session.add(source)
        session.flush()
        for email, quality, reason in [
            ("rh@acmetel.com.tn", "suspect", "unknown-tld"),
            ("info@acme.tn", "suspect", "unknown-tld"),
            ("contact@beta.tn", "repaired", ""),
            ("hr@gamma.tn", "suspect", "unknown-tld"),
        ]:
            local, domain = email.split("@")
            session.add(Recipient(
                email=email, source_id=source.id, domain=domain, local_part=local,
                quality=quality, suspect_reason=reason, raw=email,
                status=RecipientStatus.NEW.value,
            ))
    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture
def ids(app_db):  # type: ignore[no-untyped-def]
    """Email to id, read straight from the database.

    Not from the listings: a blacklisted address appears in neither the
    undecided queue nor the reviewed views, which is the whole point of the
    tests below, so resolving ids through the API cannot reach the rows those
    tests need.
    """
    with app_db.session_scope() as session:
        return {r.email: r.id for r in session.query(Recipient).all()}


def triage(client, rid, decision, corrected=""):  # type: ignore[no-untyped-def]
    return client.post(
        f"/api/recipients/{rid}/triage",
        json={"decision": decision, "corrected_email": corrected},
    )


class TestEditingAnAddress:
    def test_a_correction_is_saved_and_marked_fixed(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        rid = ids["rh@acmetel.com.tn"]
        body = triage(client, rid, "fix", "rh@acmetel.com.tn ").json()
        assert body["email"] == "rh@acmetel.com.tn"
        assert body["quality"] == "clean"
        assert body["triage_decision"] == "fixed"

    def test_a_corrected_address_can_be_corrected_again(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        """The whole reason the reviewed views exist: a typo in a correction was
        previously unreachable, because the row had left every listing."""
        rid = ids["info@acme.tn"]
        triage(client, rid, "fix", "typo@acme.tn")
        listed = client.get("/api/recipients/suspects?decided=fixed").json()
        assert [r["email"] for r in listed["recipients"]] == ["typo@acme.tn"]

        again = triage(client, rid, "fix", "correct@acme.tn").json()
        assert again["email"] == "correct@acme.tn"

    @pytest.mark.parametrize("bad", ["notanemail", "@nolocal.tn", "nodomain@", "  "])
    def test_a_malformed_address_is_refused_with_an_example(self, client, ids, bad) -> None:  # type: ignore[no-untyped-def]
        rid = ids["info@acme.tn"]
        response = triage(client, rid, "fix", bad)
        assert response.status_code == 400
        assert "rh@company.tn" in response.json()["detail"]

    def test_a_correction_onto_an_existing_address_is_refused(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        found = ids
        response = triage(client, found["info@acme.tn"], "fix", "hr@gamma.tn")
        assert response.status_code == 409
        assert "already exists" in response.json()["detail"]


class TestBringingBackADrop:
    def test_a_dropped_address_is_listed_and_restorable(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        rid = ids["hr@gamma.tn"]
        triage(client, rid, "reject")

        dropped = client.get("/api/recipients/suspects?decided=dropped").json()
        assert [r["email"] for r in dropped["recipients"]] == ["hr@gamma.tn"]
        assert dropped["reviewed"]["dropped"] == 1

        restored = triage(client, rid, "restore").json()
        assert restored["status"] == RecipientStatus.NEW.value
        assert restored["triage_decision"] == ""

    def test_a_restored_address_returns_to_the_undecided_queue(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        rid = ids["hr@gamma.tn"]
        before = client.get("/api/recipients/suspects").json()["total"]
        triage(client, rid, "reject")
        assert client.get("/api/recipients/suspects").json()["total"] == before - 1
        triage(client, rid, "restore")
        assert client.get("/api/recipients/suspects").json()["total"] == before

    def test_correcting_a_dropped_address_also_unblocks_it(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        """Fixing something you dropped is a change of mind about the drop."""
        rid = ids["hr@gamma.tn"]
        triage(client, rid, "reject")
        body = triage(client, rid, "fix", "recruit@gamma.tn").json()
        assert body["status"] == RecipientStatus.NEW.value


class TestRestoreCannotUndoWhatItDidNotDo:
    """A dropped address and a blacklisted one both sit at ``blocked``. Restore
    must never reach past its own decision."""

    def test_an_opt_out_is_never_restored(self, client, app_db, ids) -> None:  # type: ignore[no-untyped-def]
        rid = ids["rh@acmetel.com.tn"]
        with app_db.session_scope() as session:
            recipient = session.get(Recipient, rid)
            recipient.optout_phrase = "unsubscribe"
            blocklist.block_recipient(
                session, recipient, reason='replied "unsubscribe"', source=blocklist.OPTOUT
            )

        response = triage(client, rid, "restore")
        assert response.status_code == 409
        assert "asked not to be contacted" in response.json()["detail"]

    def test_a_blacklisted_address_is_never_restored(self, client, app_db, ids) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            blocklist.add(session, "info@acme.tn", reason="asked me not to")
        rid = ids["info@acme.tn"]

        response = triage(client, rid, "restore")
        assert response.status_code == 409
        assert "blacklist" in response.json()["detail"].lower()

    def test_a_domain_blacklist_also_blocks_restore(self, client, app_db, ids) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            blocklist.add(session, "@gamma.tn", reason="not hiring")
        rid = ids["hr@gamma.tn"]
        assert triage(client, rid, "restore").status_code == 409

    def test_correcting_an_opted_out_address_is_refused_too(self, client, app_db, ids) -> None:  # type: ignore[no-untyped-def]
        """The fix path unblocks as a convenience, so it needs the same guard or
        it becomes the way around it."""
        rid = ids["rh@acmetel.com.tn"]
        with app_db.session_scope() as session:
            recipient = session.get(Recipient, rid)
            recipient.optout_phrase = "remove me"
            blocklist.block_recipient(
                session, recipient, reason='replied "remove me"', source=blocklist.OPTOUT
            )
        assert triage(client, rid, "fix", "other@acmetel.com.tn").status_code == 409


class TestListingReviewed:
    def test_the_default_view_is_unchanged(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        """`decided` is opt-in; without it this endpoint behaves exactly as it
        did before, which is what everything else already depends on."""
        body = client.get("/api/recipients/suspects").json()
        assert body["decided"] is None
        assert all(not r["triage_decision"] for r in body["recipients"])

    def test_counts_are_reported_for_every_category(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        found = ids
        triage(client, found["hr@gamma.tn"], "reject")
        triage(client, found["info@acme.tn"], "approve")
        triage(client, found["rh@acmetel.com.tn"], "fix", "rh@acmetel.com.tn")

        reviewed = client.get("/api/recipients/suspects").json()["reviewed"]
        assert reviewed == {"dropped": 1, "kept": 1, "fixed": 1, "total": 3}

    def test_everything_reviewed_lists_all_three(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        found = ids
        triage(client, found["hr@gamma.tn"], "reject")
        triage(client, found["info@acme.tn"], "approve")
        body = client.get("/api/recipients/suspects?decided=any").json()
        assert body["total"] == 2


class TestUndeliverableWarning:
    """Accepting a correction marks the address clean, which makes it mailable.
    Pressing Save on an unedited row looks like confirming, and that is how
    `emk@demoisp.industrie` ends up in a send list and hard-bounces.
    """

    def test_a_fake_tld_is_saved_but_flagged(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        rid = ids["info@acme.tn"]
        body = triage(client, rid, "fix", "emk@demoisp.industrie").json()
        assert body["email"] == "emk@demoisp.industrie", "the correction is not refused"
        assert "industrie" in body["warning"]
        assert "bounce" in body["warning"]

    def test_a_domain_with_no_dot_is_flagged(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        body = triage(client, ids["info@acme.tn"], "fix", "rh@localhost").json()
        assert "no dot" in body["warning"]

    def test_a_real_address_is_not_flagged(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        body = triage(client, ids["info@acme.tn"], "fix", "rh@groupe-acmetel.com.tn").json()
        assert body["warning"] == ""

    def test_the_other_decisions_carry_no_warning(self, client, ids) -> None:  # type: ignore[no-untyped-def]
        assert triage(client, ids["hr@gamma.tn"], "approve").json()["warning"] == ""


class TestTheServiceIsSharedWithTheCli:
    """`app/api/__init__.py` states the rule: route handlers stay thin, the
    logic lives in the service so the CLI behaves identically. Triage was the
    one place that broke it, which meant the blacklist/opt-out guard below was
    reachable only over HTTP.
    """

    def test_the_handler_delegates_rather_than_deciding(self) -> None:
        from pathlib import Path

        source = (Path(__file__).resolve().parent.parent
                  / "app" / "api" / "routes_recipients.py").read_text(encoding="utf-8")
        assert "triage_service.decide" in source
        # The decision tree moved out; none of it should remain in the handler.
        for moved in ("approved manually", "rejected in triage", "corrected manually"):
            assert moved not in source, f"{moved!r} is still in the route handler"

    def test_the_cli_can_triage(self) -> None:
        from pathlib import Path

        cli = (Path(__file__).resolve().parent.parent / "app" / "cli.py").read_text(
            encoding="utf-8"
        )
        assert "triage.decide" in cli, "triage is still reachable only over HTTP"

    def test_the_guard_holds_through_the_service(self, client, app_db, ids) -> None:  # type: ignore[no-untyped-def]
        """The same protection the API gets, exercised directly - which is what
        the CLI now goes through."""
        from app.campaigns import triage as service

        rid = ids["rh@acmetel.com.tn"]
        with app_db.session_scope() as session:
            recipient = session.get(Recipient, rid)
            recipient.optout_phrase = "unsubscribe"
            blocklist.block_recipient(
                session, recipient, reason='replied "unsubscribe"', source=blocklist.OPTOUT
            )
        with app_db.session_scope() as session:
            recipient = session.get(Recipient, rid)
            with pytest.raises(service.TriageError, match="asked not to be contacted"):
                service.decide(session, recipient, "restore")
