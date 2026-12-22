"""Config-named territorial services for the CLI's process-boundary tests."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from mip_ingest.feeds import DeedFeedAdapter, ParcelFeedAdapter

NOW = datetime(2026, 2, 1, tzinfo=UTC)
BASE_URL = "https://phase41-fixture.invalid"
INSTRUMENT = "2050516040"


class FixtureTransport:
    def post_json(self, url: str, body: dict[str, Any]) -> Any:
        if url == f"{BASE_URL}/SALESWEBUC/fetchSalesWebData":
            return {
                "status": "success",
                "app": {
                    "data": {
                        "oServiceResponse": {
                            "status": "SUCCESS",
                            "fullLength": 1,
                            "salesWebList": [
                                {
                                    "saleTranNmbr": INSTRUMENT,
                                    "saleDt": "2026-01-12T05:00:00Z[UTC]",
                                    "salePriceAmt": 1_500_000,
                                    "buyerFirstName": "Phase",
                                    "buyerLastName": "Fortyone Example",
                                    "swisCd": "992800",
                                    "printKey": "P-CLI-41",
                                    "stNmbr": "41",
                                    "stName": "FIXTURE RIDGE RD",
                                    "bookNmbr": 2026,
                                    "pageNmbr": 41,
                                }
                            ],
                        }
                    }
                },
            }
        raise AssertionError(f"unexpected fixture request: {url} {body}")

    def get_json(self, url: str, params: dict[str, str]) -> Any:
        if url.endswith("/MapServer/1/query"):
            return {
                "features": [
                    {
                        "attributes": {
                            "PRINT_KEY": "P-CLI-41",
                            "MUNI_NAME": "Alderbrook",
                            "PRIMARY_OWNER": "Phase Fortyone Example",
                            "ROLL_YR": 2026,
                            "LOC_STREET": "41 Fixture Ridge Road",
                            "LOC_CITY": "Alderbrook",
                            "LOC_ZIP": "00041",
                            "MAIL_ADDR": "41 Fixture Ridge Road",
                            "MAIL_CITY": "Alderbrook",
                            "MAIL_STATE": "NY",
                            "MAIL_ZIP": "00041",
                        },
                        "geometry": {"x": -100.25, "y": 40.31},
                    }
                ]
            }
        raise AssertionError(f"unexpected fixture request: {url} {params}")


def deed_feed(*, vault: Any, config: Any) -> DeedFeedAdapter:
    return DeedFeedAdapter(
        vault=vault,
        config=config,
        transport=FixtureTransport(),
        base_url=BASE_URL,
        now=lambda: NOW,
    )


def parcel_feed(*, vault: Any, parcel_refs: Any) -> ParcelFeedAdapter:
    return ParcelFeedAdapter(
        vault=vault,
        parcel_refs=parcel_refs,
        transport=FixtureTransport(),
        now=lambda: NOW,
    )


def llm_must_not_build(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("mip ingest crossed the Foundation boundary and constructed an LLM")


__all__ = ["INSTRUMENT", "deed_feed", "llm_must_not_build", "parcel_feed"]
