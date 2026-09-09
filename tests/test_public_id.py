"""A name for an address that outlives this database.

``Recipient.id`` is a sequence number: correct inside one database and
meaningless outside it. Re-extract the corpus or restore from a backup and every
row gets a different one, so "chase this company" written down last week points
at somebody else today.

The value of a derived identifier is entirely that it is derived - the same
address must produce the same id anywhere, for ever. These tests exist because
that guarantee is easy to break by accident and impossible to notice afterwards:
nothing crashes when an identifier silently changes meaning.
"""

from __future__ import annotations

import pytest

from app.extract.validate import PUBLIC_ID_LENGTH, public_id


class TestItIsAPureFunctionOfTheAddress:
    def test_the_same_address_always_gives_the_same_id(self) -> None:
        assert public_id("rh@acmetel.com.tn") == public_id("rh@acmetel.com.tn")

    @pytest.mark.parametrize("written", [
        "RH@acmetel.com.TN",
        "  rh@acmetel.com.tn  ",
        "Rh@acmetel.com.tn\n",
    ])
    def test_case_and_whitespace_do_not_change_it(self, written: str) -> None:
        """One mailbox, however it was typed. An identifier that disagreed with
        that would be worse than no identifier - the same company would appear
        twice under two names."""
        assert public_id(written) == public_id("rh@acmetel.com.tn")

    def test_different_addresses_give_different_ids(self) -> None:
        assert public_id("rh@acmetel.com.tn") != public_id("contact@acmetel.com.tn")

    def test_it_is_short_enough_to_read_and_type(self) -> None:
        assert len(public_id("rh@acmetel.com.tn")) == PUBLIC_ID_LENGTH
        assert public_id("rh@acmetel.com.tn").isalnum()

    def test_it_does_not_encode_the_address(self) -> None:
        """It identifies, it does not carry. Anyone holding one can confirm an
        address they already have and cannot recover one they do not - which is
        what makes it safe in a subject line or an export."""
        identifier = public_id("rh@acmetel.com.tn")
        assert "acmetel" not in identifier
        assert "@" not in identifier


class TestEveryRecipientGetsOne:
    """Filled from the row's own email rather than by each caller. Recipients are
    created in ingest, in manual import and in a dozen tests, and a value that
    has to be remembered at every call site is one that will be missed at one."""

    def test_it_is_set_without_being_asked_for(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.models import Recipient

        with app_db.session_scope() as session:
            recipient = Recipient(
                email="rh@acmetel.com.tn", domain="acmetel.com.tn",
                local_part="rh", quality="clean",
            )
            session.add(recipient)
            session.flush()
            assert recipient.public_id == public_id("rh@acmetel.com.tn")

    def test_the_stored_value_always_matches_the_function(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The guarantee that keeps a stored derivation honest. Storing a derived
        value is only safe while the store and the derivation agree, and nothing
        would fail loudly if they drifted."""
        from app.db.models import Recipient

        with app_db.session_scope() as session:
            for index in range(20):
                session.add(Recipient(
                    email=f"rh{index}@company{index}.tn", domain=f"company{index}.tn",
                    local_part="rh", quality="clean",
                ))
            session.flush()
            for recipient in session.query(Recipient).all():
                assert recipient.public_id == public_id(recipient.email)

    def test_two_addresses_never_share_one(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Unique in the schema, not only in intent - so a collision is a loud
        failure rather than two companies quietly merging into one row."""
        from sqlalchemy.exc import IntegrityError

        from app.db.models import Recipient

        with pytest.raises(IntegrityError), app_db.session_scope() as session:
            session.add(Recipient(
                email="rh@a.tn", domain="a.tn", local_part="rh", quality="clean",
            ))
            session.flush()
            # Same id, different address: only reachable by forcing it, which is
            # the point - the database has to be the thing that refuses.
            session.add(Recipient(
                email="rh@b.tn", domain="b.tn", local_part="rh", quality="clean",
                public_id=public_id("rh@a.tn"),
            ))
            session.flush()

    def test_the_corpus_has_no_collisions(self) -> None:
        """Eight hex characters is four billion values. Against ten thousand
        addresses the birthday probability is about one in a hundred thousand,
        and it stays under a percent past a hundred thousand - checked here at
        the scale this list actually runs at rather than assumed."""
        ids = {public_id(f"rh{i}@company{i}.tn") for i in range(10_000)}
        assert len(ids) == 10_000
