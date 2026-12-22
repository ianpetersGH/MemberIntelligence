"""Generated, labelled synthetic scan corpora for the gated co-presence proof.

Every corpus here is synthetic by construction: the scans are written in this file, not
exported from anywhere, and the engine writes their edges at fixture scope. That boundary
matters more than usual. A synthetic proof establishes *algorithm mechanics* — that
congestion normalisation defeats a base-rate trap, that a single-day guest is not a tie —
and establishes nothing whatsoever about real media integrity, timestamp granularity,
retention or privacy basis. Those are Phase 9.3's four gates, and a negative answer there
closes co-presence without touching the core graph.

Each corpus carries **background traffic** at a busy gate. That is not decoration: the
congestion correction divides by each party's base rate, so a corpus in which the only
people who exist are the pair under test has no base rate to speak of and would pass or
fail for reasons that have nothing to do with the algorithm.

The cases the spec requires each get their own corpus, so a failing test names the
mechanism that broke:

* :func:`unresolved_media_corpus` — unmapped media, and a shared/transferable family pass;
* :func:`congestion_corpus` — a busy gate where naive co-scan counting invents edges;
* :func:`persistence_corpus` — a single-day guest beside a multi-day persistent pair; and
* :func:`cross_season_corpus` / :func:`single_season_corpus` — the recurrence pair and its
  same-season control, which differ *only* in how the days are distributed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mip_contracts.copresence_input import (
    CoPresenceCorpus,
    CoPresenceMediaResolution,
    CoPresenceScanRecord,
)
from mip_contracts.ids import HouseholdId, PersonId

from .inputs import GraphInputs, graph_inputs_from_copresence_corpus

#: A fixed instant so every corpus is byte-reproducible. Mid-January, deep in a season.
CORPUS_EPOCH = datetime(2026, 1, 12, 15, 0, tzinfo=UTC)

#: The busy gate that supplies base rates, and the quiet gate where a real pair meets.
BUSY_GATE = "gate-summit"
QUIET_GATE = "gate-base"

#: Days of solo background traffic at the busy gate. Each day is one occupied bucket with
#: one person in it, so the background contributes base rate and never a pair.
BACKGROUND_DAYS = 18


class _Builder:
    """Deterministic scan-record accumulator. Ids are positional, so corpora reproduce.

    Builds :class:`~mip_contracts.copresence_input.CoPresenceScanRecord` rows — the
    labelled input-contract shape (issue #450 S5) — rather than ``ScanInput`` directly.
    Every corpus below is adapted into ``GraphInputs`` through
    :func:`~mip_graph.inputs.graph_inputs_from_copresence_corpus`, the same boundary a
    real feed would cross, so this file proves the algorithm against the contract and
    not against a shape only this module ever produces.
    """

    def __init__(self) -> None:
        self.records: list[CoPresenceScanRecord] = []

    def add(self, media: str, gate: str, moment: datetime) -> None:
        index = len(self.records)
        self.records.append(
            CoPresenceScanRecord(
                scan_key=f"scan-{index:06d}",
                media_key=media,
                location_key=gate,
                occurred_at=moment,
                revision_ref=f"first-party-revision-{index:064d}",
                timestamp_precision_seconds=0,
            )
        )

    def background(self, *, people: int = 6, days: int = BACKGROUND_DAYS) -> None:
        """One background person per day at the busy gate: base rate, never a pair."""

        for day in range(days):
            person = 10 + (day % people)
            self.add(f"media-{person}", BUSY_GATE, CORPUS_EPOCH + timedelta(days=day))

    def together(self, media: tuple[str, ...], *, gate: str, days: tuple[int, ...]) -> None:
        for day in days:
            moment = CORPUS_EPOCH + timedelta(days=day, hours=2)
            for key in media:
                self.add(key, gate, moment)


def _identity(
    count: int = 20, *, members: set[int]
) -> tuple[tuple[CoPresenceMediaResolution, ...], dict, frozenset]:
    """Media resolutions, ``person_household`` and the member set for ``count`` people.

    Every resolution here is an ordinary, non-transferable identity assignment —
    ``media-guest-1`` and ``media-unknown`` in :func:`unresolved_media_corpus` are
    deliberately *not* among them, so they stay unresolved by omission exactly as they
    did before this module spoke the input contract.
    """

    resolutions = tuple(
        CoPresenceMediaResolution(
            media_key=f"media-{index}",
            person_id=PersonId(f"person-{index}"),
            transferable=False,
            resolution_basis="synthetic-fixture-identity",
        )
        for index in range(count)
    )
    person_household = {
        PersonId(f"person-{index}"): HouseholdId(f"hh-{index}") for index in range(count)
    }
    member_people = frozenset(PersonId(f"person-{index}") for index in sorted(members))
    return resolutions, person_household, member_people


def _inputs(corpus: CoPresenceCorpus, *, members: set[int]) -> GraphInputs:
    _, person_household, member_people = _identity(members=members)
    base = GraphInputs(person_household=person_household, member_people=member_people)
    return graph_inputs_from_copresence_corpus(corpus, base=base)


def persistence_corpus() -> GraphInputs:
    """A persistent pair over four days, plus a guest who appears exactly once.

    Hand-computed: 18 background buckets, 4 quiet-gate buckets for ``person-0``/
    ``person-1``, 1 for ``person-0``/``person-2``. Both pairs clear the lift floor with
    room to spare, so the guest is refused by **persistence** and not by lift — which is
    the distinction this corpus exists to prove.
    """

    return _inputs(SYNTHETIC_CORPORA["persistence"], members={1, 2})


def congestion_corpus() -> GraphInputs:
    """A busy gate only: eight people whose attendance is *exactly* independent.

    Person ``p`` attends day ``d`` when bit ``p`` of ``d`` is set, over days 1..255. The
    binary construction is the point — it is independence by arithmetic rather than by
    luck, so the expected lift is a number this docstring can state rather than a
    simulation result. Each person attends 128 of the 255 occupied buckets and each pair
    shares exactly 64, so every pair's lift is

        (64/255) / ((128/255) * (128/255)) = 64 * 255 / 128^2 = 0.996

    — below the floor, for all 28 pairs. Naive co-scan counting would instead see pairs
    sharing 64 distinct days, sail past the persistence floor, and wire the whole
    mountain together. The base-rate correction is the only thing standing between that
    and a graph full of strangers.
    """

    return _inputs(SYNTHETIC_CORPORA["congestion"], members={1})


def unresolved_media_corpus() -> GraphInputs:
    """One resolvable pair, shadowed by a transferable pass and an unmapped medium.

    ``media-guest-1`` carries a transferable marker; ``media-unknown`` has no mapping at
    all. Both scan in the *same buckets* as the real pair, so a bug that admitted either
    would produce visible extra edges rather than a silent miscount.
    """

    return _inputs(SYNTHETIC_CORPORA["unresolved_media"], members={1})


def cross_season_corpus() -> GraphInputs:
    """The same pair, two days in each of two seasons. Recurrence weights strongest."""

    return _inputs(SYNTHETIC_CORPORA["cross_season"], members={1})


def single_season_corpus() -> GraphInputs:
    """The control: four days like :func:`cross_season_corpus`, all in one season."""

    return _inputs(SYNTHETIC_CORPORA["single_season"], members={1})


def _fixture_corpus(
    builder: _Builder, *, transferable_media: frozenset[str] = frozenset()
) -> CoPresenceCorpus:
    resolutions, _, _ = _identity(members=set())
    resolution_by_media = {resolution.media_key: resolution for resolution in resolutions}
    ordinary_resolutions = tuple(
        CoPresenceMediaResolution(
            media_key=media_key,
            transferable=True,
            resolution_basis="synthetic-fixture-transferable",
        )
        if media_key in transferable_media
        else resolution_by_media[media_key]
        for media_key in sorted(resolution_by_media)
    )
    transferable_resolutions = tuple(
        CoPresenceMediaResolution(
            media_key=media_key,
            transferable=True,
            resolution_basis="synthetic-fixture-transferable",
        )
        for media_key in sorted(transferable_media - resolution_by_media.keys())
    )
    return CoPresenceCorpus(
        label="fixture",
        records=tuple(builder.records),
        resolutions=ordinary_resolutions + transferable_resolutions,
    )


def _build_synthetic_corpora() -> dict[str, CoPresenceCorpus]:
    persistence = _Builder()
    persistence.background()
    persistence.together(("media-0", "media-1"), gate=QUIET_GATE, days=(0, 1, 2, 3))
    persistence.together(("media-0", "media-2"), gate=QUIET_GATE, days=(10,))

    congestion = _Builder()
    for day in range(1, 256):
        moment = CORPUS_EPOCH + timedelta(days=day)
        for person in range(8):
            if (day >> person) & 1:
                congestion.add(f"media-{person}", BUSY_GATE, moment)

    unresolved = _Builder()
    unresolved.background()
    unresolved.together(
        ("media-0", "media-1", "media-guest-1", "media-unknown"),
        gate=QUIET_GATE,
        days=(0, 1, 2, 3),
    )

    cross_season = _Builder()
    cross_season.background()
    cross_season.together(("media-0", "media-1"), gate=QUIET_GATE, days=(0, 1, 365, 366))

    single_season = _Builder()
    single_season.background()
    single_season.together(("media-0", "media-1"), gate=QUIET_GATE, days=(0, 1, 2, 3))

    return {
        "congestion": _fixture_corpus(congestion),
        "cross_season": _fixture_corpus(cross_season),
        "persistence": _fixture_corpus(persistence),
        "single_season": _fixture_corpus(single_season),
        "unresolved_media": _fixture_corpus(
            unresolved, transferable_media=frozenset({"media-guest-1"})
        ),
    }


SYNTHETIC_CORPORA = _build_synthetic_corpora()


__all__ = [
    "BACKGROUND_DAYS",
    "BUSY_GATE",
    "CORPUS_EPOCH",
    "QUIET_GATE",
    "SYNTHETIC_CORPORA",
    "congestion_corpus",
    "cross_season_corpus",
    "persistence_corpus",
    "single_season_corpus",
    "unresolved_media_corpus",
]
