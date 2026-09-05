"""Requests that came from another site.

There is no authentication here on purpose, and binding to 127.0.0.1 keeps
other machines out. But a *browser* reaches loopback by design, so a page the
operator merely visits could post to this API - and fifteen endpoints take no
request body, so `Content-Type` never came into it and an ordinary cross-origin
``<form>`` reached them with no preflight.

The exploit below is the one from the security review, kept as a regression
test: it returned 200 and marked an unread template usable, defeating the one
gate that stops a message reaching a stranger unread.
"""

from __future__ import annotations

from email.message import EmailMessage

import pytest
from fastapi.testclient import TestClient

from app.db.models import Template
from app.main import create_app
from app.sending import selftest
from app.settings import get_settings

EVIL = {"Origin": "https://evil.example", "Content-Type": "application/x-www-form-urlencoded"}
OURS = {"Origin": "http://127.0.0.1:8000"}


@pytest.fixture
def client(app_db):  # type: ignore[no-untyped-def]
    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture
def tested_template(app_db, monkeypatch):  # type: ignore[no-untyped-def]
    """A template that has been mailed to the operator, so only approval is left."""
    class FakeSender:
        def __init__(self, settings) -> None: ...  # type: ignore[no-untyped-def]
        def send(self, message: EmailMessage) -> None: ...
        def close(self) -> None: ...

    monkeypatch.setattr("app.sending.selftest.GmailSender", FakeSender)
    with app_db.session_scope() as session:
        template = session.query(Template).filter(Template.step == 0).first()
        selftest.send_test(session, template, get_settings())
        return template.id


class TestCrossOriginWrites:
    def test_the_approval_gate_cannot_be_forged(self, client, tested_template) -> None:  # type: ignore[no-untyped-def]
        """The exploit from the review. It used to return 200."""
        response = client.post(
            f"/api/templates/{tested_template}/approve", headers=EVIL, content="x=1"
        )
        assert response.status_code == 403
        assert "cross-origin" in response.json()["detail"]

        approval = client.get("/api/templates").json()["templates"][0]["approval"]
        assert approval["usable"] is False, "a visited web page approved a message"

    @pytest.mark.parametrize(
        "path",
        [
            "/api/templates/1/test",
            "/api/templates/1/revoke",
            "/api/sources/extract",
            "/api/inbox/scan",
            "/api/smtp/verify",
            "/api/notify/test",
            "/api/blocklist/import",
            "/api/campaigns/1/stop",
            "/api/campaigns/1/pause",
            "/api/campaigns/1/resume",
            "/api/campaigns/1/queue",
        ],
    )
    def test_every_bodyless_endpoint_refuses_a_forged_post(self, client, path: str) -> None:  # type: ignore[no-untyped-def]
        """These take no request body, so nothing else was stopping them."""
        assert client.post(path, headers=EVIL, content="x=1").status_code == 403

    def test_a_forged_referer_is_refused_when_origin_is_absent(self, client) -> None:  # type: ignore[no-untyped-def]
        response = client.post(
            "/api/sources/extract", headers={"Referer": "https://evil.example/page"}
        )
        assert response.status_code == 403

    def test_reads_are_never_blocked(self, client) -> None:  # type: ignore[no-untyped-def]
        """A cross-origin GET cannot be read back by the attacker anyway, and
        blocking it would break nothing useful while risking the SSE stream."""
        assert client.get("/api/health", headers=EVIL).status_code == 200


class TestLegitimateUseIsUnaffected:
    def test_the_apps_own_origin_is_allowed(self, client, tested_template) -> None:  # type: ignore[no-untyped-def]
        response = client.post(f"/api/templates/{tested_template}/approve", headers=OURS)
        assert response.status_code == 200
        assert client.get("/api/templates").json()["templates"][0]["approval"]["usable"]

    @pytest.mark.parametrize("host", ["http://localhost:8000", "http://127.0.0.1:9000"])
    def test_any_loopback_host_and_port_is_allowed(self, client, host: str) -> None:  # type: ignore[no-untyped-def]
        """The published port is configurable, so pinning one would break the
        moment someone changed it."""
        assert client.post("/api/blocklist/import", headers={"Origin": host}).status_code == 200

    def test_a_request_with_no_origin_is_allowed(self, client) -> None:  # type: ignore[no-untyped-def]
        """curl, the CLI and the Docker healthcheck send no Origin. They were
        never the attacker this defends against, and the healthcheck must keep
        working."""
        assert client.post("/api/blocklist/import").status_code == 200


class TestSecurityHeaders:
    @pytest.mark.parametrize(
        ("header", "value"),
        [
            ("x-content-type-options", "nosniff"),
            ("referrer-policy", "no-referrer"),
            ("x-frame-options", "DENY"),
            # Without this a browser applies heuristic freshness and may serve a
            # stored copy without asking. The console is twenty-six separately
            # cached ES modules, so a deploy could leave one running a mix of new
            # and old - a state that matches no commit.
            ("cache-control", "no-cache"),
        ],
    )
    def test_headers_are_set(self, client, header: str, value: str) -> None:  # type: ignore[no-untyped-def]
        assert client.get("/").headers[header] == value


class TestTheBrowserRevalidates:
    """A deploy once left a browser running the previous version of the console
    against the current API: it called for a payload key that had been removed
    and an element that no longer existed, and neither failure existed in any
    commit. The modules are cached separately, so the stale state need not even
    be self-consistent."""

    @pytest.mark.parametrize(
        "path", ["/", "/static/app.js", "/static/js/core/dom.js", "/api/stats"]
    )
    def test_nothing_may_be_used_without_checking(self, client, path: str) -> None:  # type: ignore[no-untyped-def]
        assert client.get(path).headers["cache-control"] == "no-cache"

    def test_revalidation_is_cheap(self, client) -> None:  # type: ignore[no-untyped-def]
        """`no-cache` means "ask first", not "send it again". With the ETag that
        StaticFiles already emits, the answer is a 304 with no body - which is
        what makes this affordable on every request."""
        first = client.get("/static/app.js")
        etag = first.headers.get("etag")
        assert etag, "no ETag, so revalidation would cost a full body every time"
        again = client.get("/static/app.js", headers={"If-None-Match": etag})
        assert again.status_code == 304
        assert not again.content
