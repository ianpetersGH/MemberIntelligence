from __future__ import annotations

import io
import json
import re
import unicodedata
from datetime import UTC, datetime
from types import SimpleNamespace

import psycopg
import pytest

from mip_contracts.contact import normalize_contact
from mip_contracts.domain import Person
from mip_contracts.enums import IdentitySourceKind, PersonKind
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.research_anchor import AnchorClass, AnchorOrigin, ResearchAnchor
from mip_orchestrator.cli import main

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)


def test_contact_sql_helpers_cover_python_unicode_normalization_sets(raw_conn) -> None:
    # Probe both sides of every Unicode word/non-word boundary independently of SQL's
    # frozen multirange, plus ASCII punctuation and source-shaped non-ASCII negatives.
    word_boundaries: set[int] = set(range(1, 128))
    prior = False
    for codepoint in range(1, 0x110000):
        current = re.fullmatch(r"\w", chr(codepoint)) is not None
        if current != prior:
            word_boundaries.update((codepoint - 1, codepoint))
        prior = current
    word_values = [
        chr(codepoint)
        for codepoint in sorted(word_boundaries)
        if codepoint and not 0xD800 <= codepoint <= 0xDFFF
    ]
    word_rows = raw_conn.execute(
        "SELECT value, public.research_anchor_word_char_v1(value) AS is_word "
        "FROM unnest(%s::text[]) AS chars(value)",
        (word_values,),
    ).fetchall()
    assert [row["is_word"] for row in word_rows] == [
        re.fullmatch(r"\w", value) is not None for value in word_values
    ]
    casefold_values = [
        character
        for codepoint in range(0x110000)
        if re.fullmatch(r"\w", character := chr(codepoint))
        and character.casefold() != character.lower()
    ]
    casefold_rows = raw_conn.execute(
        """
        SELECT value,
               public.research_anchor_casefold_v1(value) AS normalized,
               public.research_anchor_email_shape_v1(value || '@example.com') AS valid_shape
          FROM unnest(%s::text[]) AS values(value)
        """,
        (casefold_values,),
    ).fetchall()
    assert [row["normalized"] for row in casefold_rows] == [
        value.casefold() for value in casefold_values
    ]
    assert all(row["valid_shape"] for row in casefold_rows)

    whitespace = [chr(codepoint) for codepoint in range(0x110000) if chr(codepoint).isspace()]
    stripped = raw_conn.execute(
        """
        SELECT public.research_anchor_strip_v1(value || 'x' || value) AS stripped
          FROM unnest(%s::text[]) AS values(value)
        """,
        (whitespace,),
    ).fetchall()
    assert [row["stripped"] for row in stripped] == ["x"] * len(whitespace)

    decimal_digits = [
        chr(codepoint)
        for codepoint in range(0x110000)
        if unicodedata.category(chr(codepoint)) == "Nd"
    ]
    phone_values = [f"{digit * 3}-{digit * 3}-{digit * 4}" for digit in decimal_digits]
    phone_rows = raw_conn.execute(
        """
        SELECT public.research_anchor_phone_norm_v1(value) AS normalized,
               public.research_anchor_phone_shape_v1(value) AS valid_shape
          FROM unnest(%s::text[]) AS values(value)
        """,
        (phone_values,),
    ).fetchall()
    assert [row["normalized"] for row in phone_rows] == [
        normalize_contact("phone", value) for value in phone_values
    ]
    assert all(row["valid_shape"] for row in phone_rows)


def test_alias_cli_mirrors_only_name_variants_on_postgres(pg_store, monkeypatch) -> None:
    household_id = HouseholdId("hh-616-alias-pg")
    person_id = PersonId("person-616-alias-pg")
    profile_id = ProfileId("profile-616-alias-pg")
    before = Person(
        person_id=person_id,
        household_id=household_id,
        full_name="Jordan Parked",
        name_variants=["J. Parked"],
        spouse_name="Morgan Parked",
        kind=PersonKind.candidate,
        tier="founding",
        cohort="winter",
        crm_ref="crm-616",
        age_band="40s",
        created_at=NOW,
        updated_at=NOW,
    )
    pg_store.create_household(
        household_id,
        "Parked Household",
        people=[before],
        municipality="Alderbrook, NY",
    )
    persisted_before = pg_store.person_by_id(person_id)
    assert persisted_before is not None
    pg_store.instantiate_profile(
        PersonProfile(
            profile_id=profile_id,
            household_id=household_id,
            person_id=person_id,
            display_name=before.full_name,
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="fixture",
            instantiated_at=NOW,
        )
    )
    source_ref = SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id="source-616-alias-pg",
        observed_at=NOW,
        payload_fingerprint="f" * 64,
    )
    pg_store.record_source_ref(person_id, source_ref)
    monkeypatch.setattr(
        "mip_orchestrator.cli.resume.build_foundation",
        lambda **_: SimpleNamespace(store=pg_store, config=SimpleNamespace()),
    )

    out = io.StringIO()
    assert (
        main(
            [
                "resume",
                "anchor",
                "--profile",
                str(profile_id),
                "--class",
                "alias",
                "--value",
                "Jordy",
                "--operator",
                "operator@example.test",
                "--decision-ref",
                "ticket-616-alias",
            ],
            out=out,
        )
        == 0
    )

    after = pg_store.person_by_id(person_id)
    assert after is not None
    assert after.name_variants == ["J. Parked", "Jordy"]
    for field in (
        "person_id",
        "household_id",
        "full_name",
        "spouse_name",
        "kind",
        "tier",
        "join_date",
        "cohort",
        "crm_ref",
        "status",
        "age_band",
        "created_at",
    ):
        assert getattr(after, field) == getattr(persisted_before, field)
    assert pg_store.source_refs_for(person_id) == [source_ref]
    assert [
        (anchor.anchor_class, anchor.anchor_value)
        for anchor in pg_store.research_anchors_for_profile(profile_id)
    ] == [(AnchorClass.alias, "Jordy")]
    assert json.loads(out.getvalue())["anchor_class"] == "alias"


def test_phone_cli_label_survives_postgres_reread(pg_store, monkeypatch) -> None:
    household_id = HouseholdId("hh-616-phone-label-pg")
    person_id = PersonId("person-616-phone-label-pg")
    profile_id = ProfileId("profile-616-phone-label-pg")
    person = Person(
        person_id=person_id,
        household_id=household_id,
        full_name="Jordan Label",
        kind=PersonKind.candidate,
        created_at=NOW,
        updated_at=NOW,
    )
    pg_store.create_household(household_id, "Label Household", people=[person])
    pg_store.instantiate_profile(
        PersonProfile(
            profile_id=profile_id,
            household_id=household_id,
            person_id=person_id,
            display_name=person.full_name,
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="fixture",
            instantiated_at=NOW,
        )
    )
    monkeypatch.setattr(
        "mip_orchestrator.cli.resume.build_foundation",
        lambda **_: SimpleNamespace(store=pg_store, config=SimpleNamespace()),
    )

    assert (
        main(
            [
                "resume",
                "anchor",
                "--profile",
                str(profile_id),
                "--class",
                "phone",
                "--value",
                "202-555-0142",
                "--label",
                "office",
                "--operator",
                "operator@example.test",
                "--decision-ref",
                "ticket-616-phone-label",
            ],
            out=io.StringIO(),
        )
        == 0
    )

    persisted = pg_store.research_anchors_for_profile(profile_id)
    assert len(persisted) == 1
    assert persisted[0].label == "office"
    assert persisted[0].anchor_value_norm == "+12025550142"


def test_contact_anchor_sql_norm_shape_and_withdrawal_match_contract(pg_store, raw_conn) -> None:
    household_id = HouseholdId("hh-616-contact-sql-pg")
    person_id = PersonId("person-616-contact-sql-pg")
    profile_id = ProfileId("profile-616-contact-sql-pg")
    person = Person(
        person_id=person_id,
        household_id=household_id,
        full_name="Jordan Contact",
        kind=PersonKind.candidate,
    )
    pg_store.create_household(household_id, "Contact Household", people=[person])
    pg_store.instantiate_profile(
        PersonProfile(
            profile_id=profile_id,
            household_id=household_id,
            person_id=person_id,
            display_name=person.full_name,
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="fixture",
            instantiated_at=NOW,
        )
    )

    phone = pg_store.append_research_anchor(
        ResearchAnchor(
            household_id=household_id,
            person_id=person_id,
            profile_id=profile_id,
            anchor_class=AnchorClass.phone,
            anchor_value="(202) 555-0142",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-phone-formatted",
            recorded_by="operator@example.test",
            recorded_at=NOW,
        )
    )
    email = pg_store.append_research_anchor(
        ResearchAnchor(
            household_id=household_id,
            person_id=person_id,
            profile_id=profile_id,
            anchor_class=AnchorClass.email,
            anchor_value="Jordan.Contact@Example.com",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-email-formatted",
            recorded_by="operator@example.test",
            recorded_at=NOW,
        )
    )
    withdrawal = pg_store.append_research_anchor(
        ResearchAnchor(
            household_id=household_id,
            person_id=person_id,
            profile_id=profile_id,
            anchor_class=AnchorClass.phone,
            anchor_value="none",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-phone-withdrawal",
            recorded_by="operator@example.test",
            recorded_at=NOW,
            supersedes_anchor_id=phone.anchor_id,
        )
    )
    assert phone.anchor_value_norm == "+12025550142"
    assert email.anchor_value_norm == "jordan.contact@example.com"
    assert withdrawal.anchor_value_norm == "none"

    accepted_unicode_contacts = (
        (AnchorClass.email, "Straße@Example.com"),
        (AnchorClass.email, "İan@Example.com"),
        (AnchorClass.email, "\N{NO-BREAK SPACE}Straße@Example.com\N{NO-BREAK SPACE}"),
        (AnchorClass.phone, "٢٠٢-٥٥٥-٠١٤٢"),
        (AnchorClass.phone, "202\N{NO-BREAK SPACE}555\N{NO-BREAK SPACE}0142"),
    )
    for index, (anchor_class, value) in enumerate(accepted_unicode_contacts):
        persisted = pg_store.append_research_anchor(
            ResearchAnchor(
                household_id=household_id,
                person_id=person_id,
                profile_id=profile_id,
                anchor_class=anchor_class,
                anchor_value=value,
                origin=AnchorOrigin.operator,
                origin_ref=f"ticket-unicode-contact-{index}",
                recorded_by="operator@example.test",
                recorded_at=NOW,
            )
        )
        assert persisted.anchor_value_norm == normalize_contact(anchor_class.value, value)

    insert = """
        INSERT INTO profile_research_anchor (
            anchor_id, household_id, person_id, profile_id,
            anchor_class, anchor_value, anchor_value_norm,
            origin, origin_ref, recorded_by, recorded_at
        ) VALUES (
            %(anchor_id)s, %(household_id)s, %(person_id)s, %(profile_id)s,
            %(anchor_class)s, %(anchor_value)s, %(anchor_value_norm)s,
            'operator', %(origin_ref)s, 'operator@example.test', now()
        )
    """
    common = {
        "household_id": str(household_id),
        "person_id": str(person_id),
        "profile_id": str(profile_id),
    }
    with pytest.raises(psycopg.Error, match="profile_research_anchor_norm_check"):
        raw_conn.execute(
            insert,
            {
                **common,
                "anchor_id": "anchor-111111111111111111111111",
                "anchor_class": "phone",
                "anchor_value": "202-555-0199",
                "anchor_value_norm": "202-555-0199",
                "origin_ref": "raw-invalid-norm",
            },
        )
    with pytest.raises(psycopg.Error, match="profile_research_anchor_norm_check"):
        raw_conn.execute(
            insert,
            {
                **common,
                "anchor_id": "anchor-333333333333333333333333",
                "anchor_class": "email",
                "anchor_value": "Straße@Example.com",
                "anchor_value_norm": "straße@example.com",
                "origin_ref": "raw-invalid-unicode-norm",
            },
        )
    with pytest.raises(psycopg.Error, match="profile_research_anchor_typed_contact_shape"):
        raw_conn.execute(
            insert,
            {
                **common,
                "anchor_id": "anchor-222222222222222222222222",
                "anchor_class": "email",
                "anchor_value": "jordan at example dot com",
                "anchor_value_norm": "jordan at example dot com",
                "origin_ref": "raw-invalid-shape",
            },
        )
    for index, value in enumerate(
        ("🙂@example.com", "jordan\u00a0x@example.com", "jo\u0301@example.com")
    ):
        with pytest.raises(ValueError):
            normalize_contact("email", value)
        with pytest.raises(psycopg.Error, match="profile_research_anchor_typed_contact_shape"):
            raw_conn.execute(
                insert,
                {
                    **common,
                    "anchor_id": f"anchor-{index + 10:024x}",
                    "anchor_class": "email",
                    "anchor_value": value,
                    "anchor_value_norm": value.casefold(),
                    "origin_ref": f"raw-invalid-unicode-shape-{index}",
                },
            )
