"""Attended property-name review; raw captures in, operator anchors out (#824)."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.enums import PersonKind
from mip_contracts.name_forms import SUFFIXES, name_tokens, parse_name
from mip_contracts.person_profile import ProfileResearchPosture
from mip_contracts.research_anchor import AnchorClass

from ..composition import build_foundation
from ..entrypoints import load_entrypoint
from .resume import append_operator_anchor, operator_anchor

COLUMNS = (
    "profile_id",
    "member_name",
    "buyer_name",
    "sale_date",
    "property_town",
    "property_street",
    "mailing_town",
    "mailing_street",
    "transaction_number",
    "flags",
    "section",
    "origin",
    "parcel_key",
    "roll_year",
)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _owner_tokens(value: str) -> tuple[str, ...]:
    """Word-order-preserving, suffix-trimmed tokens; may be a single word (a bare given
    name in a joint-owner segment), unlike :func:`_name`."""
    if re.search(r"[\d_]", value):
        return ()
    parts = tuple(
        token
        for word in re.findall(r"[^\W\d_]+(?:[-'’][^\W\d_]+)*\.?", value)
        for token in sorted(name_tokens(word))
    )
    while parts and parts[-1] in SUFFIXES:
        parts = parts[:-1]
    return parts


def _name(value: str) -> tuple[str, ...]:
    # Retain order and all middle tokens: this is stricter than research's attested matching.
    parts = _owner_tokens(value)
    return parts if len(parts) >= 2 else ()


def _town_key(value: Any) -> str:
    """The parcel roll and the sales feed name the Town of Brackett's parts differently: the
    roll writes "Brackett, Village" for parcels inside the Village of Brackett, while SalesWeb
    stamps every Town-of-Brackett SWIS code (992200, 992202, 992280; config.yaml catchment)
    "Brackett" (verified against the live NYS parcel service, 2026-09). Treat that family as
    one town for this join only. The roll already writes Village-of-Coopersfield parcels
    "Coopersfield", agreeing with SalesWeb's 992205, so it is untouched.
    """
    town = _text(value).casefold()
    return "brackett" if town in {"brackett", "brackett, village"} else town


def _middle_agrees(buyer_middle: str, owner_middle: str) -> bool:
    """Whether two middle names/initials from opposite sides agree.

    Equal words agree, as does a single-letter initial against a word it is the initial
    of. Anything else — including two different initials — disagrees.
    """
    if buyer_middle == owner_middle:
        return True
    if len(buyer_middle) == 1:
        return owner_middle.startswith(buyer_middle)
    if len(owner_middle) == 1:
        return buyer_middle.startswith(owner_middle)
    return False


def _owner_matches(owner: str, buyer_key: tuple[str, ...]) -> bool:
    """Whether a parcel roll's owner text agrees with a buyer's :func:`_name` key.

    The roll writes owners surname first ("Example Jane", "Tolliver Warren J") and joint
    owners as "A & B", where B may be a bare given name sharing A's surname ("Example Jane
    & John" means Jane Example and John Example). A roll name agrees with the buyer when,
    within one owner segment, the buyer's surname is directly followed by the buyer's first
    name, ignoring suffixes such as "Jr" wherever the roll puts them. Any words before that
    surname must themselves be tokens of the buyer's own name — this still matches a
    two-word surname such as "Van Buren", but rejects another person's surname floating in
    front of it, as in "Smith James Thomas" for buyer "Thomas James". The word immediately
    after the first name, if either side has one, is the middle name/initial slot: a slot
    missing on only one side never blocks a match, but when both sides have one they must
    agree (equal, or one is the other's initial) — so the owner's middle name can never
    stand in for the buyer's first name, and conflicting middle names/initials on both sides
    never match. A joint owner with a surname of their own never matches.
    """
    if len(buyer_key) < 2:
        return False
    surname, given = buyer_key[-1], buyer_key[0]
    buyer_middle = buyer_key[1:-1]
    segments = [
        words
        for part in owner.split("&")
        if (words := tuple(t for t in _owner_tokens(part) if t not in SUFFIXES))
    ]
    for index, segment in enumerate(segments):
        if index and len(segment) == 1:
            segment = (segments[0][0], *segment)
        for position, (left, right) in enumerate(zip(segment, segment[1:], strict=False)):
            if left != surname or right != given:
                continue
            if any(word not in buyer_key for word in segment[:position]):
                continue
            owner_middle = segment[position + 2] if position + 2 < len(segment) else None
            if buyer_middle and owner_middle and not _middle_agrees(buyer_middle[0], owner_middle):
                continue
            return True
    return False


def _initial_match(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    return bool(
        left
        and right
        and left[1:] == right[1:]
        and left[0][0] == right[0][0]
        and (len(left[0]) == 1 or len(right[0]) == 1)
    )


def review_path(value: str) -> Path:
    path = Path(value).resolve()
    if not path.is_relative_to(Path("out").resolve()) or path.suffix.lower() != ".csv":
        raise ValueError("property review files must be CSV files inside out/")
    return path


def _captures(foundation: Any, source: str) -> list[Any]:
    vault = foundation.vault()
    records = []
    for path in sorted((foundation.paths.vault_dir / source).glob("*/*.json")):
        try:
            records.append(json.loads(vault.read(path)))
        except (ValueError, OSError):
            raise ValueError("could not read a captured property artifact") from None
    return records


def propose(foundation: Any) -> list[dict[str, str]]:
    """Read captured deeds, parcel rolls and parked member profiles; perform no writes."""
    store = foundation.store
    members = []
    spouses = {}
    for posture in (ProfileResearchPosture.ambiguous, ProfileResearchPosture.thin):
        for profile in store.parked_profiles(posture=posture):
            person = store.person_by_id(profile.person_id)
            if person is not None and person.kind == PersonKind.member:
                members.append((profile, person.full_name, _name(person.full_name)))
                spouses[str(profile.profile_id)] = _name(person.spouse_name or "")

    # A print key alone is not unique across towns/counties. Never join on it alone.
    parcels: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    towns = {_town_key(t) for t in foundation.config.territorial.catchment_municipalities}
    for capture in _captures(foundation, "nys_parcel_area"):
        if not isinstance(capture, dict) or not isinstance(capture.get("features"), list):
            raise ValueError("invalid captured parcel response")
        for feature in capture["features"]:
            attrs = feature.get("attributes", {})
            if _text(attrs.get("COUNTY_NAME")).casefold() != "larkspur":
                continue
            key = (_text(attrs.get("PRINT_KEY")), _town_key(attrs.get("MUNI_NAME")))
            if key[0] and key[1] in towns:
                parcels[key].append(attrs)

    unwrap = load_entrypoint("mip_ingest.feeds.deeds:salesweb_rows")
    buyer_name = load_entrypoint("mip_ingest.feeds.deeds:buyer_name")
    buyer_is_entity = load_entrypoint("mip_ingest.feeds.deeds:buyer_is_entity")
    is_entity = load_entrypoint("mip_ingest.feeds.deeds:is_entity_grantee")
    street_address = load_entrypoint("mip_ingest.feeds.deeds:street_address")
    rows = []
    seen = set()
    # The parcel each sale row describes, keyed by row identity, so a roll row's flags are
    # only ever copied onto a sale row about the same parcel (#835).
    sale_parcel: dict[int, tuple[str, str]] = {}
    for capture in _captures(foundation, "county_deeds_area"):
        for sale in unwrap(capture):
            swis = _text(sale.get("swisCd"))
            town = foundation.config.territorial.municipality_for(swis)
            transaction = _text(sale.get("saleTranNmbr"))
            if not town or not swis.startswith("99") or not transaction or buyer_is_entity(sale):
                continue
            buyer = buyer_name(sale)
            buyer_key = _name(buyer)
            if not buyer_key:
                continue
            # Require current roll owner to match the buyer before attributing its mailing line.
            addresses = {
                (_text(p.get("MAIL_CITY")), _text(p.get("MAIL_STATE")), _text(p.get("MAIL_ADDR")))
                for p in parcels.get((_text(sale.get("printKey")), _town_key(town)), [])
                if _owner_matches(_text(p.get("PRIMARY_OWNER")), buyer_key)
            }
            if not addresses:
                addresses = {("", "", "")}
            for profile, member_name, member_key in members:
                exact = bool(
                    buyer_key == member_key and parse_name(buyer) and len(buyer_key[0]) > 1
                )
                initial = _initial_match(buyer_key, member_key)
                if not exact and not initial:
                    continue
                for city, state, street in sorted(addresses):
                    row = dict(
                        zip(
                            COLUMNS,
                            (
                                str(profile.profile_id),
                                member_name,
                                buyer,
                                _text(sale.get("saleDt"))[:10],
                                town,
                                street_address(sale) or "",
                                ", ".join(p for p in (city, state) if p) if city else "",
                                street,
                                transaction,
                                "",
                                "proposed" if exact else "initial_only",
                                "sale",
                                "",
                                "",
                            ),
                            strict=True,
                        )
                    )
                    signature = tuple(row.values())
                    if signature not in seen:
                        seen.add(signature)
                        rows.append(row)
                        sale_parcel[id(row)] = (_text(sale.get("printKey")), _town_key(town))
    roll_buyers: dict[tuple[str, str], set[str]] = defaultdict(set)
    for (parcel_key, _), records in parcels.items():
        for parcel in records:
            owner = _text(parcel.get("PRIMARY_OWNER"))
            if is_entity(owner):
                continue
            for profile, member_name, member_key in members:
                if (
                    not member_key
                    or len(member_key[0]) <= 1
                    or not parse_name(member_name)
                    or not _owner_matches(owner, member_key)
                ):
                    continue
                roll_buyers[(member_key[0], member_key[-1])].add(str(profile.profile_id))
                city = _text(parcel.get("MAIL_CITY"))
                state = _text(parcel.get("MAIL_STATE"))
                spouse = spouses[str(profile.profile_id)]
                joint = bool(
                    "&" in owner
                    and spouse
                    and spouse != member_key
                    and len(spouse[0]) > 1
                    and _owner_matches(owner, spouse)
                )
                rows.append(
                    {
                        "profile_id": str(profile.profile_id),
                        "member_name": member_name,
                        "buyer_name": owner,
                        "sale_date": "",
                        "property_town": _text(parcel.get("MUNI_NAME")),
                        "property_street": _text(parcel.get("LOC_STREET")),
                        "mailing_town": ", ".join(p for p in (city, state) if p) if city else "",
                        "mailing_street": _text(parcel.get("MAIL_ADDR")),
                        "transaction_number": "",
                        "flags": "spouse also on title" if joint else "",
                        "section": "proposed",
                        "origin": "roll",
                        "parcel_key": parcel_key,
                        "roll_year": _text(parcel.get("ROLL_YR")),
                    }
                )

    # Keep the latest sale citation when both sources supply the same address. Carry
    # joint-title evidence forward to the retained row — but only when both rows describe the
    # same parcel; a shared mailing address is not enough, since one member can own one
    # parcel alone and a different parcel jointly at the same address (#835).
    def parcel_of(row: dict[str, str]) -> tuple[str, str] | None:
        if row["origin"] == "sale":
            return sale_parcel.get(id(row))
        return (row["parcel_key"], _town_key(row["property_town"]))

    distinct: dict[tuple[str, ...], dict[str, str]] = {}
    for row in sorted(
        rows,
        key=lambda r: (r["origin"] == "sale", r["sale_date"], r["transaction_number"]),
        reverse=True,
    ):
        signature = (
            row["profile_id"],
            row["section"],
            *(" ".join(row[c].casefold().split()) for c in ("mailing_town", "mailing_street")),
        )
        kept = distinct.get(signature)
        if kept is None:
            distinct[signature] = row
        elif row["flags"] and parcel_of(kept) == parcel_of(row):
            kept["flags"] = row["flags"]
    rows = list(distinct.values())
    buyers: dict[tuple[str, ...], set[str]] = defaultdict(set)
    addresses_by_member: dict[str, set[tuple[str, ...]]] = defaultdict(set)
    for row in rows:
        if row["section"] == "proposed":
            buyers[_name(row["member_name"])].add(row["profile_id"])
            if row["mailing_town"] or row["mailing_street"]:
                addresses_by_member[row["profile_id"]].add(
                    tuple(
                        " ".join(row[column].casefold().split())
                        for column in ("mailing_town", "mailing_street")
                    )
                )
    for row in rows:
        flags = [row["flags"]] if row["flags"] else []
        member_key = _name(row["member_name"])
        if len(buyers[member_key]) > 1 or (
            member_key and len(roll_buyers[(member_key[0], member_key[-1])]) > 1
        ):
            flags.append("buyer matches several members")
        if len(addresses_by_member[row["profile_id"]]) > 1:
            flags.append("member matched to different mailing addresses")
        if not row["mailing_town"] or not row["mailing_street"]:
            flags.append("mailing address incomplete or unavailable")
        row["flags"] = "; ".join(flags)
    return sorted(
        rows,
        key=lambda r: (
            r["section"] != "proposed",
            r["profile_id"],
            r["sale_date"],
            r["transaction_number"],
            r["mailing_town"],
            r["mailing_street"],
        ),
    )


def apply_review(store: Any, path: Path, *, operator: str, decision_ref: str) -> int:
    """Validate the whole review before appending any anchors; retries are store-idempotent."""
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", operator) or not decision_ref.strip():
        raise ValueError("apply requires an operator email and a decision reference")
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames not in (list(COLUMNS), list(COLUMNS[:-3])):
            raise ValueError("review CSV columns do not match the property-matches format")
        rows = list(reader)
        if reader.fieldnames == list(COLUMNS[:-3]):
            for row in rows:
                row.update(origin="sale", parcel_key="", roll_year="")
    anchors = []
    for number, row in enumerate(rows, start=2):
        try:
            if None in row or any(value is None for value in row.values()):
                raise ValueError("invalid row")
            if row["section"] == "initial_only":
                continue
            if row["section"] != "proposed" or row["origin"] not in {"sale", "roll"}:
                raise ValueError("invalid proposal")
            roll = row["origin"] == "roll"
            if roll:
                if not row["parcel_key"].strip() or not re.fullmatch(r"\d{4}", row["roll_year"]):
                    raise ValueError("missing roll citation")
                # Print keys repeat across towns, so the citation names the town too.
                citation = (
                    f"NYS parcel {row['parcel_key'].strip()}, {row['property_town'].strip()};"
                    f" roll {row['roll_year']}"
                )
            else:
                if not row["transaction_number"].strip():
                    raise ValueError("missing sale citation")
                citation = f"SalesWeb transaction {row['transaction_number'].strip()}"
            person_profile = store.profile(row["profile_id"])
            if person_profile is None:
                raise ValueError("missing profile")
            person = store.person_by_id(person_profile.person_id)
            key = _name(row["member_name"] if roll else row["buyer_name"])
            if (
                person is None
                or person.kind != PersonKind.member
                or not key
                or len(key[0]) == 1
                or key != _name(person.full_name)
                or key != _name(row["member_name"])
                or (roll and not _owner_matches(row["buyer_name"], key))
            ):
                raise ValueError("name mismatch")
            if not row["mailing_town"].strip() or not row["mailing_street"].strip():
                raise ValueError("mailing town and street are required")
            for column, anchor_class in (
                ("mailing_town", AnchorClass.municipality),
                ("mailing_street", AnchorClass.street_address),
            ):
                anchors.append(
                    operator_anchor(
                        store,
                        argparse.Namespace(
                            profile=row["profile_id"],
                            anchor_class=anchor_class,
                            value=row[column],
                            operator=operator,
                            decision_ref=f"{decision_ref.strip()}; {citation}; captured parcel mailing address",
                        ),
                    )
                )
        except (ValueError, TypeError):
            raise ValueError(
                f"invalid property review row {number}; check profile, full names and mailing fields"
            ) from None
    added = 0
    with store.transaction():
        for anchor in anchors:
            existing = {a.anchor_id for a in store.research_anchors_for_profile(anchor.profile_id)}
            append_operator_anchor(store, anchor)
            added += anchor.anchor_id not in existing
    return added


def cmd_property_matches(args: argparse.Namespace, out: TextIO) -> int:
    if args.propose and not args.output:
        raise ValueError("propose requires --output out/<file>.csv")
    path = review_path(args.output if args.propose else args.apply)
    if args.propose and (args.operator or args.decision_ref):
        raise ValueError("operator and decision reference are apply-only")
    if not args.propose and (not args.operator or not args.decision_ref or args.output):
        raise ValueError("apply requires --operator and --decision-ref, without --output")
    foundation = build_foundation(config_path=args.config)
    if args.propose:
        if path.exists():
            raise ValueError("review output already exists; choose a new file in out/")
        rows = propose(foundation)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        proposed = sum(row["section"] == "proposed" for row in rows)
        print(
            f"Proposed matches: {proposed}; initial-only (not proposed): {len(rows) - proposed}. Database writes: 0.",
            file=out,
        )
    else:
        added = apply_review(
            foundation.store, path, operator=args.operator, decision_ref=args.decision_ref
        )
        print(f"Operator details added: {added}.", file=out)
    return 0
