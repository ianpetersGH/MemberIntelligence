"""The Workbench conflict-set surface (ADR-0021 §9; issues #250 and #258).

PR #268 gave contradictions a representation and PR #269 gave them a dossier line. Neither
gave a reviewer the *set*: the records competing over one proposition, side by side, with
the resolution state that says whether anybody has settled it. ADR-0021 §9 owes the
Workbench exactly that, and these tests are its behavioural definition.

Two of them are rails rather than features. The surface must never show one household's
records under another's run, and it must offer no control that settles a conflict — a
resolution is an appended record carrying a written rationale, and a button that produced
one from a click would be the "model preference is not named-human judgment" line of
ADR-0021 §6 defeated by a UI affordance.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime

from mip_contracts.education import (
    EducationAnchorKind,
    EducationIdentityAnchor,
    EducationRecordSubtype,
    education_detail,
)
from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    EvaluationRunMode,
    ResearchClaimState,
    TaskKind,
)
from mip_contracts.evaluation import (
    EvaluationExecutionSnapshot,
    EvaluationJob,
    EvaluationRun,
    EvaluationSandbox,
    ResolvedRoute,
    SeedIdentity,
    unknown_evaluation_assertions,
)
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceResolutionState,
    EvidenceSubjectAttribution,
    evidence_record_id,
    new_evidence_record,
)
from mip_contracts.ids import (
    ClaimId,
    EvaluationJobId,
    EvaluationRunId,
    HouseholdId,
    ModelRef,
    PersonId,
    RunId,
)
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing.memory_store import InMemoryStore
from mip_workbench import WorkbenchSettings, create_app
from mip_workbench.app import ROUTES
from mip_workbench.commands import WorkbenchCommands
from mip_workbench.views import _record_domain

RUN_ID = EvaluationRunId("conflict-evaluation")
RESEARCH_RUN = RunId("research-conflict")
HOUSEHOLD = HouseholdId("hh-conflict-sandbox")
OTHER_HOUSEHOLD = HouseholdId("hh-other-sandbox")
SCALE = "proposition-pinwheel-garages-scale-at-acquisition"


class _Service:
    store = object()
    config = None


async def _request(app, method: str, path: str, *, body: bytes = b"", headers=()):
    sent: list[dict] = []
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return events.pop(0)

    async def send(event):
        sent.append(event)

    await app(
        {"type": "http", "method": method, "path": path, "headers": list(headers)}, receive, send
    )
    return sent


def _snapshot() -> EvaluationExecutionSnapshot:
    return EvaluationExecutionSnapshot(
        profile="low",
        routes=(ResolvedRoute(task=TaskKind.research_r1, chain=(ModelRef("test/r1"),)),),
        config_json="{}",
        config_hash="0" * 64,
        score_version="v1",
        code_version="test",
        schema_version="issue-250",
        cache_generation="current",
    )


def _record(claim_id: str, claim: str, **overrides) -> EvidenceRecord:
    household = overrides.pop("household_id", HOUSEHOLD)
    record = new_evidence_record(
        household_id=household,
        run_id=RESEARCH_RUN,
        claim_id=ClaimId(claim_id),
        category=ClaimCategory.career,
        claim=claim,
        source_url=f"https://example.test/{claim_id}",
        source_date=overrides.pop("source_date", date(2026, 2, 1)),
        date_status=DateStatus.dated,
        state=overrides.pop("state", ResearchClaimState.CONFIRMED),
        confidence=ClaimConfidence.medium,
        candidate_slot="liquidity_event",
        attachment_reason="no_open_slot_for_category",
        recorded_at=overrides.pop("recorded_at", datetime(2026, 3, 1, 12, tzinfo=UTC)),
    )
    return record.model_copy(update=overrides) if overrides else record


def _competing() -> tuple[EvidenceRecord, EvidenceRecord]:
    return (
        _record(
            "claim-scale-15",
            "A trade profile puts the chain at 41 garages when it was acquired.",
            proposition_key=SCALE,
            disputed_field="garage_count",
        ),
        _record(
            "claim-scale-16",
            "A retrospective puts the chain at 43 garages when it was acquired.",
            source_date=date(2026, 2, 8),
            recorded_at=datetime(2026, 3, 2, 12, tzinfo=UTC),
            proposition_key=SCALE,
            disputed_field="garage_count",
        ),
    )


def _store(records: tuple[EvidenceRecord, ...]) -> InMemoryStore:
    store = InMemoryStore()
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject("conflict subject")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    store.queue_evaluation(
        EvaluationRun(
            run_id=RUN_ID,
            seed_revision_id=revision.revision_id,
            mode=EvaluationRunMode.full,
            snapshot=_snapshot(),
            preflight_fingerprint="1" * 64,
        ),
        EvaluationJob(job_id=EvaluationJobId("job-conflict"), run_id=RUN_ID, sequence=1),
    )
    store.attach_evaluation_sandbox(
        EvaluationSandbox(
            run_id=RUN_ID, person_id=PersonId("person-conflict"), household_id=HOUSEHOLD
        )
    )
    store.create_household(HOUSEHOLD, "Conflict sandbox household")
    for record in records:
        store.append_evidence_record(record)
    return store


def _run_page(store: InMemoryStore) -> str:
    app = create_app(
        service=_Service(), reader=store, settings=WorkbenchSettings(auth_token="conflict-token")
    )
    login = asyncio.run(_request(app, "POST", "/login", body=b"token=conflict-token"))
    cookie = dict(login[0]["headers"])[b"set-cookie"].split(b";", 1)[0]
    response = asyncio.run(_request(app, "GET", f"/runs/{RUN_ID}", headers=[(b"cookie", cookie)]))
    assert response[0]["status"] == 200
    return response[1]["body"].decode()


def _section(body: str) -> str:
    """Only the conflict-set section, so an assertion cannot pass on the dossier below it."""
    start = body.index("id='conflict-heading'")
    return body[start : body.index("<section", start)]


def test_competing_records_render_as_one_set_with_dates_sources_and_slot() -> None:
    """The four things ADR-0021 §9 names, plus the proposition that binds them."""
    first, second = _competing()
    section = _section(_run_page(_store((first, second))))

    assert SCALE in section
    assert "41 garages" in section and "43 garages" in section
    assert "2026-02-01" in section and "2026-02-08" in section
    assert first.source_url in section and second.source_url in section
    assert "liquidity_event" in section
    assert "garage_count" in section
    assert "unresolved" in section
    assert str(first.record_id) in section and str(second.record_id) in section


def test_the_counts_state_how_much_of_the_evidence_is_contested() -> None:
    """Three conflicts out of three records and three out of ninety are different households.

    A page that printed only the sets would read identically in both, which is the
    presentation half of the bias issue #259 exists to prevent.
    """
    first, second = _competing()
    quiet = _record("claim-quiet", "A chamber page lists him among past directors.")
    section = _section(_run_page(_store((first, second, quiet))))

    assert "3 retained records" in section
    assert "2 of them contesting 1 proposition" in section
    assert "1 uncontested" in section
    assert "resolve no slot, carry no score" in section


def test_a_resolved_conflict_shows_its_rationale_and_the_human_who_decided() -> None:
    first, second = _competing()
    disposition = second.model_copy(
        update={
            "record_id": evidence_record_id(HOUSEHOLD, RESEARCH_RUN, ClaimId("claim-scale-human")),
            "claim_id": ClaimId("claim-scale-human"),
            "record_kind": EvidenceRecordKind.correction,
            "resolution_state": EvidenceResolutionState.human_dispositioned,
            "resolution_rationale": "The company's own filing is authoritative over the profile.",
            "resolution_version": 1,
            "resolved_by_human": "Test Operator",
            "recorded_at": datetime(2026, 3, 3, 12, tzinfo=UTC),
        }
    )
    section = _section(_run_page(_store((first, second, disposition))))

    assert "human_dispositioned" in section
    assert "The company&#x27;s own filing is authoritative over the profile." in section
    assert "Test Operator" in section
    assert "41 garages" in section, "a settled conflict still shows what it settled"
    assert "3 retained records" in section


def test_another_households_records_never_appear_under_this_run() -> None:
    """The sandbox boundary of ADR-0003, restated for the new read surface."""
    first, second = _competing()
    store = _store((first, second))
    store.create_household(OTHER_HOUSEHOLD, "Someone else")
    store.append_evidence_record(
        _record(
            "claim-elsewhere",
            "An unrelated household's retained record about a different company.",
            household_id=OTHER_HOUSEHOLD,
            proposition_key=SCALE,
        )
    )
    section = _section(_run_page(store))

    assert "unrelated household" not in section
    assert "2 of them contesting 1 proposition" in section


def test_retained_but_uncontested_evidence_is_not_dressed_up_as_a_conflict() -> None:
    quiet = _record("claim-quiet", "A chamber page lists him among past directors.")
    lone = _record(
        "claim-lone",
        "One source describes the acquisition; nothing yet contests it.",
        proposition_key=SCALE,
    )
    section = _section(_run_page(_store((quiet, lone))))

    assert "No retained record contests another" in section
    assert "conflict-set" not in section
    assert "2 retained records" in section


def test_a_run_with_no_retained_evidence_says_so_without_implying_a_gap() -> None:
    section = _section(_run_page(_store(())))

    assert "No retained research evidence" in section
    assert "not an expected outcome of every run" in section
    assert "conflict-set" not in section


def test_the_surface_cannot_settle_a_conflict() -> None:
    """Read-only by construction: no control here, and no route behind one."""
    first, second = _competing()
    section = _section(_run_page(_store((first, second))))

    assert "<form" not in section and "<button" not in section
    assert "data-action" not in section
    assert not [
        route
        for route in ROUTES
        if "evidence" in route.path_pattern or "conflict" in route.path_pattern
    ]


def test_claim_text_and_proposition_keys_are_escaped() -> None:
    """A record's text is research output about the open web, and is never trusted markup."""
    first, _second = _competing()
    injected = _record(
        "claim-injected",
        "A source rendered its own footer as <script>alert('x')</script> inside the sentence.",
        proposition_key=SCALE,
    )
    section = _section(_run_page(_store((first, injected))))

    assert "<script>" not in section
    assert "&lt;script&gt;" in section


def test_the_domain_column_names_every_payload_the_union_carries() -> None:
    """Issues #252-#254 and #256 share one row and one dispatch (`views._record_domain`).

    A conflict row that went blank on a payload it had not been taught would take down the
    one surface whose whole purpose is showing an operator every competing record, so the
    subject of each domain is named here rather than inferred: an organization for a role,
    the entity a figure is about for a financial record, a municipality for a regional tie,
    an institution for a degree.

    What is deliberately *not* here is an education record's dates or its identity anchor.
    Stated-versus-estimated is the distinction #256 turns on, and a conflict row that
    abbreviated it would be the one place in the product where the two look alike; the
    dossier states them in full instead.
    """
    degree = _record(
        "claim-degree",
        "The firm's partner page says she studied geology at Harvard College.",
        category=ClaimCategory.education,
        candidate_slot=None,
        attachment_reason="category_has_no_canonical_slot",
        person_id=PersonId("person-dana"),
        subject_attribution=EvidenceSubjectAttribution.primary_person,
        detail=education_detail(
            subtype=EducationRecordSubtype.undergraduate_study,
            institution_name="Harvard College",
            attendance_start_year=2000,
            attendance_end_year=2004,
            identity_anchor=EducationIdentityAnchor(
                kind=EducationAnchorKind.employer, value="Northbrook Capital"
            ),
        ),
    )

    assert _record_domain(degree) == " · undergraduate study @ Harvard College"
    assert "2000" not in _record_domain(degree)
    assert "Northbrook" not in _record_domain(degree)
    # A record with no domain payload still renders, and renders nothing extra.
    assert _record_domain(_record("claim-plain", "A profile mentions the household.")) == ""
