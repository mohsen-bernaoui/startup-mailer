"""End-to-end candidate resolution, including the five strings the original
``Script.py`` printed as its only test."""

from __future__ import annotations

import pytest

from app.extract.candidate import Quality
from app.extract.matcher import find_candidates, find_raw_candidates, resolve_candidate
from app.extract.validate import invalid_reason, is_valid


class TestFindRawCandidates:
    def test_finds_plain_addresses(self) -> None:
        assert "rh@acmetel.com.tn" in find_raw_candidates("Contact: rh@acmetel.com.tn for jobs")

    def test_handles_mailto(self) -> None:
        found = find_raw_candidates("mailto: contact@sampleisp.tn")
        assert any("contact@sampleisp.tn" in c for c in found)

    def test_normalises_unicode_at_sign(self) -> None:
        assert find_raw_candidates("contact＠sampleisp.tn")

    def test_empty_and_atless_text(self) -> None:
        assert find_raw_candidates("") == set()
        assert find_raw_candidates("no addresses here") == set()


class TestResolveCandidate:
    def test_clean_address_is_untouched(self) -> None:
        result = resolve_candidate("rh@acmetel.com.tn")
        assert result.quality is Quality.CLEAN
        assert result.email == "rh@acmetel.com.tn"
        assert result.rule == ""

    def test_uppercase_is_normalised_not_flagged(self) -> None:
        assert resolve_candidate("RH@acmetel.com.TN").email == "rh@acmetel.com.tn"

    @pytest.mark.parametrize(
        ("damaged", "expected"),
        [
            ("admi.mpt@sampleisp.tncomposants", "admi.mpt@sampleisp.tn"),
            ("emploi-sst@samplesys.comstages", "emploi-sst@samplesys.com"),
            ("first-last@acmetel.com.tnsampletal", "first-last@acmetel.com.tn"),
            ("engineering.3e@sampleisp.tnt", "engineering.3e@sampleisp.tn"),
            ("0admin@samplechem.com.tn", "admin@samplechem.com.tn"),
            ("+14180000000alex.martin@cs.sampleuni.ca", "alex.martin@cs.sampleuni.ca"),
        ],
    )
    def test_repairs(self, damaged: str, expected: str, known_domains: frozenset[str]) -> None:
        result = resolve_candidate(damaged, known_domains)
        assert result.quality is Quality.REPAIRED
        assert result.email == expected
        assert result.sendable

    def test_heading_that_ate_the_tld_is_unrecoverable(self) -> None:
        """``sampleconsult.industrie`` splits neatly into ``consilium.in`` +
        ``dustrie`` because India is a real TLD - but ``dustrie`` is the tail of
        the heading ``Industrie``, which proves the heading began inside the
        domain and the real one is gone."""
        result = resolve_candidate("l.durand@sampleconsult.industrie")
        assert result.quality is Quality.SUSPECT
        assert result.reason == "domain-swallowed-by-heading"
        assert not result.sendable

    def test_whole_heading_trailing_a_good_domain_is_repairable(self) -> None:
        result = resolve_candidate("generalelectro@sampleisp.tnComposants")
        assert result.quality is Quality.REPAIRED
        assert result.email == "generalelectro@sampleisp.tn"

    def test_unverifiable_domain_cut_is_not_sendable(self) -> None:
        """A cut nothing corroborates is a guess, and guesses do not get mailed."""
        result = resolve_candidate("s.martin@sampleco.era")
        assert result.quality is Quality.SUSPECT
        assert result.reason == "unverified-domain-repair"
        assert not result.sendable

    def test_valid_addresses_are_never_guessed_at(self) -> None:
        """A leading digit is only noise when the address is broken without it.

        ``2m.samplemetal`` is a company name, not a row number.
        """
        result = resolve_candidate("2m.samplemetal@gmail.com")
        assert result.quality is Quality.CLEAN
        assert result.email == "2m.samplemetal@gmail.com"

    def test_local_repair_uses_evidence(self, known_domains: frozenset[str]) -> None:
        result = resolve_candidate("sample-edu.eusam.taylor@sample-edu.eu", known_domains)
        assert result.email == "sam.taylor@sample-edu.eu"
        assert result.quality is Quality.REPAIRED

    @pytest.mark.parametrize(
        "raw",
        [
            "595contact@eCommerce",  # domain truncated in the source PDF
            "080telestar.zghal@plane",
            "232stiem.commercial@p",
            "1@gmail.com",  # local part is only digits
        ],
    )
    def test_unresolvable_becomes_suspect(self, raw: str) -> None:
        result = resolve_candidate(raw)
        assert result.quality is Quality.SUSPECT
        assert result.reason
        assert not result.sendable

    def test_original_script_examples(self) -> None:
        """The five strings ``Script.py`` printed as its self-test.

        Four are concatenation artefacts and must not yield a sendable address
        as-is; the phone-number one is now recoverable, which the old code could
        not do.
        """
        assert resolve_candidate("+14180000000alex.martin@cs.sampleuni.ca").email == (
            "alex.martin@cs.sampleuni.ca"
        )
        assert not resolve_candidate("1@gmail.com").sendable
        assert not resolve_candidate(
            "fabricatiofabricatio666600000gif.filter@sampleisp.tn"
        ).sendable
        assert not resolve_candidate("dtransforma000direction@sampleplast.com.tn").sendable
        result = resolve_candidate("parisfrancet+33100000000f+33100000001martin.a@sampleco.fr")
        assert not result.sendable


class TestFindCandidates:
    def test_pulls_several_out_of_one_blob(self) -> None:
        text = "rh@acmetel.com.tn jobs@sampleisp.tn contact@demoisp.tn"
        emails = {c.email for c in find_candidates(text) if c.sendable}
        assert emails == {"rh@acmetel.com.tn", "jobs@sampleisp.tn", "contact@demoisp.tn"}


class TestValidate:
    @pytest.mark.parametrize(
        "email",
        ["rh@acmetel.com.tn", "a.b+c@sampleisp.tn", "contact@samplemicro.com", "x1@demoisp.tn"],
    )
    def test_accepts_valid(self, email: str) -> None:
        assert is_valid(email), invalid_reason(email)

    @pytest.mark.parametrize(
        ("email", "reason"),
        [
            ("ab@cd", "domain-no-dot"),
            ("a@b", "too-short"),
            ("@sampleisp.tn", "empty-local"),
            ("a..b@sampleisp.tn", "local-double-dot"),
            (".ab@sampleisp.tn", "local-dot-edge"),
            ("123@sampleisp.tn", "local-all-digits"),
            ("rh@sampleisp.zzz", "unknown-tld"),
            ("rh@-sampleisp.tn", "domain-label-hyphen-edge"),
            ("rh@sampleisp..tn", "domain-empty-label"),
            ("rh123456789012@sampleisp.tn", "long-digit-run"),
            ("fabricatiox@sampleisp.tn", "junk-word:fabricatio"),
        ],
    )
    def test_rejects_invalid(self, email: str, reason: str) -> None:
        assert invalid_reason(email) == reason
