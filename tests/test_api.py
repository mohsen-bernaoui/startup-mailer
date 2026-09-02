"""The HTTP surface, and the contract between it and the browser.

Seven working endpoints had no UI at all and one the workflow depended on did
not exist, which nothing caught because nothing ever compared the two. The last
test here does exactly that.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

STATIC = Path(__file__).resolve().parent.parent / "app" / "web" / "static"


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


class TestInboxScan:
    def test_it_reports_imap_being_off_rather_than_failing(self, client) -> None:  # type: ignore[no-untyped-def]
        response = client.post("/api/inbox/scan")
        assert response.status_code in (200, 409)


class TestUiContract:
    """Every endpoint the browser calls must exist, and every endpoint that
    exists should be reachable from somewhere."""

    def _ui_paths(self) -> set[str]:
        source = (STATIC / "app.js").read_text(encoding="utf-8")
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
        source = (STATIC / "app.js").read_text(encoding="utf-8")
        for path in (
            "/recipients/bulk",
            "/blocklist",
            "/inbox/scan",
            "/defaults",
            "/templates/",
        ):
            assert path in source, f"{path} is still unreachable from the UI"
        assert "/clone" in source
        assert "export.csv" in (STATIC / "index.html").read_text(encoding="utf-8")
