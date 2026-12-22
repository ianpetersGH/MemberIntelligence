"""Wealth-resolvability bias reporting, always separated by consideration band."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from mip_contracts.config import AppConfig, EntityResolutionConfig
from mip_contracts.entity_resolution import DeedInstrument, Resolution
from mip_contracts.enums import EntityTier
from mip_contracts.ingest import TerritorialDeedRecord

from .resolver import EntityResolver, EntityRouteReader, StoreEntityRecordSource, _NoHypotheses


@dataclass(frozen=True)
class ResolutionObservation:
    instrument: DeedInstrument
    resolution: Resolution
    #: Territorial staging retains a categorical consideration band, not the raw amount.
    price_band: str | None = None


@dataclass(frozen=True)
class PriceBandResolution:
    price_band: str
    attempted: int
    confirmed: int
    probable: int
    unresolved: int
    resolution_rate: float
    #: Ordered counts keep route provenance beside each price band without a blended total.
    route_hits: tuple[tuple[str, int], ...] = ()


def consideration_band(
    consideration: float | None, config: EntityResolutionConfig | None = None
) -> str:
    settings = config or EntityResolutionConfig()
    if consideration is None or consideration < 0:
        return "undisclosed"
    for index, band in enumerate(settings.price_bands):
        # The deed vocabulary treats <=$100 as nominal and every monetary band after it
        # as half-open (`floor <= amount < next floor`).
        if band.upper_bound is None or (
            consideration <= band.upper_bound if index == 0 else consideration < band.upper_bound
        ):
            return band.label
    raise AssertionError("entity-resolution price bands need an open final band")


def resolution_report(
    observations: Iterable[ResolutionObservation],
    config: EntityResolutionConfig | None = None,
) -> list[PriceBandResolution]:
    """Return one row per observed band and deliberately no blended/overall row."""
    settings = config or EntityResolutionConfig()
    grouped: dict[str, list[Resolution]] = defaultdict(list)
    for observation in observations:
        band = observation.price_band or consideration_band(
            observation.instrument.consideration, settings
        )
        grouped[band].append(observation.resolution)
    order = [band.label for band in settings.price_bands] + ["undisclosed"]
    rows: list[PriceBandResolution] = []
    for band in order:
        resolutions = grouped.get(band, [])
        if not resolutions:
            continue
        confirmed = sum(item.tier is EntityTier.confirmed for item in resolutions)
        probable = sum(item.tier is EntityTier.probable for item in resolutions)
        unresolved = sum(item.tier is EntityTier.unresolved for item in resolutions)
        route_counts = {route: 0 for route in settings.route_chain}
        for resolution in resolutions:
            for evidence in resolution.corroborations:
                if evidence.route in route_counts:
                    route_counts[evidence.route] += 1
        # ASSUMPTION(Phase 4.3): "resolution rate" is unspecified. Count both tiered
        # outcomes (Confirmed + Probable) as resolved while exposing the tier counts on the
        # same row; consumers can still derive the Confirmed-only rate without blending
        # price bands.
        rows.append(
            PriceBandResolution(
                price_band=band,
                attempted=len(resolutions),
                confirmed=confirmed,
                probable=probable,
                unresolved=unresolved,
                resolution_rate=(confirmed + probable) / len(resolutions),
                route_hits=tuple(route_counts.items()),
            )
        )
    return rows


def render_resolution_report(rows: Iterable[PriceBandResolution]) -> str:
    """Text operator report; there is intentionally no total or blended footer."""
    header = "price_band attempted confirmed probable unresolved resolution_rate route_hits"
    body = [
        f"{row.price_band} {row.attempted} {row.confirmed} {row.probable} "
        f"{row.unresolved} {row.resolution_rate:.1%} "
        + ",".join(f"{route}={hits}" for route, hits in row.route_hits)
        for row in rows
    ]
    return "\n".join([header, *body])


def stored_resolution_report(
    *,
    store: EntityRouteReader,
    config: AppConfig | EntityResolutionConfig,
    vault_reader: Callable[[str | Path], bytes] | None = None,
) -> list[PriceBandResolution]:
    """Read the landed territorial rows into a zero-model, zero-write entity report."""
    settings = config.entity_resolution if isinstance(config, AppConfig) else config
    resolver = EntityResolver(
        source=StoreEntityRecordSource(store, vault_reader=vault_reader),
        store=store,
        research=_NoHypotheses(),
        config=settings,
    )
    observations = [
        ResolutionObservation(
            instrument=_instrument(row),
            resolution=resolver.inspect(row.grantee_name, _instrument(row)),
            price_band=row.consideration_band,
        )
        for row in store.read_territorial_deeds()
        if row.grantee_kind == "entity"
    ]
    return resolution_report(observations, settings)


def _instrument(row: TerritorialDeedRecord) -> DeedInstrument:
    return DeedInstrument(
        deed_id=row.deed_id,
        instrument_id=row.instrument_ref,
        grantee_name=row.grantee_name,
        parcel_id=row.parcel_ref,
        recorded_on=row.recorded_on,
    )


__all__ = [
    "PriceBandResolution",
    "ResolutionObservation",
    "consideration_band",
    "render_resolution_report",
    "resolution_report",
    "stored_resolution_report",
]
