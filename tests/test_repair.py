"""The repair rule, pinned against real damage from this corpus.

Every string here was taken from the actual extraction output.  The
false-positive cases matter at least as much as the repairs: an earlier version
of this rule "fixed" 585 perfectly good addresses.
"""

from __future__ import annotations

import pytest

from app.extract.repair import repair_domain, repair_local, strip_leading_noise
from app.extract.tlds import longest_tld_prefix, tld_prefixes


class TestTldPrefixes:
    def test_longest_match_wins(self) -> None:
        # "co" is also a TLD; taking it would turn samplesys.comstages into samplesys.co
        assert longest_tld_prefix("comstages") == "com"
        assert longest_tld_prefix("netima") == "net"
        assert longest_tld_prefix("comt") == "com"
        assert longest_tld_prefix("frt") == "fr"

    def test_ordering_is_longest_first(self) -> None:
        assert tld_prefixes("comstages")[0] == "com"

    def test_unknown_label(self) -> None:
        assert longest_tld_prefix("zzz") is None
        assert longest_tld_prefix("x") is None


class TestRepairDomain:
    @pytest.mark.parametrize(
        ("damaged", "expected", "junk"),
        [
            ("sampleisp.tncomposants", "sampleisp.tn", "composants"),
            ("samplesys.comstages", "samplesys.com", "stages"),
            ("gltrade.comgenitechparc", "gltrade.com", "genitechparc"),
            ("eleman-tunisie.comcomposants", "eleman-tunisie.com", "composants"),
            ("arcmosellan.frcommunaute", "arcmosellan.fr", "communaute"),
            ("eyber.netima", "eyber.net", "ima"),
            ("gmail.comt", "gmail.com", "t"),
            ("sampleisp.tnt", "sampleisp.tn", "t"),
            ("yahoo.frt", "yahoo.fr", "t"),
            ("oceanstudio.tvemail", "oceanstudio.tv", "email"),
            # two-label suffix must not be cut short at "com"
            ("acmetel.com.tnsampletal", "acmetel.com.tn", "sampletal"),
            ("maxtec.com.tnordinateurs", "maxtec.com.tn", "ordinateurs"),
            ("soften.com.tnappareils", "soften.com.tn", "appareils"),
        ],
    )
    def test_trims_glued_junk(self, damaged: str, expected: str, junk: str) -> None:
        result = repair_domain(damaged)
        assert result.ok
        assert result.domain == expected
        assert result.junk == junk

    @pytest.mark.parametrize(
        ("damaged", "expected", "junk"),
        [
            # Two whole records welded together.  Several cuts are syntactically
            # possible, so the corpus decides which is real.
            ("gnet.tnsaee.administratio", "gnet.tn", "saee.administratio"),
            ("cdub.fre.marcos", "cdub.fr", "e.marcos"),
            ("gmail.comreda.maaroufi", "gmail.com", "reda.maaroufi"),
        ],
    )
    def test_evidence_picks_between_competing_cuts(
        self, damaged: str, expected: str, junk: str
    ) -> None:
        evidence = frozenset({"gnet.tn", "cdub.fr", "gmail.com"})
        result = repair_domain(damaged, evidence)
        assert result.domain == expected
        assert result.junk == junk

    def test_without_evidence_the_smallest_cut_wins(self) -> None:
        """Unverified damage gets the most conservative reading, not the boldest.

        ``gmail.comreda.maaroufi`` could end at ``gmail.com`` or at
        ``gmail.comreda.ma``.  With nothing to corroborate the shorter one, we
        take the cut that changes least and let triage sort it out.
        """
        assert repair_domain("gmail.comreda.maaroufi").domain == "gmail.comreda.ma"

    @pytest.mark.parametrize(
        "domain",
        [
            "samplecosmetics.com",
            "escs.rnu.tn",  # "rnu" is not a TLD, must not cut there
            "groupe-acmetel.net",
            "sampleisp.tn",
            "acmetel.com.tn",
            "tv2m.co.ma",
            "cs.sampleuni.ca",
            "jouy.inra.fr",
            "mairie-nancy.fr",
            "audis-engineering.com",
            "st2i.com.tn",
        ],
    )
    def test_leaves_good_domains_alone(self, domain: str) -> None:
        result = repair_domain(domain)
        assert result.ok
        assert result.domain == domain
        assert not result.changed

    def test_brand_gtld_in_the_middle_does_not_terminate(self) -> None:
        # "google" and "yahoo" are real gTLDs.  Cutting at them would turn
        # mail.google.com into mail.google and call ".com" junk.
        assert repair_domain("mail.google.com").domain == "mail.google.com"
        assert repair_domain("mail.yahoo.com").domain == "mail.yahoo.com"

    @pytest.mark.parametrize(
        ("domain", "reason"),
        [
            ("plane.qqqq", "unknown-tld"),  # nothing in the last label is a TLD
            ("localhost", "no-dot-in-domain"),
            ("aindustrie", "no-dot-in-domain"),
            ("", "empty-domain"),
        ],
    )
    def test_unresolvable(self, domain: str, reason: str) -> None:
        result = repair_domain(domain)
        assert not result.ok
        assert result.reason == reason


class TestRepairLocal:
    def test_strips_a_known_domain_welded_on_the_front(
        self, known_domains: frozenset[str]
    ) -> None:
        assert repair_local("sample-edu.eusam.taylor", known_domains) == (
            "sam.taylor",
            "glued-previous-domain",
        )
        assert repair_local("sampleaccel.comconact", known_domains) == (
            "conact",
            "glued-previous-domain",
        )

    def test_requires_corpus_evidence(self) -> None:
        # Same shape, but "unseen.fr" was never extracted, so leave it alone.
        assert repair_local("unseen.frgilles.meloni", frozenset()) == (
            "unseen.frgilles.meloni",
            "",
        )

    @pytest.mark.parametrize(
        "local",
        [
            "john.smith",  # ".re" is a TLD - the naive rule produced "kik"
            "bilel.bellaj",  # ".be"
            "fathi.debili",  # ".de"
            "nejib.manaa",  # ".ma"
            "kamel.seghaier",  # ".se"
            "isabelle.beuclair",  # ".be"
            "assoc.espoir",  # ".es"
            "icc.int",  # ".int"
        ],
    )
    def test_does_not_mangle_ordinary_names(
        self, local: str, known_domains: frozenset[str]
    ) -> None:
        assert repair_local(local, known_domains) == (local, "")


class TestStripLeadingNoise:
    @pytest.mark.parametrize(
        ("damaged", "expected"),
        [
            ("+14180000000alex.martin", "alex.martin"),
            ("+330961263609pierre.saulnier", "pierre.saulnier"),
            ("0admin", "admin"),
            ("02ist", "ist"),
            ("595contact", "contact"),
            ("000contact", "contact"),
        ],
    )
    def test_strips_phone_and_row_numbers(self, damaged: str, expected: str) -> None:
        result, rule = strip_leading_noise(damaged)
        assert result == expected
        assert rule == "leading-noise"

    @pytest.mark.parametrize("local", ["contact", "rh", "recrutement", "jobs2024"])
    def test_leaves_clean_locals_alone(self, local: str) -> None:
        assert strip_leading_noise(local) == (local, "")

    def test_refuses_to_shrink_below_three_characters(self) -> None:
        # "3r" would become "r" - too short to be a real local part, so keep it
        # and let validation reject the whole address instead.
        assert strip_leading_noise("3r") == ("3r", "")
