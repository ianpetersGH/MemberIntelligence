"""The catchment's SWIS shape (issue #84).

The catchment stopped being a list of names when the transfer feed turned out to address
municipalities by six-digit SWIS code. These tests pin the two properties that make the
pairing worth having: that one list serves as both the request filter and the code-to-name
map, and that an unrecognised code is answered with ``None`` rather than a guess.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from mip_contracts.config import CatchmentMunicipality, TerritorialConfig


def test_the_default_catchment_is_the_default_towns() -> None:
    config = TerritorialConfig()
    assert set(config.catchment_municipalities) == {
        "Millbrae",
        "Brackett",
        "Fallowdale",
        "Stonewick",
        "Coopersfield",
        "Alderbrook",
    }


def test_coopersfield_is_addressable_because_a_brackett_query_returns_it() -> None:
    """The reason the village codes are listed at all.

    A Town of Brackett request is inclusive, but every row comes back stamped with a
    subdivision code. Without these three entries a Coopersfield transfer would arrive
    with no municipality this config could name.
    """
    config = TerritorialConfig()
    assert config.municipality_for("992202") == "Brackett"
    assert config.municipality_for("992205") == "Coopersfield"
    assert config.municipality_for("992280") == "Brackett"


def test_an_out_of_catchment_code_is_answered_with_none_and_never_a_guess() -> None:
    # 995600 is Harrowgate — a Larkspur County town, deliberately outside the catchment.
    assert TerritorialConfig().municipality_for("995600") is None
    assert TerritorialConfig().municipality_for("") is None


def test_the_request_filter_is_deduplicated_and_ordered() -> None:
    config = TerritorialConfig(
        catchment=[
            CatchmentMunicipality(swis="992800", name="Alderbrook"),
            CatchmentMunicipality(swis="992800", name="Alderbrook"),
            CatchmentMunicipality(swis="994800", name="Millbrae"),
        ]
    )
    assert config.catchment_swis_codes == ("992800", "994800")
    assert config.catchment_municipalities == ("Alderbrook", "Millbrae")


def test_several_codes_may_share_one_municipality_name() -> None:
    """Village, part-of-town and town all resolve to "Brackett" — that is not a duplicate."""
    config = TerritorialConfig()
    brackett = [entry.swis for entry in config.catchment if entry.name == "Brackett"]
    assert brackett == ["992200", "992202", "992280"]
    # ...but the name list collapses them, because a report says "Brackett" once.
    assert config.catchment_municipalities.count("Brackett") == 1


@pytest.mark.parametrize("bad", ["99280", "9928000", "99280A", "", "Alderbrook"])
def test_a_swis_code_that_is_not_six_digits_is_rejected(bad: str) -> None:
    with pytest.raises(ValidationError):
        CatchmentMunicipality(swis=bad, name="Alderbrook")


def test_a_municipality_must_carry_a_name() -> None:
    with pytest.raises(ValidationError):
        CatchmentMunicipality(swis="992800", name="")


def test_the_catchment_rejects_an_unknown_key() -> None:
    with pytest.raises(ValidationError):
        CatchmentMunicipality(swis="992800", name="Alderbrook", county="Larkspur")
