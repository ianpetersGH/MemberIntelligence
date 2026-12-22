"""Semantic, server-rendered Evaluation Workbench views."""

from __future__ import annotations

import html
from itertools import groupby
from typing import Any, Iterable
from urllib.parse import urlencode

from mip_contracts.conflict_projection import ConflictSet, conflict_sets, uncontested
from mip_contracts.coverage import (
    FAMILY_ORDER,
    FAMILY_TITLES,
    STATE_GLYPHS,
    accessible_label,
    fmt_weight,
    summarize,
)
from mip_contracts.render import CoveragePanel

SLOT_EXAMPLES = {
    "capacity_band": "e.g. high",
    "liquidity_event": "e.g. Acquired by Meridian Capital, 2024",
    "exec_or_founder_role": "Yes when a public executive, owner, founder, or board role is confirmed",
    "philanthropic_capacity": "e.g. substantial",
    "visit_frequency": "e.g. seasonal · local only",
    "pass_or_ticket_tier": "e.g. premium · local only",
    "ancillary_spend_level": "e.g. medium · local only",
    "regional_property_tie": "e.g. Alderbrook, Larkspur County",
    "member_social_tie": "e.g. Known to household M-1842",
    "club_or_membership_affiliation": "e.g. Harvard Club of New York",
    "public_profile_prominence": "e.g. established",
    "second_home_owner": "Yes / No",
    "relocation_signal": "e.g. Announced move to River Valley",
    "household_has_children": "Yes / No · no child details",
    "recent_life_milestone": "e.g. Appointed board chair, 2025",
}


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def page(title: str, body: str, *, csrf: str | None = None) -> str:
    token = f"<input type='hidden' id='csrf-token' value='{esc(csrf)}'>" if csrf is not None else ""
    nav = (
        ""
        if csrf is None
        else f"""
<a class='skip-link' href='#main-content'>Skip to content</a>
<header class='app-header'><a class='brand' href='/' aria-label='Member Intelligence Run Lab'>
<span class='brand-mark' aria-hidden='true'>MI</span><span>Member Intelligence</span></a>
<nav aria-label='Main navigation'>
<a href='/'{' aria-current="page"' if title == "Run Lab" else ""}>Run Lab</a>
<a href='/review'{' aria-current="page"' if title == "Review Queue" else ""}>Review</a>
<a href='/quality'{' aria-current="page"' if title == "Quality" else ""}>Quality</a>
<a href='/configuration'{' aria-current="page"' if title == "Configuration" else ""}>Config</a>
</nav><div class='shell-meta'><span class='local-state'><span aria-hidden='true'>●</span> Local</span>
<span class='operator-label'>local operator</span><details class='overflow-nav'><summary aria-label='More navigation'>Menu</summary>
<div><a href='/history'>History</a><a href='/system'>System</a></div></details></div></header>"""
    )
    return f"""<!doctype html><html lang='en'><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>{esc(title)} · Evaluation Workbench</title>
<link rel='stylesheet' href='/static/workbench.css'></head><body>{nav}{token}{body}
<script src='/static/workbench.js' defer></script></body></html>"""


def login(error: str = "") -> str:
    message = f"<p class='error' role='alert'>{esc(error)}</p>" if error else ""
    return page(
        "Sign in",
        f"""<main id='main-content' class='auth-card'><h1>Evaluation Workbench</h1>
<p>Local operator access only.</p>{message}<form method='post' action='/login'>
<label for='local-token'>Local token</label><input id='local-token' name='token' type='password'
required autofocus autocomplete='current-password'><button type='submit'>Sign in</button></form></main>""",
    )


def _value_control(spec: Any) -> str:
    schema = spec.ui.value_schema
    name = f"{spec.slot_name}.value"
    control_id = f"slot-{spec.slot_name}-value"
    example_id = f"slot-{spec.slot_name}-example"
    described_by = f"aria-describedby='{example_id}'"
    if schema.kind == "boolean":
        return f"""<select id='{control_id}' name='{esc(name)}' data-value-control required disabled {described_by}>
<option value='' selected disabled>Select Yes / No</option><option value='true'>Yes</option><option value='false'>No</option></select>"""
    if schema.kind in {"choice", "band"}:
        options = "".join(
            f"<option value='{esc(choice)}'>{esc(choice.replace('_', ' '))}</option>"
            for choice in schema.choices
        )
        return f"<select id='{control_id}' name='{esc(name)}' data-value-control required disabled {described_by}><option value='' selected disabled>Select…</option>{options}</select>"
    if schema.kind == "date":
        return f"<input id='{control_id}' name='{esc(name)}' type='date' data-value-control required disabled {described_by}>"
    return f"<input id='{control_id}' name='{esc(name)}' maxlength='{schema.max_length}' data-value-control required disabled placeholder='{esc(SLOT_EXAMPLES[spec.slot_name])}' {described_by}>"


def _signal_inventory(inventory: Iterable[Any]) -> str:
    specs = [spec for spec in inventory if spec.ui is not None]
    missing_examples = sorted(
        spec.slot_name for spec in specs if spec.slot_name not in SLOT_EXAMPLES
    )
    if missing_examples:
        raise ValueError(
            f"configured slots lack Phase 6.1 example copy: {', '.join(missing_examples)}"
        )
    rows: list[str] = []
    family_order: dict[str, int] = {}
    for spec in specs:
        family_order.setdefault(spec.family.value, len(family_order))
    source_order = {spec.slot_name: index for index, spec in enumerate(specs)}
    ordered = sorted(
        specs,
        key=lambda item: (
            family_order[item.family.value],
            item.ui.display_order,
            source_order[item.slot_name],
            item.slot_name,
        ),
    )
    for family, family_specs in groupby(ordered, key=lambda item: item.family.value):
        family_rows = list(family_specs)
        for index, spec in enumerate(family_rows):
            allowed = "".join(
                f"<option value='{state.value}'{' selected' if state.value == 'UNKNOWN' else ''}>{esc(state.value.replace('_', ' ').title())}</option>"
                for state in spec.ui.allowed_states
            )
            applicable = (
                f"<label class='compact-check'><input type='checkbox' name='{esc(spec.slot_name)}.applicable' checked data-applicable> Applicable</label>"
                if spec.ui.allows_not_applicable
                else "<span>Always applicable</span>"
            )
            family_cell = (
                f"<th class='family family-{esc(family)}' scope='rowgroup' rowspan='{len(family_rows)}'>{esc(family.replace('_', ' '))}</th>"
                if index == 0
                else ""
            )
            confidence = ""
            if spec.ui.confidence_allowed:
                confidence = f"""<label class='sr-only' for='slot-{esc(spec.slot_name)}-confidence'>Confidence for {esc(spec.ui.label)}</label>
<input class='confidence-input' id='slot-{esc(spec.slot_name)}-confidence' name='{esc(spec.slot_name)}.confidence'
type='number' min='0' max='1' step='0.01' value='0.70' inputmode='decimal' list='confidence-presets'
title='Confidence is preserved with provenance and does not change the current score.' aria-describedby='confidence-help'>"""
            rows.append(f"""<tr class='slot-card' data-slot='{esc(spec.slot_name)}' data-value-kind='{esc(spec.ui.value_schema.kind)}'>
{family_cell}<th scope='row'><span>{esc(spec.ui.label)}</span><small>{esc(spec.ui.help_text)}</small></th>
<td><label class='sr-only' for='slot-{esc(spec.slot_name)}-state'>Evidence state for {esc(spec.ui.label)}</label>
<select id='slot-{esc(spec.slot_name)}-state' name='{esc(spec.slot_name)}.state' data-state>{allowed}</select></td>
<td><label class='sr-only' for='slot-{esc(spec.slot_name)}-value'>Typed value for {esc(spec.ui.label)}</label>{_value_control(spec)}
<small id='slot-{esc(spec.slot_name)}-example' class='example-copy'>{esc(SLOT_EXAMPLES[spec.slot_name])}</small></td>
<td>{confidence}</td><td><details class='row-disclosure'><summary>Provenance</summary>{applicable}
<label class='compact-check'><input type='checkbox' name='{esc(spec.slot_name)}.verified_absence'> Verified absence</label>
<label>Checked date <input type='date' name='{esc(spec.slot_name)}.checked_at' aria-describedby='absence-date-example'></label>
</details></td></tr>""")
    return "".join(rows)


def _system_summary(status: Any, *, artifact_root: str, live: bool = True) -> str:
    active = "<p class='empty compact'>No active evaluation.</p>"
    if status.active_run_id:
        stage = status.current_stage or "lease acquired"
        active = f"""<div class='active-run'><span>Active</span>
<a href='/runs/{esc(status.active_run_id)}'>{esc(status.active_run_id)}</a>
<strong>{esc(stage.replace("_", " "))}</strong>
<small>{status.completed_stage_count} completed stage{"s" if status.completed_stage_count != 1 else ""} · persisted stage progress</small></div>"""
    freshness = "Live · local persisted state" if live else "Persisted local snapshot"
    return f"""<div class='rail-heading'><h2>System Status</h2><span class='live-label'>{freshness}</span></div>
<dl class='system-grid'><div><dt>Database</dt><dd class='state-success'>● {esc(status.database)}</dd></div>
<div><dt>Schema</dt><dd>{esc(status.schema_version)}</dd></div>
<div><dt>Worker</dt><dd>{esc(status.active_worker or "Unavailable")}</dd></div>
<div><dt>Lease</dt><dd>{esc(status.lease_expires_at or "No active lease")}</dd></div>
<div><dt>Queued</dt><dd>{status.queued_jobs}</dd></div><div><dt>Running</dt><dd>{status.running_jobs}</dd></div>
<div><dt>Attention</dt><dd>{status.attention_jobs}</dd></div><div><dt>Artifacts</dt><dd title='{esc(artifact_root)}'>{esc(artifact_root)}</dd></div></dl>{active}"""


def _history_summary(*, rows: Iterable[Any], query: dict[str, str], next_cursor: str | None) -> str:
    rows = tuple(rows)
    body_rows = (
        "".join(
            f"<tr><td>{esc(row.run.created_at)}</td><th scope='row'><a href='/runs/{esc(row.run.run_id)}'>{esc(row.run.run_id)}</a><small>{esc(row.subject_label or row.subject_id or row.run.seed_revision_id)}</small></th>"
            f"<td><span class='run-state state-{esc(row.run.state.value)}'>{esc(row.run.state.value.replace('_', ' '))}</span></td>"
            f"<td>{esc(row.run.mode.value)}</td><td>{esc(row.run.snapshot.profile)}</td>"
            f"<td>{esc(', '.join(map(str, row.actual_models)) or '—')}</td><td>{row.actual_cost}{' +' + str(row.possible_cost) + ' possible' if row.possible_cost else ''}</td></tr>"
            for row in rows
        )
        or "<tr><td colspan='7'>No evaluation runs yet. Saved and queued runs will appear here.</td></tr>"
    )
    next_link = ""
    if next_cursor:
        next_query = dict(query)
        next_query["cursor"] = next_cursor
        next_link = f"<a href='/history?{esc(urlencode(next_query))}'>Continue in full History</a>"

    def options(values: Iterable[str], selected: str | None) -> str:
        return "".join(
            f"<option value='{esc(value)}'{' selected' if selected == value else ''}>{esc(value.replace('_', ' ').title())}</option>"
            for value in values
        )

    return f"""<div class='rail-heading'><h2>Run History</h2><a href='/history'>Full History</a></div>
<form method='get' class='rail-filters' data-rail-filters><div class='rail-filter-primary'>
<label for='rail-run-id'>Run ID</label><input id='rail-run-id' name='run_id' value='{esc(query.get("run_id", ""))}' placeholder='e.g. run_01JAH9…'>
<label for='rail-profile'>Profile</label><select id='rail-profile' name='profile'><option value=''>Any</option>{options(("low", "medium", "high"), query.get("profile"))}</select>
<label for='rail-state'>Status</label><select id='rail-state' name='state'><option value=''>Any</option>{options(("queued", "running", "completed", "completed_degraded", "attention_required", "failed"), query.get("state"))}</select>
<label for='rail-mode'>Mode</label><select id='rail-mode' name='mode'><option value=''>Any</option>{options(("full", "reuse", "replicate", "rerender", "replay"), query.get("mode"))}</select></div>
<details><summary>Actual model, task, cost, archive</summary><div class='rail-filter-extra'>
<label for='rail-model'>Actual model</label><input id='rail-model' name='model' value='{esc(query.get("model", ""))}' placeholder='e.g. claude-sonnet-5'>
<label for='rail-task'>Actual task</label><input id='rail-task' name='task' value='{esc(query.get("task", ""))}' placeholder='e.g. research_r2'>
<label for='rail-cost'>Minimum known cost</label><input id='rail-cost' name='minimum_known_cost' type='number' min='0' step='0.0001' value='{esc(query.get("minimum_known_cost", ""))}' placeholder='e.g. 0.25'>
<label class='compact-check'><input name='include_archived' type='checkbox' value='true'{" checked" if query.get("include_archived") == "true" else ""}> Archived</label></div></details>
<div class='filter-actions'><button>Apply</button><a href='/'>Clear</a></div></form>
<div class='rail-table-scroll'><table class='history-table'><thead><tr><th>Queued</th><th>Run / subject</th><th>State</th><th>Mode</th><th>Profile</th><th>Model</th><th>Cost</th></tr></thead><tbody>{body_rows}</tbody></table></div>
<footer><span>{len(rows)} persisted run{"s" if len(rows) != 1 else ""} shown</span>{next_link}</footer>"""


def rail_fragments(
    *,
    status: Any,
    rows: Iterable[Any],
    query: dict[str, str],
    next_cursor: str | None,
    artifact_root: str,
) -> dict[str, str]:
    return {
        "system_html": _system_summary(status, artifact_root=artifact_root),
        "history_html": _history_summary(rows=rows, query=query, next_cursor=next_cursor),
    }


def run_lab(
    *,
    inventory: Iterable[Any],
    csrf: str,
    status: Any,
    history_rows: Iterable[Any],
    history_query: dict[str, str],
    history_next_cursor: str | None,
    artifact_root: str,
) -> str:
    signal_rows = _signal_inventory(inventory)
    body = f"""<main id='main-content' class='console-grid' data-rail-url='/rail'><div class='run-workspace'>
<div class='page-heading'><div><h1>Run Lab</h1><p>Build immutable seed → inspect payload → queue durable execution</p></div>
<span id='dirty-indicator' class='dirty-indicator' hidden>Draft · unsaved</span></div>
<section class='console-section subject-section' aria-labelledby='subject-heading'><h2 id='subject-heading'><span>01</span> Subject + Experiment</h2>
<form id='subject-form' data-durable-form novalidate><fieldset class='segmented-control'><legend>Subject action</legend>
<label><input type='radio' name='subject_action' value='new' checked> New</label>
<label><input type='radio' name='subject_action' value='clone'> Clone seed</label></fieldset>
<div class='subject-grid'><div><label for='display-name'>Display name</label><input id='display-name' name='display_name' required maxlength='200' placeholder='e.g. Alexandra Chen / Chen household'></div>
<div>
<label for='clone-subject-id'>Clone source subject ID <span class='optional'>(when cloning)</span></label>
<input id='clone-subject-id' name='clone_subject_id' placeholder='subj_01J8… (only when cloning)'></div></div><button type='submit'>Save subject</button></form>
<output id='subject-result' aria-live='polite'></output>
<form id='experiment-form' class='subform' data-durable-form novalidate><h3>Optional experiment</h3><div class='experiment-grid'>
<div><label for='experiment-subject-id'>Subject ID</label><input id='experiment-subject-id' name='subject_id' required placeholder='auto after subject save · subj_01J8…'></div>
<div><label for='experiment-title'>Title</label><input id='experiment-title' name='title' maxlength='240' required placeholder='e.g. Compare medium vs high research depth'></div>
<div><label for='experiment-hypothesis'>Hypothesis</label><textarea id='experiment-hypothesis' name='hypothesis' maxlength='2000' placeholder='e.g. High profile improves capacity evidence without identity drift'></textarea></div>
<div><label for='experiment-notes'>Notes</label><textarea id='experiment-notes' name='notes' maxlength='5000' placeholder='e.g. Baseline against prompt 12-v1.1; hold seed constant'></textarea></div></div>
<button type='submit'>Save experiment</button></form><output id='experiment-result' aria-live='polite'></output></section>
<section class='console-section' aria-labelledby='seed-heading'><h2 id='seed-heading'><span>02</span> Immutable Seed Revision</h2>
<form id='revision-form' data-durable-form aria-label='Structured seed assertions' novalidate>
<div class='identity-grid'><div><label for='seed-subject-id'>Subject ID</label><input id='seed-subject-id' name='subject_id' required placeholder='auto after save · subj_01J8…'></div>
<div><label for='seed-name'>Name</label><input id='seed-name' name='name' required maxlength='200' placeholder='e.g. Alexandra Chen'></div>
<div><label for='seed-municipality'>Municipality or region</label><input id='seed-municipality' name='municipality' required maxlength='120' placeholder='e.g. Brooklyn, NY · town or region'></div>
<div><label for='seed-age-band'>Age band</label><input id='seed-age-band' name='age_band' required maxlength='80' placeholder='e.g. 45–54'></div>
<div><label for='seed-spouse'>Spouse name <span class='optional'>(optional)</span></label><input id='seed-spouse' name='spouse_name' maxlength='200' placeholder='e.g. Michael Chen (optional)'></div>
<div><label for='seed-occupation'>Occupation hint <span class='optional'>(optional)</span></label><input id='seed-occupation' name='occupation_hint' maxlength='200' placeholder='e.g. Founder, Northstar Analytics'></div></div>
<div class='inventory-heading'><h3>Typed Signal Inventory · {len(SLOT_EXAMPLES)}</h3><p id='confidence-help'>Confidence is preserved with provenance and does not change the current score. Current scoring uses the slot state at full configured weight.</p></div>
<div class='signal-table-scroll'><table class='signal-table'><thead><tr><th>Group</th><th>Signal</th><th>State</th><th>Typed value / example</th><th>Confidence</th><th>Disclosure</th></tr></thead><tbody>{signal_rows}</tbody></table></div>
<datalist id='confidence-presets'><option data-confidence='0.60' value='0.60'></option><option data-confidence='0.70' value='0.70'></option><option data-confidence='0.85' value='0.85'></option></datalist>
<div class='inventory-footer'><p id='absence-date-example' class='help'>Absence checked date example: 2026-07-31. Provenance is required only for an ABSENT assertion.</p>
<div class='section-actions'><button type='submit'>Save revision</button></div></div></form>
<output id='revision-result' aria-live='polite'></output></section>
<section class='console-section' aria-labelledby='run-heading'><h2 id='run-heading'><span>03</span> Preflight + Queue</h2>
<form id='run-form' novalidate><div class='preflight-strip'><div><label for='run-seed-id'>Seed revision ID</label><input id='run-seed-id' name='seed_revision_id' required placeholder='auto after revision save · rev_01J…'></div>
<div><label for='run-experiment-id'>Experiment ID <span class='optional'>(optional)</span></label><input id='run-experiment-id' name='experiment_id' placeholder='auto after experiment save · exp_01J… (optional)'></div>
<fieldset class='segmented-control'><legend>LLM execution</legend>
<label><input type='radio' name='execution' value='remote' checked><span>Remote</span></label>
<label><input type='radio' name='execution' value='local'><span>Local CLI</span></label></fieldset>
<fieldset class='profile-selector'><legend>Profile</legend>
<label><input type='radio' name='profile' value='low' checked><span>Low</span></label>
<label><input type='radio' name='profile' value='medium'><span>Medium</span></label>
<label><input type='radio' name='profile' value='high'><span>High</span></label></fieldset>
<div><label for='run-mode'>Run mode</label><select id='run-mode' name='mode'>
<option value='full'>Full</option><option value='reuse'>Reuse research</option><option value='replicate'>Fresh replicate</option>
<option value='rerender'>Re-render only</option><option value='replay'>Deterministic replay</option></select></div>
<div><label for='source-run-id'>Source run ID <span class='optional'>(derived modes)</span></label><input id='source-run-id' name='source_run_id' placeholder='run_01J… (required for derived modes)'></div>
<div><label for='cache-generation'>Cache generation <span class='optional'>(optional)</span></label><input id='cache-generation' name='cache_generation' placeholder='e.g. aug-2026-r1'></div>
<div class='queue-actions'><button type='submit'>Build exact preflight</button><button id='queue-run' type='button' disabled>Queue durable run</button></div></div></form>
<output id='run-result' aria-live='polite'></output><section id='preflight-detail' class='preflight' aria-live='polite' hidden></section></section>
<div role='status' aria-live='polite' id='durable-progress' class='sr-only'>No evaluation queued.</div></div>
<aside class='operations-rail' aria-label='Operations rail'><section id='system-rail-content' class='rail-section system-rail' aria-live='polite'>{_system_summary(status, artifact_root=artifact_root)}</section>
<section id='history-rail-content' class='rail-section history-rail'>{_history_summary(rows=history_rows, query=history_query, next_cursor=history_next_cursor)}</section>
<p id='rail-refresh-status' class='rail-refresh-status' role='status' aria-live='polite'></p></aside></main>"""
    return page("Run Lab", body, csrf=csrf)


STATE_HELP = {
    "ambiguous": "Identity remained ambiguous. Review candidates before another run.",
    "not_found": "No adequate public footprint was found. This is distinct from refusal.",
    "rejected": "A deterministic or adversarial gate rejected the output.",
    "completed_degraded": "The run completed with an explicitly degraded dossier.",
    "held_budget": "Execution stopped at the persisted budget boundary.",
    "parked": "A provider outcome is unknown; inspect possible spend before retrying.",
    "attention_required": "Operator attention is required; automatic retry is disabled.",
    "failed": "A technical failure ended the run. Inspect the trace for the exact stage.",
    "cancelled": "The durable cancellation request stopped subsequent work.",
    "completed": "All planned work reached a terminal result.",
}


def _coverage_panel_html(coverage: Any) -> str:
    """Render the persisted coverage projection.

    Built from the persisted :class:`~mip_contracts.render.CoveragePanel` and the shared
    ``mip_contracts.coverage`` helpers, not from a hand copy of the assembler's arithmetic.
    The copy this replaced had its own family list, its own titles, its own glyph table and
    an unconditional "weighted completeness" label that contradicted the delivered artifact
    whenever a household had no score.

    Workbench displays the *correlated* ``RenderDoc``, so nothing here recomputes from
    mutable current store state (Issue #71, workbench rule).
    """
    panel = CoveragePanel.model_validate(coverage)
    summary = summarize(panel)

    families_html = []
    for family in FAMILY_ORDER:
        family_segments = [seg for seg in panel.segments if seg.family is family]
        if not family_segments:
            continue
        family_weight = sum(seg.value_weight for seg in family_segments)
        title = FAMILY_TITLES.get(family, family.value)
        cells = []
        for seg in family_segments:
            width_pct = (
                round(seg.value_weight / family_weight * 100.0, 2) if family_weight > 0 else 0.0
            )
            label = accessible_label(seg)
            cells.append(
                f"<td class='coverage-segment state-{esc(seg.state.value.lower())}'"
                f" style='width: {width_pct}%;'"
                f" title='{esc(label)}' aria-label='{esc(label)}'>"
                f"<span class='glyph'>{STATE_GLYPHS.get(seg.state, '\u00b7')}</span>"
                f" <span class='label'>{esc(seg.label)}</span></td>"
            )
        families_html.append(
            f"<div class='coverage-family-row'>"
            f"<div class='coverage-family-title'>{esc(title)}</div>"
            f"<table class='coverage-bar' role='presentation'><tr>{''.join(cells)}</tr></table>"
            f"</div>"
        )

    detail_rows = "".join(
        f"<tr><td>{esc(FAMILY_TITLES.get(seg.family, seg.family.value))}</td>"
        f"<td>{esc(seg.label)} (<code>{esc(seg.slot)}</code>)</td>"
        f"<td><span class='glyph'>{STATE_GLYPHS.get(seg.state, '\u00b7')}</span>"
        f" {esc(seg.state.value)}</td>"
        f"<td>{esc(fmt_weight(seg.value_weight))}</td></tr>"
        for seg in panel.segments
    )

    return (
        "<section class='picture-completeness'><h4>Picture completeness</h4>"
        "<div class='coverage-panel'>"
        f"<div class='coverage-summary'>{esc(summary.summary_text)}</div>"
        f"<div class='coverage-legend'>{esc(summary.legend_text)}</div>"
        f"<div class='coverage-visual'>{''.join(families_html)}</div>"
        "<table class='coverage-table'>"
        "<caption class='sr-only'>Detailed slot coverage table</caption>"
        "<thead><tr><th scope='col'>Family</th><th scope='col'>Signal</th>"
        "<th scope='col'>State</th><th scope='col'>Weight</th></tr></thead>"
        f"<tbody>{detail_rows}</tbody></table>"
        f"<div class='coverage-note'>{esc(summary.note_text)}</div>"
        "</div></section>"
    )


#: What a conflict set says about itself before an operator reads a single record. The
#: unresolved wording is deliberately not "needs a decision here": nothing on this page can
#: take one (see :func:`_conflicts`).
RESOLUTION_HELP = {
    "unresolved": (
        "Unresolved — no appended record settles this proposition, and none of the "
        "competing records resolves a slot."
    ),
    "resolved_by_time": "Resolved by time, on the stated rationale of an appended record.",
    "corrected": "Corrected by an appended correction record; the original is retained.",
    "superseded": "Superseded by a later record; the superseded record is retained.",
    "human_dispositioned": "Dispositioned by the named human recorded below.",
}


def _record_domain(record: Any) -> str:
    """The record's domain subtype and its subject, when it carries one (#252–#254, #256).

    ``detail`` is a union with one member per domain issue, so the *subject* of the subtype
    is whatever that domain names: an organization for a role, the company, fund or charity
    a figure is about for a financial record, a municipality or region for a regional tie,
    an institution for an education record. The lookup is by name and degrades to the
    subtype alone rather than raising, because a conflict row that crashed on a payload
    shape it had not been taught would take down the one surface whose whole purpose is
    showing an operator every competing record.

    A regional tie's subject is its municipality (#254 §2.2); a situs address, where a deed
    supplies one, lives on the deed row, not on the tie. A financial record's *amount* is not
    printed here either: this column says what kind of record it is, and whose amount a
    figure is (#253 §2.2) is a judgment the dossier states in full rather than a conflict
    row abbreviates. An education record's **dates and identity anchor** are likewise not
    printed here: stated-versus-estimated is the distinction #256 turns on and a conflict
    row that abbreviated it would be the one place the two look alike.
    """
    detail = getattr(record, "detail", None)
    if detail is None:
        return ""
    subtype = detail.subtype.value.replace("_", " ")
    subject = (
        getattr(detail, "organization_name", None)
        or getattr(detail, "entity_name", None)
        or getattr(detail, "region_label", None)
        or getattr(detail, "institution_name", None)
    )
    return f" · {esc(subtype)} @ {esc(subject)}" if subject else f" · {esc(subtype)}"


def _record_attachment(record: Any) -> str:
    """Which profiled adult this record attaches to, or the household (ADR-0023)."""
    person = getattr(record, "person_id", None)
    return f" · profile {esc(person)}" if person else ""


def _conflict_records_table(conflict: ConflictSet) -> str:
    """Every competing record, oldest first. Never a subset, and never a winner.

    Each row carries the four things ADR-0021 §9 names — date, source, ``candidate_slot``
    and resolution state — plus the temporal status and subject attribution, because a
    record that reads as current, personal and contested is three different judgments and
    the operator has to see all three.

    Issue #252 added two more, where a record has them: the domain subtype with its
    organization, and the profiled adult the record attaches to. Both belong here for the
    same reason the attribution does — "Chairman of the Northside Rotary, contested" and "chairman,
    contested" are different amounts of help, and which *person* a contested record is
    about is exactly what a two-adult household makes ambiguous.
    """
    rows = "".join(
        f"<tr data-record-id='{esc(record.record_id)}'>"
        f"<td>{esc(record.source_date.isoformat() if record.source_date else 'undated')}</td>"
        f"<td>{esc(record.claim)}</td>"
        f"<td>{esc(record.record_kind.value)} · {esc(record.category.value)}"
        f"{_record_domain(record)}</td>"
        f"<td>{esc(record.temporal_status.value)} · {esc(record.subject_attribution.value)}"
        f"{_record_attachment(record)}</td>"
        f"<td>{esc(record.candidate_slot or 'none')}</td>"
        f"<td>{esc(record.resolution_state.value)}</td>"
        f"<td><a href='{esc(record.source_url)}' rel='noreferrer'>Source</a></td>"
        f"<td>{esc(record.record_id)}</td></tr>"
        for record in conflict.records
    )
    return (
        "<div class='table-scroll'><table><caption class='sr-only'>Competing records for "
        f"{esc(conflict.proposition_key)}</caption><thead><tr>"
        "<th scope='col'>Source date</th><th scope='col'>Claim</th>"
        "<th scope='col'>Kind · category</th><th scope='col'>Temporal · attribution</th>"
        "<th scope='col'>Candidate slot</th><th scope='col'>Resolution</th>"
        "<th scope='col'>Evidence</th><th scope='col'>Record ID</th>"
        f"</tr></thead><tbody>{rows}</tbody></table></div>"
    )


def _conflict_set(conflict: ConflictSet) -> str:
    state = conflict.resolution_state.value
    resolution = conflict.resolution
    rationale = (
        f"<dt>Rationale</dt><dd>{esc(resolution.resolution_rationale)}</dd>"
        f"<dt>Resolution version</dt><dd>{resolution.resolution_version}</dd>"
        + (
            f"<dt>Decided by</dt><dd>{esc(resolution.resolved_by_human)}</dd>"
            if resolution.resolved_by_human
            else ""
        )
        if resolution is not None
        else ""
    )
    return (
        f"<article class='conflict-set conflict-{esc(state)}'"
        f" data-proposition-key='{esc(conflict.proposition_key)}'>"
        f"<h3>Proposition <code>{esc(conflict.proposition_key)}</code></h3>"
        f"<p>{esc(RESOLUTION_HELP.get(state, state))}</p>"
        "<dl class='summary-grid'>"
        f"<dt>Status</dt><dd>{esc(state)}</dd>"
        f"<dt>Competing records</dt><dd>{conflict.size}</dd>"
        f"<dt>Distinct sources</dt><dd>{len(conflict.distinct_sources)}</dd>"
        f"<dt>Disputed field</dt><dd>{esc(', '.join(conflict.disputed_fields) or 'whole claim')}</dd>"
        f"<dt>Candidate slot</dt><dd>{esc(', '.join(conflict.candidate_slots) or 'none')}</dd>"
        f"<dt>Underlying events</dt><dd>{esc(', '.join(conflict.underlying_event_keys) or 'none')}</dd>"
        f"{rationale}</dl>"
        f"{_conflict_records_table(conflict)}</article>"
    )


def _conflicts(detail: Any) -> str:
    """The ADR-0021 §9 conflict-set surface: competing records, grouped and read-only.

    Read-only is the design, not an omission. A resolution in this architecture is an
    appended record carrying a written rationale and — for a human disposition — a named
    human; a button here would let a click produce one without either, which is precisely
    the "model preference is not named-human judgment" line ADR-0021 §6 draws. So the
    Workbench shows the operator what is contested and leaves the settling to the append
    path.

    The counts alongside matter as much as the sets: three conflicts out of three retained
    records and three out of ninety are very different states of a household, and a page
    that printed only the conflicts would read identically in both.
    """
    records = tuple(getattr(detail, "evidence_records", ()) or ())
    if not records:
        return (
            "<p class='empty'>No retained research evidence for this run's sandbox "
            "household. Retention is not an expected outcome of every run: a claim becomes a "
            "record only when it is sourced, confirmed and has no open slot to resolve.</p>"
        )
    conflicts = conflict_sets(records)
    unresolved = sum(1 for conflict in conflicts if not conflict.is_resolved)
    contested = sum(conflict.size for conflict in conflicts)
    lede = (
        f"{len(records)} retained record{'' if len(records) == 1 else 's'}, "
        f"{contested} of them contesting {len(conflicts)} "
        f"proposition{'' if len(conflicts) == 1 else 's'} "
        f"({unresolved} unresolved); {len(uncontested(records))} uncontested. "
        "Evidence records resolve no slot, carry no score, and count toward no completeness "
        "measure. Nothing on this page settles a conflict — a resolution is an appended "
        "record with a written rationale, and a human disposition additionally names the "
        "human who made it."
    )
    if not conflicts:
        return (
            f"<p>{esc(lede)}</p><p class='empty'>No retained record contests another. Every "
            "record either carries no proposition key or is the only record under its "
            "own.</p>"
        )
    return f"<p>{esc(lede)}</p>" + "".join(_conflict_set(conflict) for conflict in conflicts)


def _dossier(detail: Any) -> str:
    if not detail.dossiers:
        return "<p class='empty'>No dossier artifact is available for this run.</p>"
    rendered = []
    for dossier in detail.dossiers:
        doc = dossier.get("doc") or {}
        rendered.append(
            f"<article class='dossier'><h3>{esc(doc.get('title') or 'Member dossier')}</h3>"
        )
        for section in doc.get("sections", []):
            coverage = section.get("coverage")
            if coverage:
                rendered.append(_coverage_panel_html(coverage))
                continue

            rows = "".join(
                f"<li data-lineage-slot='{esc(row.get('slot'))}'><span aria-hidden='true'>{esc(row.get('state_glyph'))}</span> {esc(row.get('text'))}"
                f" <small>{esc(row.get('source_date') or 'undated')} · {esc(row.get('source_url') or 'local evidence')}</small></li>"
                for row in section.get("rows", [])
            )
            sentences = "".join(
                f"<p data-lineage-slots='{esc(','.join(ref.get('slot', '') for ref in sentence.get('slot_refs', [])))}'>{esc(sentence.get('text'))}</p>"
                for sentence in section.get("sentences", [])
            )
            rendered.append(
                f"<section><h4>{esc(section.get('name', 'Section'))}</h4>{sentences}<ul>{rows}</ul></section>"
            )
        rendered.append("</article>")
    return "".join(rendered)


def result(detail: Any, *, csrf: str) -> str:
    run = detail.run
    state = getattr(run.state, "value", str(run.state))
    if state == "created" and getattr(detail, "job", None) is not None:
        state = getattr(detail.job.state, "value", str(detail.job.state))
    scores = (
        "".join(
            f"<article class='metric-card'><h3>Score</h3><dl><dt>Evidence strength</dt><dd>{esc(score.get('evidence_strength'))}</dd>"
            f"<dt>Capacity</dt><dd>{esc(score.get('capacity_norm'))}</dd><dt>Fit</dt><dd>{esc(score.get('fit'))}</dd>"
            f"<dt>Tier</dt><dd>{esc(score.get('tier'))}</dd><dt>Completeness</dt><dd>{esc(score.get('completeness'))}</dd>"
            f"<dt>Reasons</dt><dd>{esc(', '.join(map(str, score.get('reason_codes', []))))}</dd></dl></article>"
            for score in detail.scores
        )
        or "<p class='empty'>No correlated score yet.</p>"
    )
    claims = (
        "".join(
            f"<tr><td>{esc(claim.get('claim'))}</td><td>{esc(claim.get('state'))}</td><td>{esc(claim.get('mapped_slot'))}</td>"
            f"<td><a href='{esc(claim.get('source_url'))}' rel='noreferrer'>Source</a></td><td>{esc(claim.get('claim_id'))}</td></tr>"
            for claim in detail.research_claims
        )
        or "<tr><td colspan='5'>No research claims.</td></tr>"
    )
    slots = (
        "".join(
            f"<tr><td>{esc(slot.get('slot_name'))}</td><td>{esc(slot.get('state'))}</td><td>{esc(slot.get('fact_ref'))}</td>"
            f"<td>{esc(slot.get('resolved_by'))}</td><td>{'Yes' if slot.get('research_contributed') else 'No'}</td></tr>"
            for slot in detail.slot_values
        )
        or "<tr><td colspan='5'>No sandbox slots.</td></tr>"
    )
    provider_ids = ", ".join(str(call.call_id) for call in detail.calls) or "no provider call"
    lineage = (
        "".join(
            f"<li><strong>Dossier slot {esc(claim.get('mapped_slot') or 'unmapped')}</strong> → fact-backed claim {esc(claim.get('claim_id'))}"
            f" → research run {esc(claim.get('run_id'))} → research/render review → provider attempt(s) {esc(provider_ids)}</li>"
            for claim in detail.research_claims
        )
        or "<li>No sentence-to-provider lineage is available.</li>"
    )
    gates = (
        "".join(
            f"<li><strong>{esc(gate.get('gate_kind'))}</strong>: {esc(gate.get('outcome') or gate.get('passed'))} {esc(gate.get('reasons'))}</li>"
            for gate in detail.gate_proofs
        )
        or "<li>No gate outcome recorded.</li>"
    )
    stages = (
        "".join(
            f"<tr><td>{esc(stage.stage)}</td><td>{esc(stage.state.value)}</td><td>{stage.attempt}</td><td>{esc(stage.cache_outcome.value)}</td><td>{esc(stage.detail)}</td></tr>"
            for stage in detail.stages
        )
        or "<tr><td colspan='5'>No stage events.</td></tr>"
    )
    calls = (
        "".join(
            f"<tr data-call-id='{esc(call.call_id)}'><td>{esc(call.task.value)}</td><td>{esc(call.model or 'unknown')}</td>"
            f"<td>{esc(call.outcome.value)}</td><td>{call.duration_ms} ms</td><td>{call.cost}</td><td>{call.possible_cost_high}</td></tr>"
            for call in detail.calls
        )
        or "<tr><td colspan='6'>No correlated provider attempts.</td></tr>"
    )
    artifacts = (
        "".join(
            f"<li>{esc(artifact.kind.value)} · {esc(artifact.artifact_id)} · checksum {esc(artifact.checksum or 'unavailable')}"
            + (
                f" · <a href='/runs/{esc(run.run_id)}/artifacts/{esc(artifact.artifact_id)}/download'>Download local file</a>"
                if artifact.location
                else ""
            )
            + "</li>"
            for artifact in detail.artifacts
        )
        or "<li>No local artifacts.</li>"
    )
    feedback = (
        "".join(
            f"<li>{esc(row.scope.value)} · {esc(row.label.value)} · rubric {esc(row.rubric_version)} · {esc(row.response)}</li>"
            for row in detail.feedback
        )
        or "<li>No human feedback.</li>"
    )
    terminal = state in {
        "completed",
        "completed_degraded",
        "parked",
        "held_budget",
        "ambiguous",
        "not_found",
        "rejected",
        "cancelled",
        "attention_required",
        "failed",
        "archived",
    }
    lifecycle_actions = (
        f"<form class='json-action' data-action='/runs/{esc(run.run_id)}/archive'>"
        "<button>Archive from default history</button></form>"
        if terminal and state != "archived"
        else f"<form class='json-action' data-action='/runs/{esc(run.run_id)}/cancel'>"
        "<button>Request cancellation</button></form>"
        if not terminal
        else "<p class='empty'>No lifecycle action is available for this state.</p>"
    )
    body = f"""<main id='main-content' data-run-id='{esc(run.run_id)}' data-run-state='{esc(state)}'><div class='page-heading'><div><p class='eyebrow'>Run {esc(run.run_id)}</p>
<h1>Evaluation result</h1><p>{esc(STATE_HELP.get(state, "Execution is still in progress."))}</p></div>
<span class='status-chip state-{esc(state)}'>{esc(state.replace("_", " ").title())}</span></div>
<section aria-labelledby='dossier-heading'><h2 id='dossier-heading'>Dossier</h2>{_dossier(detail)}</section>
<section aria-labelledby='score-heading'><h2 id='score-heading'>Score and reasons</h2>{scores}</section>
<section aria-labelledby='evidence-heading'><h2 id='evidence-heading'>Evidence lineage</h2>
<p>Every row below is scoped to this run. Follow sentence slot references to slot facts, research review, and provider attempts.</p>
<ol class='evidence-chain'>{lineage}</ol>
<div class='table-scroll'><table><caption>Research claims</caption><thead><tr><th>Claim</th><th>State</th><th>Mapped slot</th><th>Evidence</th><th>Claim ID</th></tr></thead><tbody>{claims}</tbody></table></div>
<div class='table-scroll'><table><caption>Resolved slots</caption><thead><tr><th>Slot</th><th>State</th><th>Fact</th><th>Resolved by</th><th>Research touched</th></tr></thead><tbody>{slots}</tbody></table></div></section>
<section aria-labelledby='conflict-heading'><h2 id='conflict-heading'>Retained evidence and conflict sets</h2>{_conflicts(detail)}</section>
<section aria-labelledby='gates-heading'><h2 id='gates-heading'>Identity and gates</h2><ul>{gates}</ul></section>
<section aria-labelledby='trace-heading'><h2 id='trace-heading'>Trace and cost</h2>
<dl class='summary-grid'><dt>Profile</dt><dd>{esc(run.snapshot.profile)}</dd><dt>Mode</dt><dd>{esc(run.mode.value)}</dd>
<dt>Actual cost</dt><dd>{detail.actual_cost}</dd><dt>Possible cost</dt><dd>{detail.possible_cost}</dd>
<dt>Inherited</dt><dd>{detail.inherited_cost}</dd><dt>Cache generation</dt><dd>{esc(run.snapshot.cache_generation)}</dd></dl>
<dl class='summary-grid'><dt>Configuration hash</dt><dd>{esc(run.snapshot.config_hash)}</dd>
<dt>Prompt versions</dt><dd>{esc(run.snapshot.prompt_versions)}</dd><dt>Scoring version</dt><dd>{esc(run.snapshot.score_version)}</dd>
<dt>Code version</dt><dd>{esc(run.snapshot.code_version)}</dd><dt>Schema version</dt><dd>{esc(run.snapshot.schema_version)}</dd></dl>
<div class='table-scroll'><table><caption>Stage trace</caption><thead><tr><th>Stage</th><th>State</th><th>Attempt</th><th>Cache</th><th>Detail</th></tr></thead><tbody>{stages}</tbody></table></div>
<div class='table-scroll'><table><caption>Provider attempts and actual models</caption><thead><tr><th>Task</th><th>Actual model</th><th>Outcome</th><th>Latency</th><th>Known cost</th><th>Possible</th></tr></thead><tbody>{calls}</tbody></table></div></section>
<section aria-labelledby='artifact-heading'><h2 id='artifact-heading'>Local artifacts</h2><ul>{artifacts}</ul></section>
<section aria-labelledby='feedback-heading'><h2 id='feedback-heading'>Human feedback</h2><ul>{feedback}</ul>
<form class='json-action' data-action='/feedback'><input type='hidden' name='scope' value='run'><input type='hidden' name='run_id' value='{esc(run.run_id)}'>
<input type='hidden' name='rubric_version' value='phase6-v1'><label for='run-label'>Overall label</label>
<select id='run-label' name='label'><option value='accurate'>Accurate</option><option value='inaccurate'>Inaccurate</option><option value='unsupported'>Unsupported</option></select>
<label for='run-usefulness'>Overall usefulness (1–5)</label><input id='run-usefulness' name='response.overall_usefulness' type='number' min='1' max='5' required placeholder='e.g. 4'>
<label for='run-note'>Concise note</label><textarea id='run-note' name='response.note' maxlength='500' placeholder='e.g. Strong identity grounding; regional tie needs a newer source'></textarea><button>Append feedback</button></form></section>
<section aria-labelledby='lifecycle-heading'><h2 id='lifecycle-heading'>Run lifecycle</h2>{lifecycle_actions}</section>
<p><a href='/history'>Back to History</a></p><div id='run-progress' role='status' aria-live='polite'></div></main>"""
    return page(f"Run {run.run_id}", body, csrf=csrf)


def history(
    *, rows: Iterable[Any], query: dict[str, str], csrf: str, next_cursor: str | None
) -> str:
    body_rows = (
        "".join(
            f"<tr><td><a href='/runs/{esc(row.run.run_id)}'>{esc(row.run.run_id)}</a><small>{esc(row.subject_label or row.subject_id or row.run.seed_revision_id)}</small></td><td>{esc(row.run.created_at)}</td>"
            f"<td>{esc(row.run.state.value)}</td><td>{esc(row.run.mode.value)}</td><td>{esc(row.run.snapshot.profile)}</td>"
            f"<td>{esc(', '.join(map(str, row.actual_models)) or '—')}</td><td>{row.actual_cost}</td><td>{row.possible_cost}</td></tr>"
            for row in rows
        )
        or "<tr><td colspan='8'>No evaluation runs match this exact filter.</td></tr>"
    )
    next_link = ""
    if next_cursor:
        next_query = dict(query)
        next_query["cursor"] = next_cursor
        next_link = f"<a class='button secondary' href='/history?{esc(urlencode(next_query))}'>Next page</a>"
    body = f"""<main id='main-content'><div class='page-heading'><div><p class='eyebrow'>Immutable runs</p><h1>History</h1>
<p>Filters operate on persisted execution and actual provider facts.</p></div></div>
<form method='get' class='filter-panel'><div class='field-grid'>
<div><label for='filter-run'>Run ID</label><input id='filter-run' name='run_id' value='{esc(query.get("run_id", ""))}' placeholder='e.g. run_01JAH9…'></div>
<div><label for='filter-profile'>Profile</label><select id='filter-profile' name='profile'><option value=''>Any</option>{"".join(f"<option value='{p}'{' selected' if query.get('profile') == p else ''}>{p.title()}</option>" for p in ("low", "medium", "high"))}</select></div>
<div><label for='filter-model'>Actual model</label><input id='filter-model' name='model' value='{esc(query.get("model", ""))}' placeholder='e.g. claude-sonnet-5'></div>
<div><label for='filter-task'>Actual task</label><input id='filter-task' name='task' value='{esc(query.get("task", ""))}' placeholder='e.g. research_r2'></div>
<div><label for='filter-state'>Status</label><select id='filter-state' name='state'><option value=''>Any</option>{"".join(f"<option value='{state}'{' selected' if query.get('state') == state else ''}>{state.replace('_', ' ').title()}</option>" for state in ("queued", "running", "completed", "completed_degraded", "ambiguous", "not_found", "rejected", "attention_required", "failed", "archived"))}</select></div>
<div><label for='filter-mode'>Mode</label><select id='filter-mode' name='mode'><option value=''>Any</option>{"".join(f"<option value='{mode}'{' selected' if query.get('mode') == mode else ''}>{mode.title()}</option>" for mode in ("full", "reuse", "replicate", "rerender", "replay"))}</select></div>
<div><label for='filter-min-cost'>Minimum known cost</label><input id='filter-min-cost' name='minimum_known_cost' type='number' min='0' step='0.0001' value='{esc(query.get("minimum_known_cost", ""))}' placeholder='e.g. 0.25'></div>
<div><label><input name='include_archived' type='checkbox' value='true'{" checked" if query.get("include_archived") == "true" else ""}> Include archived</label></div></div>
<button>Apply filters</button><a href='/history'>Clear</a></form>
<div class='table-scroll'><table><caption>Evaluation run history</caption><thead><tr><th>Run</th><th>Queued</th><th>Status</th><th>Mode</th><th>Profile</th><th>Actual models</th><th>Known cost</th><th>Possible cost</th></tr></thead><tbody>{body_rows}</tbody></table></div>{next_link}
<section><h2>Create comparison</h2><form class='json-action' data-action='/comparisons'>
<label>Run IDs (comma separated) <input name='run_ids' required placeholder='e.g. run_01JAH7…, run_01JAH9…'></label><label>Explicitly varied dimension
<select name='varied_dimension'><option value='profile'>Profile</option><option value='cache'>Cache</option><option value='prompts'>Prompts</option><option value='scoring'>Scoring</option><option value='code'>Code</option></select></label>
<button>Create server-checked comparison</button></form></section></main>"""
    return page("History", body, csrf=csrf)


def comparison(detail: Any, *, csrf: str) -> str:
    if detail is None:
        return page(
            "Comparison not found",
            "<main id='main-content'><h1>Comparison not found</h1></main>",
            csrf=csrf,
        )
    columns = "".join(
        f"<th scope='col'><a href='/runs/{esc(run.run.run_id)}'>{esc(run.run.run_id)}</a></th>"
        for run in detail.runs
    )

    def aligned(label: str, renderer) -> str:
        return f"<tr><th scope='row'>{esc(label)}</th>{''.join(f'<td>{renderer(run)}</td>' for run in detail.runs)}</tr>"

    rows = "".join(
        (
            aligned("Dossier", lambda run: _dossier(run)),
            aligned("Claims", lambda run: esc(len(run.research_claims))),
            aligned(
                "Slots",
                lambda run: (
                    "<ul>"
                    + "".join(
                        f"<li>{esc(slot.get('slot_name'))}: {esc(slot.get('state'))}</li>"
                        for slot in run.slot_values
                    )
                    + "</ul>"
                ),
            ),
            aligned("Score", lambda run: esc(run.scores[-1] if run.scores else "Unavailable")),
            aligned("Gates", lambda run: esc(run.gate_proofs)),
            aligned(
                "Actual routes",
                lambda run: (
                    "<ul>"
                    + "".join(
                        f"<li>{esc(call.task.value)} → {esc(call.model)}</li>" for call in run.calls
                    )
                    + "</ul>"
                ),
            ),
            aligned(
                "Cost",
                lambda run: (
                    f"Known {run.actual_cost}; possible {run.possible_cost}; inherited {run.inherited_cost}"
                ),
            ),
            aligned("Feedback", lambda run: esc([row.label.value for row in run.feedback])),
        )
    )
    control = "Controlled" if detail.comparison.controlled else "Uncontrolled"
    changed = ", ".join(detail.comparison.changed_dimensions) or "none"
    run_options = "".join(
        f"<option value='{esc(run.run.run_id)}'>{esc(run.run.run_id)}</option>"
        for run in detail.runs
    )
    body = f"""<main id='main-content'><div class='page-heading'><div><p class='eyebrow'>{esc(control)}</p><h1>Compare runs</h1>
<p>Explicitly varied: {esc(detail.comparison.varied_dimension)}. Changed dimensions: {esc(changed)}.</p></div></div>
<div class='table-scroll comparison-scroll'><table class='comparison-table'><thead><tr><th>Dimension</th>{columns}</tr></thead><tbody>{rows}</tbody></table></div>
<section><h2>Comparison rubric</h2><form class='json-action' data-action='/feedback'>
<input type='hidden' name='scope' value='comparison'><input type='hidden' name='comparison_id' value='{esc(detail.comparison.comparison_id)}'>
<input type='hidden' name='rubric_version' value='phase6-v1'><input type='hidden' name='label' value='preferred'>
<label for='preferred-run'>Preferred run</label><select id='preferred-run' name='response.preferred_run_id'>{run_options}</select>
<label for='comparison-usefulness'>Overall usefulness (1–5)</label><input id='comparison-usefulness' name='response.overall_usefulness' type='number' min='1' max='5' placeholder='e.g. 4'>
<label for='comparison-note'>Note</label><textarea id='comparison-note' name='response.note' maxlength='500' placeholder='e.g. Medium preserved grounding with materially lower cost'></textarea>
<button>Append comparison feedback</button></form></section></main>"""
    return page("Compare", body, csrf=csrf)


def review(*, details: Iterable[Any], csrf: str) -> str:
    items = []
    for detail in details:
        problem_calls = [
            call for call in detail.calls if call.outcome.value not in {"completed", "intended"}
        ]
        for claim in detail.research_claims:
            correction = ""
            if detail.render_ids:
                correction = f"""<details><summary>Correct this claim and queue derived re-render</summary>
<form class='json-action' data-action='/corrections'><input type='hidden' name='run_id' value='{esc(detail.run.run_id)}'>
<input type='hidden' name='claim_id' value='{esc(claim.get("claim_id"))}'><input type='hidden' name='correction.render_id' value='{esc(detail.render_ids[0])}'>
<input type='hidden' name='correction.disposition' value='corrected'><input type='hidden' name='correction.claim_ref' value='{esc(claim.get("claim_id"))}'>
<label>Correction note <textarea name='correction.note' required maxlength='500' placeholder='e.g. Source refers to a different person with the same name'></textarea></label>
<button>Apply correction and queue re-render</button></form></details>"""
            items.append(f"""<article class='review-card'><h2>{esc(claim.get("claim"))}</h2>
<p>Run <a href='/runs/{esc(detail.run.run_id)}'>{esc(detail.run.run_id)}</a> · {esc(claim.get("state"))} · {esc(claim.get("mapped_slot"))}</p>
<form class='json-action' data-action='/feedback'><input type='hidden' name='scope' value='claim'>
<input type='hidden' name='run_id' value='{esc(detail.run.run_id)}'><input type='hidden' name='claim_id' value='{esc(claim.get("claim_id"))}'>
<input type='hidden' name='rubric_version' value='phase6-v1'><label>Human label <select name='label'>
<option value='useful_new'>Useful and new</option><option value='correct_known'>Correct, already known</option>
<option value='inaccurate'>Incorrect</option><option value='stale'>Stale</option><option value='wrong_identity'>Wrong identity</option>
<option value='unsupported'>Unsupported</option><option value='irrelevant'>Irrelevant</option><option value='sensitive'>Too sensitive</option></select></label>
<button>Append claim label</button></form>{correction}</article>""")
        for call in problem_calls:
            items.append(
                f"<article class='review-card'><h2>Provider attention</h2><p>Run <a href='/runs/{esc(detail.run.run_id)}'>{esc(detail.run.run_id)}</a>: {esc(call.task.value)} is {esc(call.outcome.value)}; possible cost {call.possible_cost_high}.</p></article>"
            )
    body = f"""<main id='main-content'><div class='page-heading'><div><p class='eyebrow'>Human annotations</p><h1>Review Queue</h1>
<p>Labels append to learning history and never modify evidence.</p></div></div>{"".join(items) or '<p class="empty">No current claims or attention-required provider attempts.</p>'}</main>"""
    return page("Review Queue", body, csrf=csrf)


def quality(*, cohorts: Iterable[Any], selected: Any | None, metric: Any | None, csrf: str) -> str:
    options = "".join(
        f"<option value='{esc(row.cohort_id)}'{' selected' if selected and row.cohort_id == selected.cohort_id else ''}>{esc(row.name)}</option>"
        for row in cohorts
    )
    metrics = "<p class='empty'>Select a named cohort and compute a persisted metric snapshot.</p>"
    if metric:
        metrics = f"""<dl class='summary-grid'><dt>Metric version</dt><dd>{esc(metric.metric_version)}</dd>
<dt>Persisted denominator</dt><dd>{metric.denominator}</dd><dt>Current human responses</dt><dd>{metric.human_feedback_count}</dd>
<dt>Preferred</dt><dd>{metric.preferred_count}</dd><dt>Preference responses</dt><dd>{metric.preferred_count}/{metric.preference_denominator} ({metric.preference_rate:.1%})</dd>
<dt>Mixed-cohort comparisons excluded</dt><dd>{metric.comparison_excluded_count}</dd><dt>Known cost</dt><dd>{metric.known_cost}</dd>
<dt>Possible cost</dt><dd>{metric.possible_cost}</dd><dt>Label counts</dt><dd>{esc(metric.label_counts)}</dd></dl>"""
    body = f"""<main id='main-content'><div class='page-heading'><div><p class='eyebrow'>Exact cohorts</p><h1>Quality</h1>
<p>Denominators come from persisted run IDs. Model and adversarial reviews never count as human labels.</p></div></div>
<form method='get'><label for='cohort-picker'>Named cohort</label><select id='cohort-picker' name='cohort_id'>{options}</select><button>Open cohort</button></form>
<form class='json-action' data-action='/quality/cohorts'><h2>Create cohort</h2><label>Name <input name='name' required maxlength='200' placeholder='e.g. August medium-profile grounding bench'></label>
<label>Run IDs (comma separated) <input name='run_ids' required placeholder='e.g. run_01JAH7…, run_01JAH9…'></label><button>Create exact cohort</button></form>
{metrics}{f"<form class='json-action' data-action='/quality/metrics'><input type='hidden' name='cohort_id' value='{esc(selected.cohort_id)}'><button>Persist current metric snapshot</button></form>" if selected else ""}
<section><h2>Link golden case</h2><p>The configured existing bench remains execution authority.</p>
<form class='json-action' data-action='/golden-cases'><label>Seed revision ID <input name='seed_revision_id' required placeholder='e.g. rev_01JAH5…'></label>
<label>Source run ID <input name='source_run_id' required placeholder='e.g. run_01JAH9…'></label><label>Expected properties (JSON)
<textarea name='expected' required>{{"identity":"CONFIRMED"}}</textarea></label><button>Link golden case</button></form></section></main>"""
    return page("Quality", body, csrf=csrf)


def system(status: Any, *, csrf: str, artifact_root: str) -> str:
    components = "".join(
        f"<tr><td>{esc(row.name)}</td><td>{esc(row.status.replace('_', ' ').title())}</td><td>{esc(row.detail)}</td></tr>"
        for row in status.components
    )
    body = f"""<main id='main-content'><div class='page-heading'><div><p class='eyebrow'>Read-only health</p><h1>System</h1>
<p>This view performs zero model, network, delivery, or CRM calls.</p></div></div>
<section class='system-page-summary'>{_system_summary(status, artifact_root=artifact_root, live=False)}</section>
<div class='table-scroll'><table><caption>Component availability—no live probes</caption><thead><tr><th>Component</th><th>Status</th><th>Truth</th></tr></thead><tbody>{components}</tbody></table></div></main>"""
    return page("System", body, csrf=csrf)


def configuration(*, config: Any, latest_runs: Iterable[Any], csrf: str) -> str:
    routes = getattr(getattr(config, "routing", None), "entries", ())
    route_rows = (
        "".join(
            f"<tr><td>{esc(route.task.value)}</td><td>{esc(' → '.join(map(str, route.chain)))}</td><td>{esc(route.gateway or 'default')}</td></tr>"
            for route in routes
        )
        or "<tr><td colspan='3'>No route configuration.</td></tr>"
    )
    snapshots = (
        "".join(
            f"<li><a href='/runs/{esc(row.run.run_id)}'>{esc(row.run.run_id)}</a> · {esc(row.run.snapshot.profile)} · config {esc(row.run.snapshot.config_hash)} · prompts {esc(row.run.snapshot.prompt_versions)} · score {esc(row.run.snapshot.score_version)} · code {esc(row.run.snapshot.code_version)}</li>"
            for row in latest_runs
        )
        or "<li>No persisted run snapshots.</li>"
    )
    body = f"""<main id='main-content'><div class='page-heading'><div><p class='eyebrow'>Read-only policy</p><h1>Configuration</h1>
<p>Materialized routes and versions are shown without secrets. Research and render reviewers remain independent from producers.</p></div></div>
<div class='table-scroll'><table><caption>Active task routes</caption><thead><tr><th>Task</th><th>Chain</th><th>Gateway</th></tr></thead><tbody>{route_rows}</tbody></table></div>
<section><h2>Recent immutable snapshots</h2><ul>{snapshots}</ul></section></main>"""
    return page("Configuration", body, csrf=csrf)


def validation_error(*, safe_values: dict[str, Any] | None = None) -> str:
    del safe_values
    return page(
        "Validation error",
        """<main id='main-content'><h1 tabindex='-1' data-focus-error>Validation error</h1>
<p role='alert'>The request was rejected. Safe form values remain in your browser; review the first invalid field.</p>
<p><a href='/'>Return to Run Lab</a></p></main>""",
    )


__all__ = [
    "comparison",
    "configuration",
    "history",
    "login",
    "page",
    "quality",
    "result",
    "review",
    "run_lab",
    "system",
    "validation_error",
]
