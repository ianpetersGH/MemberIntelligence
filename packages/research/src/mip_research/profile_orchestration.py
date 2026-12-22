"""Per-profile research ladder, refresh, budget, and bench metrics (ADR-0023 §3).

This module intentionally orchestrates existing ``ResearchPass`` instances instead of
changing their identity or mapper rails.  Every admitted profile receives R1 *and* R2;
an R1 outcome is never used to skip the deep pass for a quiet second adult.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mip_contracts.enums import CallSite, FootprintVerdict, IdentityStatus
from mip_contracts.errors import BudgetExhausted
from mip_contracts.ids import HouseholdId, Money, PersonId, ProfileId
from mip_contracts.person_profile import AwareDatetime, PersonProfile, ProfileResearchPosture
from mip_contracts.research import ResearchRunRecord, ResearchSeed
from mip_contracts.stages import BudgetLease, Lease
from mip_contracts.store import PersonProfileLineageStore, PersonProfileStore

from .transaction import research_transaction


def _now() -> datetime:
    return datetime.now(tz=UTC)


class ProfileResearchBudget(BaseModel):
    """One full-ladder ceiling per admitted profile.

    A household's profile budget is derived from the exact set entering this ladder:
    two profiles receive ``2 × cap``, three receive ``3 × cap``, and so on.  It is not a
    separately tuned household number and it never makes an already-admitted profile wait
    behind an arbitrary two-adult ceiling.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    per_profile_ceiling: Money = Field(gt=0)

    def household_ceiling_for(self, profile_count: int) -> Money:
        """Return the explicit full-ladder ceiling for this many named profiles."""

        if profile_count < 1:
            raise ValueError("a profiled household budget requires at least one profile")
        return self.per_profile_ceiling * Decimal(profile_count)


@dataclass(frozen=True)
class ProfileBudgetReservation:
    """One pre-call reservation; settlement retains profile attribution."""

    profile_id: ProfileId
    reserved: Money


@dataclass
class ProfileBudgetLedger:
    """In-process attribution over the existing durable budget lease.

    The external :class:`~mip_contracts.stages.BudgetLease` remains the authority that
    reserves durable spend.  This ledger adds the missing person-profile dimension and
    refuses either a per-profile or the exact N-profile household overrun before a model
    call is made.  Its fixed profile-id scope makes N auditable: a third adult cannot be
    silently charged against a two-adult reservation, and a valid three-adult ladder gets
    all three caps.
    """

    policy: ProfileResearchBudget
    profile_ids: frozenset[ProfileId]
    _spent: dict[ProfileId, Money] = field(default_factory=dict)
    _reserved: dict[ProfileId, Money] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.profile_ids:
            raise ValueError("a profile budget ledger needs at least one admitted profile")

    @property
    def household_ceiling(self) -> Money:
        return self.policy.household_ceiling_for(len(self.profile_ids))

    @property
    def household_spent(self) -> Money:
        return sum(self._spent.values(), Money(0))

    @property
    def household_reserved(self) -> Money:
        return sum(self._reserved.values(), Money(0))

    def spent_for(self, profile_id: ProfileId) -> Money:
        return self._spent.get(profile_id, Money(0))

    def reserve(self, profile_id: ProfileId, estimate: Money) -> ProfileBudgetReservation:
        if estimate < 0:
            raise ValueError("a profile research estimate cannot be negative")
        if profile_id not in self.profile_ids:
            raise ValueError("a profile outside this ladder cannot consume its household budget")
        profile_total = (
            self.spent_for(profile_id) + self._reserved.get(profile_id, Money(0)) + estimate
        )
        household_total = self.household_spent + self.household_reserved + estimate
        if profile_total > self.policy.per_profile_ceiling:
            raise BudgetExhausted(f"profile {profile_id} would exceed its research ceiling")
        if household_total > self.household_ceiling:
            raise BudgetExhausted("household would exceed its explicit full-ladder profile ceiling")
        self._reserved[profile_id] = self._reserved.get(profile_id, Money(0)) + estimate
        return ProfileBudgetReservation(profile_id=profile_id, reserved=estimate)

    def settle(self, reservation: ProfileBudgetReservation, actual: Money) -> None:
        if actual < 0:
            raise ValueError("actual profile research spend cannot be negative")
        held = self._reserved.get(reservation.profile_id, Money(0))
        if held < reservation.reserved:
            raise ValueError("profile budget reservation is not live")
        new_profile_total = self.spent_for(reservation.profile_id) + actual
        # Replace this reservation with its measured actual while retaining any other
        # in-flight profile reservations; concurrent callers must not borrow each other's
        # named full-ladder allocation.
        new_household_total = (
            self.household_spent + (self.household_reserved - reservation.reserved) + actual
        )
        if new_profile_total > self.policy.per_profile_ceiling:
            raise BudgetExhausted(f"profile {reservation.profile_id} exceeded its research ceiling")
        if new_household_total > self.household_ceiling:
            raise BudgetExhausted("household exceeded its explicit full-ladder profile ceiling")
        remaining = held - reservation.reserved
        if remaining:
            self._reserved[reservation.profile_id] = remaining
        else:
            self._reserved.pop(reservation.profile_id, None)
        self._spent[reservation.profile_id] = new_profile_total

    def release(self, reservation: ProfileBudgetReservation) -> None:
        held = self._reserved.get(reservation.profile_id, Money(0))
        if held < reservation.reserved:
            return
        remaining = held - reservation.reserved
        if remaining:
            self._reserved[reservation.profile_id] = remaining
        else:
            self._reserved.pop(reservation.profile_id, None)


class ProfileLadderPass(Protocol):
    """The small portion of ``ResearchPass`` required by this coordinator."""

    last_cache_hit: bool

    def research(
        self, seed: ResearchSeed, call_site: CallSite = CallSite.R2, ttl_window: str = "current"
    ) -> ResearchRunRecord: ...


class ProfileResearchResult(BaseModel):
    """One complete, per-profile R1+R2 attempt and its durable cadence update."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: PersonProfile
    r1: ResearchRunRecord
    r2: ResearchRunRecord
    r1_cached: bool
    r2_cached: bool
    marginal_spend: Money = Field(ge=0)
    resulting_posture: ProfileResearchPosture
    next_refresh_due_at: AwareDatetime | None = None


class ProfileMetric(BaseModel):
    """A bench row that cannot average away a second adult's identity outcome."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile_id: ProfileId
    person_id: PersonId
    marginal_spend: Money = Field(ge=0)
    identity_hold: bool
    #: ``None`` means no independent truth label exists for this profile.
    wrong_person: bool | None = None


class ProfileResearchMetrics(BaseModel):
    """Per-profile metrics and explicit household projections of those rows."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profiles: tuple[ProfileMetric, ...] = Field(min_length=1)
    household_marginal_spend: Money = Field(ge=0)
    household_identity_hold_count: int = Field(ge=0)
    household_wrong_person_any: bool | None = None

    @model_validator(mode="after")
    def _projection_matches_named_rows(self) -> ProfileResearchMetrics:
        ids = [metric.profile_id for metric in self.profiles]
        if len(ids) != len(set(ids)):
            raise ValueError("profile metrics need one row per profile")
        if self.household_marginal_spend != sum(
            (metric.marginal_spend for metric in self.profiles), Money(0)
        ):
            raise ValueError("household spend must be the sum of named profile spend")
        if self.household_identity_hold_count != sum(
            metric.identity_hold for metric in self.profiles
        ):
            raise ValueError("household identity holds must project the profile rows")
        measurable = [
            metric.wrong_person for metric in self.profiles if metric.wrong_person is not None
        ]
        expected_wrong = any(measurable) if measurable else None
        if self.household_wrong_person_any != expected_wrong:
            raise ValueError("household wrong-person result must project measurable profile rows")
        return self


WrongPersonChecker = Callable[[PersonProfile, ResearchRunRecord], bool | None]
ProfilePassFactory = Callable[[PersonProfile], ProfileLadderPass]
ProfileSeedFactory = Callable[[PersonProfile], ResearchSeed]


def posture_for_deep_run(run: ResearchRunRecord) -> ProfileResearchPosture:
    """Classify a deep result without changing any identity threshold or gate rail."""

    if run.call_site is not CallSite.R2:
        raise ValueError("posture_for_deep_run classifies R2 results only")
    if run.identity_status is IdentityStatus.AMBIGUOUS:
        return ProfileResearchPosture.ambiguous
    if (
        run.identity_status is not IdentityStatus.CONFIRMED
        or run.footprint_verdict is FootprintVerdict.thin
        or run.claims_mapped == 0
    ):
        return ProfileResearchPosture.thin
    return ProfileResearchPosture.confirmed


def profiles_due_for_refresh(
    profiles: Iterable[PersonProfile],
    *,
    now: datetime,
    superseded_profile_ids: frozenset[ProfileId],
    first_party_profile_ids: frozenset[ProfileId] = frozenset(),
) -> tuple[PersonProfile, ...]:
    """Select automatic ADR-0017 refreshes, plus earlier first-party re-attempts.

    **A superseded profile is never due** (ADR-0024 §1/§2, issue #295 slice 5). A repair
    retires a profile and hands its clock to a successor, but it does not — and cannot —
    delete the retired row: ``person_profile`` is append-only, so ``profiles_for_household``
    keeps returning it with the very ``next_refresh_due_at`` the successor inherited. Left
    unfiltered the merged person is selected *twice*, once as the live successor and once as
    the retired profile of a tombstoned person whose slots the baseline's freeze trigger now
    refuses to resolve — a paid ladder that can write nothing.

    ``superseded_profile_ids`` is required rather than defaulted for that reason. The default
    that reads naturally — the empty set — is the wrong answer everywhere except a store with
    no repairs in it, and a caller who forgets it should not be quietly given it. Read it from
    ``store.supersessions_for_household``.

    The filter is applied before *both* admission tests, the first-party one included: an
    operator re-attempt on a retired profile is the same wasted ladder, and the live
    successor is the profile that re-attempt means.

    **A parked split successor is admitted too, at its window and not before.** ADR-0024 §6.2
    rules that a split successor "is marked ``not_yet_researched`` and becomes due at the next
    ADR-0017 180-day window"; slice 3 writes that date, and until this admitted the posture
    the date was inert — the successor would have waited forever for an operator to notice it.
    The admission is narrow on purpose: it needs a refresh date that has *passed*, and the
    split parking in ``plan_split_profile_move`` is the only thing in the system that gives a
    ``not_yet_researched`` profile a refresh date at all. An ordinary newly instantiated
    profile carries ``None`` here and is still reached through its household's ladder, not
    through this cadence.
    """

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("refresh scheduling requires an aware timestamp")
    due: list[PersonProfile] = []
    for profile in profiles:
        if profile.profile_id in superseded_profile_ids:
            continue
        scheduled = profile.research_posture in {
            ProfileResearchPosture.ambiguous,
            ProfileResearchPosture.thin,
            ProfileResearchPosture.not_yet_researched,
        }
        cadence_due = profile.next_refresh_due_at is not None and profile.next_refresh_due_at <= now
        if (scheduled and cadence_due) or profile.profile_id in first_party_profile_ids:
            due.append(profile)
    return tuple(sorted(due, key=lambda profile: str(profile.profile_id)))


def superseded_profile_ids_for(
    store: PersonProfileLineageStore, household: HouseholdId
) -> frozenset[ProfileId]:
    """Which of this household's profiles a repair has retired (issue #295 slice 5).

    A thin helper over ``PersonProfileLineageStore.supersessions_for_household`` so that the
    due-selection, the bench ladder and the per-profile history read all derive the same set
    the same way instead of each keeping its own notion of "still live".

    Typed against the protocol rather than probed for with ``getattr``: a store that cannot
    answer "which of these profiles are retired" cannot be asked "which of them are due"
    either, and defaulting the answer to "none of them" is how a caller ends up buying a
    ladder for a tombstoned person.
    """

    return frozenset(
        row.superseded_profile_id for row in store.supersessions_for_household(household)
    )


def _clear_household_ambiguity_if_all_live_profiles_confirmed(
    store: object, household: HouseholdId
) -> None:
    """Clear the legacy household park only after every live profile confirms."""

    required = (
        "profiles_for_household",
        "supersessions_for_household",
        "snapshot",
        "set_research_flags",
    )
    if any(not callable(getattr(store, name, None)) for name in required):
        return
    profiles = store.profiles_for_household(household)  # type: ignore[attr-defined]
    retired = {
        row.superseded_profile_id
        for row in store.supersessions_for_household(household)  # type: ignore[attr-defined]
    }
    live = tuple(profile for profile in profiles if profile.profile_id not in retired)
    if not live or any(
        profile.research_posture is not ProfileResearchPosture.confirmed for profile in live
    ):
        return
    flags = store.snapshot(household).research  # type: ignore[attr-defined]
    if flags.research_blocked_ambiguous:
        store.set_research_flags(  # type: ignore[attr-defined]
            household,
            flags.model_copy(update={"research_blocked_ambiguous": False}),
        )


class ProfileResearchOrchestrator:
    """Run every profile's full ladder and write only its own posture/cadence.

    The profile-specific pass factory is the key rail: it must create
    ``ResearchPass(profile=profile)`` (or an equivalent) so mapper writes target that
    profile's slots.  This coordinator never supplies a second profile as a seed field.
    """

    def __init__(
        self,
        *,
        store: PersonProfileStore,
        make_pass: ProfilePassFactory,
        seed_for_profile: ProfileSeedFactory,
        budget: ProfileBudgetLedger,
        ladder_estimate: Money,
        durable_budget: BudgetLease | None = None,
        refresh_days: int = 180,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        if ladder_estimate < 0:
            raise ValueError("ladder estimate cannot be negative")
        if refresh_days <= 0:
            raise ValueError("profile refresh days must be positive")
        self._store = store
        self._make_pass = make_pass
        self._seed_for_profile = seed_for_profile
        self._budget = budget
        self._ladder_estimate = ladder_estimate
        self._durable_budget = durable_budget
        self._refresh_days = refresh_days
        self._clock = clock

    def run_profiles(
        self, profiles: Sequence[PersonProfile], *, ttl_window: str
    ) -> tuple[ProfileResearchResult, ...]:
        """Preflight then run R1 and R2 for *every* supplied profile.

        Reserving each named ladder before the first provider call is intentional: an
        N-profile household either has capacity for every admitted adult's complete ladder
        or spends nothing.  It cannot discover a third profile after spending the first
        two under an obsolete two-profile rule.
        """

        seen: set[ProfileId] = set()
        ordered = tuple(sorted(profiles, key=lambda item: str(item.profile_id)))
        for profile in ordered:
            if profile.profile_id in seen:
                raise ValueError("a profile may receive one ladder attempt per orchestration call")
            seen.add(profile.profile_id)
        if not ordered:
            return ()
        if frozenset(seen) != self._budget.profile_ids:
            raise ValueError("the profile budget scope must match this complete ladder")

        reservations: list[tuple[PersonProfile, ProfileBudgetReservation, Lease | None]] = []
        try:
            for profile in ordered:
                reservation = self._budget.reserve(profile.profile_id, self._ladder_estimate)
                try:
                    durable_reservation = (
                        self._durable_budget.reserve(self._ladder_estimate)
                        if self._durable_budget is not None
                        else None
                    )
                except Exception:
                    self._budget.release(reservation)
                    raise
                reservations.append((profile, reservation, durable_reservation))
        except Exception:
            for _profile, reservation, durable_reservation in reservations:
                self._budget.release(reservation)
                if durable_reservation is not None:
                    durable_reservation.release()
            raise

        results: list[ProfileResearchResult] = []
        for index, (profile, reservation, durable_reservation) in enumerate(reservations):
            try:
                results.append(
                    self._run_one(
                        profile,
                        reservation=reservation,
                        durable_reservation=durable_reservation,
                        ttl_window=ttl_window,
                    )
                )
            except Exception:
                # `_run_one` released its own failed reservation.  Only untouched profiles
                # remain held by the all-or-nothing preflight.
                for _profile, pending, pending_durable in reservations[index + 1 :]:
                    self._budget.release(pending)
                    if pending_durable is not None:
                        pending_durable.release()
                raise
        return tuple(results)

    def refresh_due_profiles(
        self,
        profiles: Sequence[PersonProfile],
        *,
        ttl_window: str,
        superseded_profile_ids: frozenset[ProfileId],
        first_party_profile_ids: frozenset[ProfileId] = frozenset(),
    ) -> tuple[ProfileResearchResult, ...]:
        """Run due automatic refreshes without an operator trigger.

        ``superseded_profile_ids`` is passed through rather than derived here: this
        coordinator holds a ``PersonProfileStore``, which is deliberately the write surface
        for a profile's own posture and not the lineage reader, and widening it so that the
        ladder could go and look would put a lineage read inside the thing that spends money.
        The caller that enumerated the household is the one that answers.
        """

        return self.run_profiles(
            profiles_due_for_refresh(
                profiles,
                now=self._clock(),
                superseded_profile_ids=superseded_profile_ids,
                first_party_profile_ids=first_party_profile_ids,
            ),
            ttl_window=ttl_window,
        )

    def metrics(
        self,
        results: Sequence[ProfileResearchResult],
        *,
        wrong_person_checker: WrongPersonChecker | None = None,
    ) -> ProfileResearchMetrics:
        """Return named profile rows before publishing any household aggregate."""

        rows = tuple(
            ProfileMetric(
                profile_id=result.profile.profile_id,
                person_id=result.profile.person_id,
                marginal_spend=result.marginal_spend,
                identity_hold=result.r2.identity_status is IdentityStatus.AMBIGUOUS,
                wrong_person=(
                    wrong_person_checker(result.profile, result.r2)
                    if wrong_person_checker is not None
                    else None
                ),
            )
            for result in results
        )
        if not rows:
            raise ValueError("per-profile metrics require at least one profile result")
        measurable = [row.wrong_person for row in rows if row.wrong_person is not None]
        return ProfileResearchMetrics(
            profiles=rows,
            household_marginal_spend=sum((row.marginal_spend for row in rows), Money(0)),
            household_identity_hold_count=sum(row.identity_hold for row in rows),
            household_wrong_person_any=any(measurable) if measurable else None,
        )

    def _run_one(
        self,
        profile: PersonProfile,
        *,
        reservation: ProfileBudgetReservation,
        durable_reservation: Lease | None,
        ttl_window: str,
    ) -> ProfileResearchResult:
        try:
            pass_ = self._make_pass(profile)
            seed = self._seed_for_profile(profile)
            r1 = pass_.research(seed, CallSite.R1, ttl_window)
            r1_cached = pass_.last_cache_hit
            # the operator's ruling is literal: even a thin, private, or AMBIGUOUS R1 still gets
            # its own deep attempt.  No identity predicate is changed or bypassed here.
            r2 = pass_.research(seed, CallSite.R2, ttl_window)
            r2_cached = pass_.last_cache_hit
            marginal = (Money(0) if r1_cached else Money(r1.cost)) + (
                Money(0) if r2_cached else Money(r2.cost)
            )
            self._budget.settle(reservation, marginal)
            if durable_reservation is not None:
                durable_reservation.commit(marginal)
            posture = posture_for_deep_run(r2)
            attempted_at = r2.completed_at or self._clock()
            due_at = (
                attempted_at + timedelta(days=self._refresh_days)
                if posture in {ProfileResearchPosture.ambiguous, ProfileResearchPosture.thin}
                else None
            )
            with research_transaction(self._store):
                updated = self._store.record_profile_research_posture(
                    str(profile.profile_id),
                    posture,
                    attempted_at=attempted_at,
                    next_refresh_due_at=due_at,
                )
                _clear_household_ambiguity_if_all_live_profiles_confirmed(
                    self._store, profile.household_id
                )
            return ProfileResearchResult(
                profile=updated,
                r1=r1,
                r2=r2,
                r1_cached=r1_cached,
                r2_cached=r2_cached,
                marginal_spend=marginal,
                resulting_posture=posture,
                next_refresh_due_at=due_at,
            )
        except Exception:
            self._budget.release(reservation)
            if durable_reservation is not None:
                durable_reservation.release()
            raise


__all__ = [
    "ProfileBudgetLedger",
    "ProfileBudgetReservation",
    "ProfileLadderPass",
    "ProfileMetric",
    "ProfilePassFactory",
    "ProfileResearchBudget",
    "ProfileResearchMetrics",
    "ProfileResearchOrchestrator",
    "ProfileResearchResult",
    "ProfileSeedFactory",
    "WrongPersonChecker",
    "posture_for_deep_run",
    "profiles_due_for_refresh",
    "superseded_profile_ids_for",
]
