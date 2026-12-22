"""Synthetic captured sales/parcel records only; never open an operator vault or DB."""

from __future__ import annotations

import copy
import csv
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet

from mip_contracts.config import TerritorialConfig
from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.research_anchor import AnchorOrigin
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.cli import main
from mip_orchestrator.cli.property_matches import COLUMNS
from mip_orchestrator.entrypoints import load_entrypoint


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MIP_VAULT_KEY", Fernet.generate_key().decode())
    vault = load_entrypoint("mip_ingest:Vault")(tmp_path / "vault")
    store = InMemoryStore()
    foundation = SimpleNamespace(
        store=store,
        config=SimpleNamespace(territorial=TerritorialConfig()),
        paths=SimpleNamespace(vault_dir=tmp_path / "vault"),
        vault=lambda: vault,
    )
    monkeypatch.setattr(
        "mip_orchestrator.cli.property_matches.build_foundation", lambda **_: foundation
    )
    return SimpleNamespace(store=store, vault=vault, foundation=foundation)


def member(
    env: SimpleNamespace,
    name: str = "Jane Example",
    index: int = 1,
    posture: ProfileResearchPosture = ProfileResearchPosture.ambiguous,
    kind: PersonKind = PersonKind.member,
    spouse: str | None = None,
) -> str:
    hh, person, profile = (
        HouseholdId(f"hh-{index}"),
        PersonId(f"person-{index}"),
        ProfileId(f"profile-{index}"),
    )
    env.store.create_household(
        hh,
        "Synthetic household",
        people=[
            Person(person_id=person, household_id=hh, full_name=name, kind=kind, spouse_name=spouse)
        ],
    )
    env.store.instantiate_profile(
        PersonProfile(
            profile_id=profile,
            household_id=hh,
            person_id=person,
            display_name=name,
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="synthetic",
            instantiated_at=datetime.now(UTC),
        )
    )
    env.store.record_profile_research_posture(
        str(profile), posture, attempted_at=datetime.now(UTC), next_refresh_due_at=None
    )
    return str(profile)


def capture(
    env: SimpleNamespace,
    *,
    first: str = "Jane",
    last: str = "Example",
    transaction: str = "sale-1",
    city: str = "Albany",
    street: str = "10 Main Street",
    owner: str | None = None,
    county: str = "Larkspur",
    town: str = "Alderbrook",
    swis: str = "992800",
) -> None:
    sale = {
        "buyerFirstName": first,
        "buyerLastName": last,
        "swisCd": swis,
        "saleTranNmbr": transaction,
        "saleDt": "2025-01-02T05:00:00Z[UTC]",
        "printKey": transaction,
        "stNmbr": "77",
        "stName": "Mountain Road",
    }
    envelope = [{"app": {"data": {"oServiceResponse": {"salesWebList": [sale]}}}}]
    env.vault.store(
        json.dumps(envelope).encode(), source_id="county_deeds_area", filename="sale.json"
    )
    parcel = {
        "features": [
            {
                "attributes": {
                    "PRINT_KEY": transaction,
                    "COUNTY_NAME": county,
                    "MUNI_NAME": town,
                    # The roll writes owners surname first ("Example Jane"), not the buyer's
                    # "First Last" order.
                    "PRIMARY_OWNER": owner if owner is not None else f"{last} {first}",
                    "MAIL_ADDR": street,
                    "MAIL_CITY": city,
                    "MAIL_STATE": "NY",
                    "ROLL_YR": 2026,
                }
            }
        ]
    }
    env.vault.store(
        json.dumps(parcel).encode(), source_id="nys_parcel_area", filename="parcel.json"
    )


def propose() -> tuple[list[dict[str, str]], str]:
    out = io.StringIO()
    assert (
        main(["resume", "property-matches", "--propose", "--output", "out/review.csv"], out=out)
        == 0
    )
    with Path("out/review.csv").open(newline="") as stream:
        return list(csv.DictReader(stream)), out.getvalue()


def apply() -> str:
    out = io.StringIO()
    assert (
        main(
            [
                "resume",
                "property-matches",
                "--apply",
                "out/review.csv",
                "--operator",
                "operator@example.test",
                "--decision-ref",
                "#824",
            ],
            out=out,
        )
        == 0
    )
    return out.getvalue()


@pytest.mark.parametrize(
    "name,last",
    [
        ("Jane Example", "Example"),
        ("Jane Example MD", "Example Jr."),
        ("JANE Example Jr.", "Example MD"),
    ],
)
def test_exact_suffix_match_read_only_and_idempotent_apply(
    env: SimpleNamespace, name: str, last: str
) -> None:
    profile = member(env, name)
    capture(env, last=last)
    # Snapshot the actual in-memory tables, including all identity/fact state.
    before = copy.deepcopy(
        {k: v for k, v in vars(env.store).items() if isinstance(v, (dict, list, set))}
    )
    rows, printed = propose()
    assert before == {k: v for k, v in vars(env.store).items() if isinstance(v, (dict, list, set))}
    assert len(rows) == 1 and rows[0]["section"] == "proposed"
    assert rows[0]["buyer_name"] == f"Jane {last}"
    assert rows[0]["mailing_town"] == "Albany, NY"
    assert rows[0]["property_street"] == "77 Mountain Road"
    assert rows[0]["sale_date"] == "2025-01-02"
    assert "Jane" not in printed and "Albany" not in printed
    assert Path("out/review.csv").stat().st_mode & 0o777 == 0o600
    assert "added: 2" in apply()
    anchors = env.store.research_anchors_for_profile(ProfileId(profile))
    assert {a.anchor_class.value: a.anchor_value for a in anchors} == {
        "municipality": "Albany, NY",
        "street_address": "10 Main Street",
    }
    assert all(
        a.origin == AnchorOrigin.operator
        and a.recorded_by == "operator@example.test"
        and "sale-1" in a.origin_ref
        and "#824" in a.origin_ref
        for a in anchors
    )
    assert "added: 0" in apply()
    assert env.store.research_anchors_for_profile(ProfileId(profile)) == anchors


def test_different_first_name_and_middle_name_do_not_match(env: SimpleNamespace) -> None:
    member(env)
    capture(env, first="Janet")
    capture(env, first="Jane Anne", transaction="sale-2")
    rows, _ = propose()
    # Sale full-name matching stays strict; the existing roll rule allows middle names.
    assert len(rows) == 1 and rows[0]["origin"] == "roll"
    assert rows[0]["buyer_name"] == "Example Jane Anne"


def test_initials_are_separate_and_never_applied(env: SimpleNamespace) -> None:
    profile = member(env)
    capture(env, first="J.")
    rows, _ = propose()
    assert len(rows) == 1 and rows[0]["section"] == "initial_only"
    assert "added: 0" in apply()
    assert not env.store.research_anchors_for_profile(ProfileId(profile))


def test_both_conflict_flags(env: SimpleNamespace) -> None:
    member(env)
    member(env, index=2, posture=ProfileResearchPosture.thin)
    capture(env)
    capture(env, transaction="sale-2", city="Boston", street="42 Oak Street")
    rows, _ = propose()
    assert len(rows) == 4
    assert all(
        r["flags"] == "buyer matches several members; member matched to different mailing addresses"
        for r in rows
    )


@pytest.mark.parametrize(
    "changed", [{"owner": "Later Owner"}, {"county": "Other"}, {"town": "Brackett"}]
)
def test_mailing_address_requires_same_owner_county_and_town(
    env: SimpleNamespace, changed: dict[str, Any]
) -> None:
    member(env)
    capture(env, **changed)
    rows, _ = propose()
    sale_rows = [row for row in rows if row["origin"] == "sale"]
    assert len(sale_rows) == 1
    assert sale_rows[0]["mailing_town"] == sale_rows[0]["mailing_street"] == ""
    out = io.StringIO()
    assert (
        main(
            [
                "resume",
                "property-matches",
                "--apply",
                "out/review.csv",
                "--operator",
                "operator@example.test",
                "--decision-ref",
                "#824",
            ],
            out=out,
        )
        == 1
    )
    assert "invalid property review row" in out.getvalue()


def test_owner_written_surname_first_matches(env: SimpleNamespace) -> None:
    """The roll's real convention, on its own: "Example Jane" for buyer "Jane Example"."""
    member(env)
    capture(env, owner="Example Jane")
    rows, _ = propose()
    assert rows[0]["mailing_town"] == "Albany, NY"
    assert rows[0]["mailing_street"] == "10 Main Street"


def test_owner_with_trailing_middle_initial_matches(env: SimpleNamespace) -> None:
    member(env)
    capture(env, owner="Example Jane A")
    rows, _ = propose()
    assert rows[0]["mailing_town"] == "Albany, NY"
    assert rows[0]["mailing_street"] == "10 Main Street"


def test_joint_owner_matches_either_named_person(env: SimpleNamespace) -> None:
    """The roll convention: "Example Jane & John" means Jane Example and John Example."""
    member(env, "Jane Example", index=1)
    member(env, "John Example", index=2)
    capture(env, owner="Example Jane & John")
    capture(env, first="John", transaction="sale-2", owner="Example Jane & John")
    rows, _ = propose()
    matched = {r["member_name"]: r for r in rows if r["section"] == "proposed"}
    assert matched["Jane Example"]["mailing_town"] == "Albany, NY"
    assert matched["John Example"]["mailing_town"] == "Albany, NY"


def test_owner_same_surname_different_first_name_does_not_match(env: SimpleNamespace) -> None:
    """Order-insensitive matching must stay strict: a different first name is not a match,
    even though the surname agrees and both names share the same word set otherwise."""
    member(env)
    capture(env, owner="Example John")
    rows, _ = propose()
    assert rows[0]["mailing_town"] == rows[0]["mailing_street"] == ""


@pytest.mark.parametrize(
    "owner",
    [
        "Example Jane & Other John",  # the joint owner has a surname of their own
        "Example Mary John",  # "John" is Mary Example's middle name
    ],
)
def test_owner_first_name_must_follow_the_buyer_surname(env: SimpleNamespace, owner: str) -> None:
    member(env, "John Example")
    capture(env, first="John", owner=owner)
    rows, _ = propose()
    assert rows[0]["mailing_town"] == rows[0]["mailing_street"] == ""


def test_brackett_village_roll_name_matches_brackett_swis_town(env: SimpleNamespace) -> None:
    """The roll names Village-of-Brackett parcels "Brackett, Village"; SalesWeb stamps the same
    catchment SWIS code (992202) "Brackett" (config.yaml catchment). The two must still agree."""
    member(env)
    capture(env, swis="992202", town="Brackett, Village")
    rows, _ = propose()
    assert rows[0]["property_town"] == "Brackett"
    assert rows[0]["mailing_town"] == "Albany, NY"
    assert rows[0]["mailing_street"] == "10 Main Street"


def test_review_deletions_and_preflight(env: SimpleNamespace) -> None:
    profile = member(env)
    capture(env)
    capture(env, transaction="sale-2", city="Boston", street="42 Oak Street")
    rows, _ = propose()
    rows[1]["profile_id"] = "missing-profile"

    def write(selected: list[dict[str, str]]) -> None:
        with Path("out/review.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(selected)

    write(rows)
    out = io.StringIO()
    assert (
        main(
            [
                "resume",
                "property-matches",
                "--apply",
                "out/review.csv",
                "--operator",
                "operator@example.test",
                "--decision-ref",
                "#824",
            ],
            out=out,
        )
        == 1
    )
    assert not env.store.research_anchors_for_profile(ProfileId(profile))
    write(rows[:1])
    assert "added: 2" in apply()


def test_confirmed_profiles_and_entities_are_not_proposed(env: SimpleNamespace) -> None:
    member(env, posture=ProfileResearchPosture.confirmed)
    member(env, name="Jane Trust", index=2)
    capture(env)
    capture(env, last="Trust", transaction="sale-2")
    assert propose()[0] == []


def test_output_must_stay_in_out(env: SimpleNamespace) -> None:
    out = io.StringIO()
    assert main(["resume", "property-matches", "--propose", "--output", "review.csv"], out=out) == 1
    assert not Path("review.csv").exists()


def test_capture_parcels_is_vault_only(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new capture option never invokes ingest/parse or writes canonical state."""
    from mip_orchestrator.cli import data_in

    requests: list[list[str]] = []

    class Deeds:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def pull(self, window: Any) -> Any:
            return SimpleNamespace(
                payload=[{"printKey": f"P-{i}", "swisCd": "992800"} for i in range(101)],
                row_count=101,
                vault_path="synthetic-vault",
            )

    class Parcels:
        def __init__(self, *, parcel_refs: list[str], **kwargs: Any) -> None:
            self.refs = parcel_refs

        def pull(self, window: Any) -> Any:
            requests.append(self.refs)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("canonical ingestion must not run")

    env.foundation.runtime = SimpleNamespace(
        deed_feed="deed", parcel_feed="parcel", territorial_ingest="ingest"
    )
    monkeypatch.setattr(data_in, "build_foundation", lambda **_: env.foundation)
    monkeypatch.setattr(
        data_in,
        "load_entrypoint",
        lambda name: {"deed": Deeds, "parcel": Parcels, "ingest": forbidden}[name],
    )
    before = copy.deepcopy(
        {k: v for k, v in vars(env.store).items() if isinstance(v, (dict, list, set))}
    )
    out = io.StringIO()
    assert (
        main(
            [
                "ingest",
                "--source",
                "deeds",
                "--window",
                "2026-01",
                "--vault-only",
                "--min-consideration",
                "1",
                "--with-parcels",
            ],
            out=out,
        )
        == 0
    )
    assert [len(batch) for batch in requests] == [
        data_in.PARCEL_BATCH_SIZE,
        data_in.PARCEL_BATCH_SIZE,
        101 - 2 * data_in.PARCEL_BATCH_SIZE,
    ]
    assert before == {k: v for k, v in vars(env.store).items() if isinstance(v, (dict, list, set))}
    requests.clear()
    assert main(["ingest", "--source", "deeds", "--with-parcels"], out=io.StringIO()) == 2
    assert not requests


class _RecordingParcelTransport:
    """Builds each request URL exactly as ``UrllibTransport`` does, and just records it.

    Real transport never runs in a test; this reuses its URL-building so the assertions
    below are about the actual bytes a batch would put on the wire.
    """

    def __init__(self) -> None:
        self.urls: list[str] = []

    def get_json(self, url: str, params: dict[str, Any]) -> Any:
        import urllib.parse

        query = urllib.parse.urlencode(sorted((k, str(v)) for k, v in params.items()))
        self.urls.append(f"{url}?{query}" if query else url)
        return {"features": []}


def test_capture_parcel_batches_stay_under_a_safe_url_length(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Last night's ten-year capture 404'd for every month with 95+ sales (issue #824):
    a single request's URL, carrying up to 100 quoted parcel keys, ran past the parcel
    roll host's URL-length limit. 2020-12 alone had 124 sales.

    This reproduces that shape with the real ``ParcelFeedAdapter`` (so the URL is built
    exactly as it would be live) and a recording transport, using realistic print-key
    lengths (a real key looks like ``"182.00-1-8.2"``; this uses slightly longer ones to
    stay conservative). Every key must still be covered, in exactly one request, and every
    request's URL must stay under a safe length.
    """
    from mip_ingest.feeds.parcel import ParcelFeedAdapter
    from mip_orchestrator.cli import data_in

    refs = sorted({f"{100 + i}.00-1-{i % 99}.100" for i in range(124)})
    transport = _RecordingParcelTransport()
    seen: list[str] = []

    class Deeds:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def pull(self, window: Any) -> Any:
            return SimpleNamespace(
                payload=[{"printKey": ref, "swisCd": "992800"} for ref in refs],
                row_count=len(refs),
                vault_path="synthetic-vault",
            )

    class Parcels(ParcelFeedAdapter):
        def __init__(self, *, parcel_refs: list[str], **kwargs: Any) -> None:
            super().__init__(vault=env.vault, parcel_refs=parcel_refs, transport=transport)
            seen.extend(self.parcel_refs)

    env.foundation.runtime = SimpleNamespace(
        deed_feed="deed", parcel_feed="parcel", territorial_ingest="ingest"
    )
    monkeypatch.setattr(data_in, "build_foundation", lambda **_: env.foundation)
    monkeypatch.setattr(
        data_in,
        "load_entrypoint",
        lambda name: {"deed": Deeds, "parcel": Parcels, "ingest": None}[name],
    )
    out = io.StringIO()
    assert (
        main(
            [
                "ingest",
                "--source",
                "deeds",
                "--window",
                "2026-01",
                "--vault-only",
                "--min-consideration",
                "1",
                "--with-parcels",
            ],
            out=out,
        )
        == 0
    )

    assert len(transport.urls) > 1, "124 keys must be split across more than one request"
    assert sorted(seen) == refs, "every key covered, exactly once, across all batches"
    for url in transport.urls:
        assert len(url) < 2000, f"request URL is {len(url)} characters: {url}"


@pytest.mark.parametrize(
    "owner,expected",
    [
        ("Example Jane A Jr & John", True),
        ("Example Jane & Other John", False),
        ("Example Jane John", False),
        ("Example John & Jane", True),
    ],
)
def test_roll_only_address_spouse_and_apply(
    env: SimpleNamespace, owner: str, expected: bool
) -> None:
    profile = member(env, spouse="John Example")
    capture(env, owner=owner)
    for path in (env.foundation.paths.vault_dir / "county_deeds_area").glob("*/*.json"):
        path.unlink()
    rows, _ = propose()
    assert len(rows) == 1
    row = rows[0]
    assert row["origin"] == "roll"
    assert row["mailing_street"] == "10 Main Street"
    assert row["mailing_town"] == "Albany, NY"
    assert row["parcel_key"] == "sale-1" and row["roll_year"] == "2026"
    assert ("spouse also on title" in row["flags"]) is expected
    assert "added: 2" in apply()
    assert "added: 0" in apply()
    assert all(
        "parcel sale-1, Alderbrook; roll 2026" in a.origin_ref
        for a in env.store.research_anchors_for_profile(ProfileId(profile))
    )


def test_spouse_flag_not_carried_to_a_different_parcels_sale_row(env: SimpleNamespace) -> None:
    """The member bought an Alderbrook parcel alone, and separately owns a Coopersfield parcel
    jointly with her recorded spouse at the same mailing address. The retained sale row
    describes the Alderbrook parcel, so it must not say the spouse is on that title (#835)."""
    member(env, spouse="John Example")
    capture(env, transaction="sale-1", owner="Example Jane", town="Alderbrook")
    joint_parcel = {
        "features": [
            {
                "attributes": {
                    "PRINT_KEY": "sale-2",
                    "COUNTY_NAME": "Larkspur",
                    "MUNI_NAME": "Coopersfield",
                    "PRIMARY_OWNER": "Example Jane & John",
                    "MAIL_ADDR": "10 Main Street",
                    "MAIL_CITY": "Albany",
                    "MAIL_STATE": "NY",
                    "ROLL_YR": 2026,
                }
            }
        ]
    }
    env.vault.store(
        json.dumps(joint_parcel).encode(), source_id="nys_parcel_area", filename="joint.json"
    )
    rows, _ = propose()
    proposed = [row for row in rows if row["section"] == "proposed"]
    assert len(proposed) == 1
    assert proposed[0]["origin"] == "sale"
    assert proposed[0]["property_town"] == "Alderbrook"
    assert "spouse also on title" not in proposed[0]["flags"]


def test_spouse_flag_not_carried_to_a_different_parcels_roll_row(env: SimpleNamespace) -> None:
    """The same case with no sale: two roll rows share a mailing address, and only the
    parcel that is actually jointly owned may say the spouse is on title (#835)."""
    member(env, spouse="John Example")
    features = [
        {
            "attributes": {
                "PRINT_KEY": key,
                "COUNTY_NAME": "Larkspur",
                "MUNI_NAME": town,
                "PRIMARY_OWNER": owner,
                "MAIL_ADDR": "10 Main Street",
                "MAIL_CITY": "Albany",
                "MAIL_STATE": "NY",
                "ROLL_YR": 2026,
            }
        }
        for key, town, owner in (
            ("sole", "Alderbrook", "Example Jane"),
            ("joint", "Coopersfield", "Example Jane & John"),
        )
    ]
    env.vault.store(
        json.dumps({"features": features}).encode(),
        source_id="nys_parcel_area",
        filename="roll.json",
    )
    rows, _ = propose()
    assert len(rows) == 1
    assert ("spouse also on title" in rows[0]["flags"]) is (rows[0]["parcel_key"] == "joint")


def test_sale_and_roll_same_address_once(env: SimpleNamespace) -> None:
    member(env, spouse="John Example")
    capture(env, owner="Example Jane & John")
    capture(env, transaction="sale-2", owner="Example Jane & John")
    rows, _ = propose()
    assert len(rows) == 1
    assert rows[0]["origin"] == "sale"
    assert "spouse also on title" in rows[0]["flags"]


@pytest.mark.parametrize(
    "owner,town,county,name",
    [
        ("Example Janet", "Alderbrook", "Larkspur", "Jane Example"),
        ("Example Mary Jane", "Alderbrook", "Larkspur", "Jane Example"),
        ("Example Jane", "Pinehurst", "Larkspur", "Jane Example"),
        ("Example Jane", "Alderbrook", "Other", "Jane Example"),
        # The owner's middle name stands in for the member's first name (#835 review).
        ("Smith James Thomas", "Alderbrook", "Larkspur", "Thomas James"),
        # Another surname sits in front of the buyer's own surname/first-name pair.
        ("Smith Example Jane", "Alderbrook", "Larkspur", "Jane Example"),
        # Both sides have a middle name/name, and they conflict.
        ("Example Jane Marie", "Alderbrook", "Larkspur", "Jane Anne Example"),
        # Both sides have a middle initial, and they conflict.
        ("Example Jane B", "Alderbrook", "Larkspur", "Jane A Example"),
    ],
)
def test_roll_rejects_wrong_name_or_area(
    env: SimpleNamespace, owner: str, town: str, county: str, name: str
) -> None:
    member(env, name)
    capture(env, owner=owner, town=town, county=county)
    for path in (env.foundation.paths.vault_dir / "county_deeds_area").glob("*/*.json"):
        path.unlink()
    assert propose()[0] == []


def test_roll_two_word_surname_still_matches(env: SimpleNamespace) -> None:
    """Words before the surname that belong to the member's own name still match — a
    two-word surname such as "Van Buren"."""
    member(env, "Martin Van Buren")
    capture(env, owner="Van Buren Martin")
    for path in (env.foundation.paths.vault_dir / "county_deeds_area").glob("*/*.json"):
        path.unlink()
    rows, _ = propose()
    assert len(rows) == 1
    assert rows[0]["mailing_town"] == "Albany, NY"
    assert rows[0]["mailing_street"] == "10 Main Street"


@pytest.mark.parametrize(
    "name,owner",
    [
        ("Jane Anne Example", "Example Jane Anne"),  # equal middle names
        ("Jane A Example", "Example Jane A"),  # equal middle initials
        ("Jane A Example", "Example Jane Anne"),  # member's initial is the owner's initial
        ("Jane Anne Example", "Example Jane A"),  # owner's initial is the member's initial
        ("Jane A Example", "Example Jane"),  # only the member has a middle initial
        ("Jane Anne Example", "Example Jane"),  # only the member has a middle name
    ],
)
def test_roll_agreeing_middle_names_still_match(
    env: SimpleNamespace, name: str, owner: str
) -> None:
    """A middle name/initial on only one side, or on both sides agreeing (equal, or one is
    the other's initial), still matches."""
    member(env, name)
    capture(env, owner=owner)
    for path in (env.foundation.paths.vault_dir / "county_deeds_area").glob("*/*.json"):
        path.unlink()
    rows, _ = propose()
    assert len(rows) == 1
    assert rows[0]["mailing_town"] == "Albany, NY"


@pytest.mark.parametrize("count", [0, 4, 5])
def test_roll_paging_and_capture_only(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    from urllib.parse import urlencode

    from mip_ingest.feeds.parcel import ParcelFeedAdapter
    from mip_orchestrator.cli import data_in

    requests: list[dict[str, Any]] = []

    class Transport:
        def get_json(self, url: str, params: dict[str, Any]) -> Any:
            requests.append(dict(params))
            assert len(url + "?" + urlencode(params)) < 2000
            offset = int(params["resultOffset"])
            size = int(params["resultRecordCount"])
            return {
                "features": [
                    {"attributes": {"PRINT_KEY": str(i)}}
                    for i in range(offset, min(offset + size, count))
                ],
                "exceededTransferLimit": offset + size < count,
            }

    class Parcels(ParcelFeedAdapter):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs, transport=Transport(), page_size=2)

    def foundation(**kwargs: Any) -> Any:
        assert kwargs.get("store") is not None, "capture must bypass database initialization"
        return env.foundation

    env.foundation.runtime = SimpleNamespace(parcel_feed="parcel")
    monkeypatch.setattr(data_in, "build_foundation", foundation)
    monkeypatch.setattr(data_in, "load_entrypoint", lambda name: {"parcel": Parcels}[name])
    before = copy.deepcopy(
        {k: v for k, v in vars(env.store).items() if isinstance(v, (dict, list, set))}
    )
    assert main(["ingest", "--source", "parcels-roll"], out=io.StringIO()) == 2
    assert not requests
    assert main(["ingest", "--source", "parcels-roll", "--vault-only"], out=io.StringIO()) == 0
    assert {k: v for k, v in vars(env.store).items() if isinstance(v, (dict, list, set))} == before
    pages = [
        json.loads(env.vault.read(p))
        for p in (env.foundation.paths.vault_dir / "nys_parcel_area").glob("*/*.json")
    ]
    assert sorted(int(f["attributes"]["PRINT_KEY"]) for p in pages for f in p["features"]) == list(
        range(count)
    )
    assert [int(r["resultOffset"]) for r in requests] == list(range(0, max(count, 1), 2))
    assert all(r["orderByFields"] == "OBJECTID" for r in requests)
    where = requests[0]["where"]
    assert "COUNTY_NAME = 'Larkspur'" in where and "MUNI_NAME IN" in where
    assert "Brackett, Village" in where and "Pinehurst" not in where
    assert all(town in where for town in env.foundation.config.territorial.catchment_municipalities)


def test_existing_sale_review_format_still_applies(env: SimpleNamespace) -> None:
    member(env)
    capture(env)
    rows, _ = propose()
    with Path("out/review.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=COLUMNS[:-3], extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    assert "added: 2" in apply()
    assert "added: 0" in apply()


@pytest.mark.parametrize(
    "change", [{"buyer_name": "Example Janet"}, {"parcel_key": ""}, {"roll_year": ""}]
)
def test_roll_apply_validates_name_and_citation(
    env: SimpleNamespace, change: dict[str, str]
) -> None:
    profile = member(env)
    capture(env)
    for path in (env.foundation.paths.vault_dir / "county_deeds_area").glob("*/*.json"):
        path.unlink()
    rows, _ = propose()
    rows[0].update(change)
    with Path("out/review.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    from mip_orchestrator.cli.property_matches import apply_review

    with pytest.raises(ValueError, match="invalid property review row"):
        apply_review(
            env.store, Path("out/review.csv"), operator="operator@example.test", decision_ref="#819"
        )
    assert not env.store.research_anchors_for_profile(ProfileId(profile))


def test_no_spouse_flag_without_recorded_spouse(env: SimpleNamespace) -> None:
    member(env)
    capture(env, owner="Example Jane & John")
    rows, _ = propose()
    assert "spouse also on title" not in rows[0]["flags"]


def test_roll_owner_matching_two_member_names_keeps_conflict_flag(env: SimpleNamespace) -> None:
    member(env, "Jane Example")
    member(env, "Jane A Example", index=2)
    capture(env, owner="Example Jane A")
    rows, _ = propose()
    assert len(rows) == 2
    assert all("buyer matches several members" in row["flags"] for row in rows)
