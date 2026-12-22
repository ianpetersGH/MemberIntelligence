"""Public-record area-pull adapters and the territorial write pipeline (Phase 4.1)."""

from .deeds import DeedFeedAdapter
from .parcel import ParcelFeedAdapter
from .territorial import AddressBackfillReport, TerritorialIngest, backfill_addresses
from .transport import CassetteTransport, JsonPostTransport, JsonTransport, UrllibTransport

__all__ = [
    "AddressBackfillReport",
    "CassetteTransport",
    "DeedFeedAdapter",
    "JsonPostTransport",
    "JsonTransport",
    "ParcelFeedAdapter",
    "TerritorialIngest",
    "UrllibTransport",
    "backfill_addresses",
]
