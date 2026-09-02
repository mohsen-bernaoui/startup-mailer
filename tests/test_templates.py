"""Message rendering, and the company name in particular.

The greeting is the one sentence meant to prove the message was written for this
company. Taking the first label of the domain made it name the mailbox provider
for 22% of the corpus - "I came across Planet", "I came across Gmail" - which is
the opposite of what it is for.
"""

from __future__ import annotations

import pytest

from app.db.models import Template
from app.sending.templates import company_from_domain, render, seed_defaults, validate
from app.settings import Settings


@pytest.fixture
def settings() -> Settings:
    return Settings(
        sender_name="Mohsen Bernaoui",
        target_role="Software Engineer",
        gmail_user="me@gmail.com",
        reply_to="me@gmail.com",
    )


class TestCompanyFromDomain:
    @pytest.mark.parametrize(
        ("domain", "expected"),
        [
            ("groupe-acmetel.net", "Groupe Acmetel"),
            ("acmetel.com.tn", "Acmetel"),
            ("samplecosmetics.com", "samplecosmetics"),
            ("mairie-nancy.fr", "Mairie Nancy"),
            ("tv2m.co.ma", "Tv2m"),
            # subdomains are infrastructure, not names
            ("mail.groupe-acmetel.net", "Groupe Acmetel"),
            ("www.corp.tn", "Corp"),
            ("webmail.acme.fr", "Acme"),
            # short names read better as acronyms
            ("st.com", "ST"),
            ("bsb.com.tn", "BSB"),
        ],
    )
    def test_names_the_company(self, domain: str, expected: str) -> None:
        assert company_from_domain(domain) == expected

    @pytest.mark.parametrize(
        "domain",
        [
            "gmail.com",
            "yahoo.fr",
            "hotmail.com",
            "outlook.com",
            "sampleisp.tn",
            "gnet.tn",
            "topnet.tn",
            "tunet.tn",
            "hexabyte.tn",
            "orange.fr",
            "wanadoo.fr",
            "menara.ma",
            "free.fr",
            "laposte.net",
        ],
    )
    def test_mailbox_providers_yield_no_name(self, domain: str) -> None:
        """These told us nothing about the company, and naming them was the
        clearest possible sign of a mass mailing."""
        assert company_from_domain(domain) == ""

    @pytest.mark.parametrize("domain", ["", "localhost", "tn", "www.fr"])
    def test_unusable_domains_yield_no_name(self, domain: str) -> None:
        assert company_from_domain(domain) == ""


class TestRender:
    def _template(self, app_db) -> Template:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            seed_defaults(session)
            return session.query(Template).filter(Template.name == "en_initial").one()

    def test_names_a_real_company(self, app_db, settings: Settings) -> None:  # type: ignore[no-untyped-def]
        rendered = render(self._template(app_db), "rh@groupe-acmetel.net", settings)
        assert "Groupe Acmetel" in rendered.body
        assert "Mohsen Bernaoui" in rendered.body
        assert "Software Engineer" in rendered.subject

    def test_omits_the_name_for_a_consumer_address(self, app_db, settings: Settings) -> None:  # type: ignore[no-untyped-def]
        rendered = render(self._template(app_db), "someone@gmail.com", settings)
        assert "Gmail" not in rendered.body
        assert "I came across" not in rendered.body
        assert "I am writing directly" in rendered.body

    def test_no_ragged_whitespace_from_the_conditionals(
        self, app_db, settings: Settings
    ) -> None:  # type: ignore[no-untyped-def]
        for email in ("rh@groupe-acmetel.net", "someone@gmail.com"):
            body = render(self._template(app_db), email, settings).body
            assert "  " not in body, email
            assert "\n\n\n" not in body, email
            assert " \n" not in body, email

    def test_every_seeded_template_renders_both_ways(self, app_db, settings: Settings) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            seed_defaults(session)
            templates = session.query(Template).all()
            assert len(templates) >= 4
            for template in templates:
                assert validate(template, settings) == "", template.name

    def test_two_initial_variants_are_seeded(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            seed_defaults(session)
            variants = sorted(
                t.variant for t in session.query(Template).filter(Template.step == 0).all()
            )
            assert variants == ["a", "b"]


class TestValidate:
    def test_rejects_an_unknown_variable(self, settings: Settings) -> None:
        broken = Template(
            name="broken", subject="Hi", body="Hello {{ first_name }}", step=0
        )
        error = validate(broken, settings)
        assert error, "an unknown variable must be reported, not raised at send time"
        assert "first_name" in error

    def test_accepts_a_good_template(self, settings: Settings) -> None:
        good = Template(name="ok", subject="Hi", body="Hello from {{ sender_name }}", step=0)
        assert validate(good, settings) == ""
