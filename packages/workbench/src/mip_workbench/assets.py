"""Dependency-free progressive enhancement assets for the local operator console."""

WORKBENCH_CSS = r"""
:root {
  color-scheme: dark;
  --canvas:#090d12; --panel:#0e141b; --panel-raised:#111923; --field:#0a1016;
  --rule:#293746; --text:#dce7f0; --muted:#9aa8b5; --subdued:#7d8b98;
  --accent:#30c6d9; --accent-strong:#68ddeb; --success:#47d18c;
  --warning:#e0a84e; --danger:#ee6464; --focus:#6ee7f2;
  --sans:ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
  --mono:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;
  --control-h:32px;
}
* { box-sizing:border-box; }
html { background:var(--canvas); }
body { margin:0; background:var(--canvas); color:var(--text); font:13px/1.35 var(--sans); }
a { color:var(--accent-strong); text-underline-offset:2px; }
a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible,
textarea:focus-visible,summary:focus-visible { outline:2px solid var(--focus); outline-offset:2px; }
.skip-link { position:absolute; left:-9999px; top:0; padding:8px 12px; background:var(--text); color:var(--canvas); z-index:100; }
.skip-link:focus { left:8px; top:8px; }
.sr-only { position:absolute!important; width:1px!important; height:1px!important; padding:0!important; margin:-1px!important; overflow:hidden!important; clip:rect(0,0,0,0)!important; white-space:nowrap!important; border:0!important; }
.is-disabled { opacity:.58; }
.app-header { position:relative; z-index:20; min-height:44px; display:grid; grid-template-columns:minmax(230px,1fr) auto minmax(300px,1fr); align-items:center; gap:18px; padding:0 16px; border-bottom:1px solid var(--rule); background:#080d12; }
.brand { justify-self:start; display:inline-flex; align-items:center; gap:9px; color:var(--text); text-decoration:none; font-size:11px; font-weight:800; letter-spacing:.075em; text-transform:uppercase; }
.brand-mark { display:grid; place-items:center; width:28px; height:30px; border:1px solid var(--muted); clip-path:polygon(50% 0,100% 23%,100% 75%,50% 100%,0 75%,0 23%); font:700 10px var(--mono); }
nav { align-self:stretch; display:flex; align-items:stretch; gap:20px; }
nav>a { display:grid; place-items:center; padding:0 8px; border-bottom:2px solid transparent; color:var(--muted); text-decoration:none; font:700 11px var(--mono); letter-spacing:.08em; text-transform:uppercase; }
nav>a:hover,nav>a[aria-current=page] { color:var(--text); border-bottom-color:var(--accent); }
.shell-meta { justify-self:end; display:flex; align-items:center; gap:16px; min-width:0; }
.local-state { color:var(--muted); font:11px var(--mono); text-transform:uppercase; letter-spacing:.08em; }
.local-state span { color:var(--success); }.operator-label { color:var(--text); white-space:nowrap; }
.overflow-nav { position:relative; }.overflow-nav>summary { cursor:pointer; list-style:none; color:var(--muted); font:11px var(--mono); text-transform:uppercase; }
.overflow-nav>summary::-webkit-details-marker { display:none; }.overflow-nav>div { position:absolute; right:0; top:28px; min-width:130px; display:grid; padding:6px; border:1px solid var(--rule); background:var(--panel-raised); box-shadow:0 12px 30px #0008; }
.overflow-nav a { padding:8px; color:var(--text); text-decoration:none; }.overflow-nav a:hover { background:var(--field); }
main:not(.console-grid) { width:min(1180px,calc(100% - 32px)); margin:0 auto; padding:24px 0 56px; }
.console-grid { display:grid; grid-template-columns:minmax(0,64fr) minmax(0,36fr); min-height:calc(100vh - 44px); }
.run-workspace { min-width:0; padding:12px 14px 24px; border-right:1px solid var(--rule); }
.operations-rail { min-width:0; position:sticky; top:0; align-self:start; height:calc(100vh - 44px); display:flex; flex-direction:column; overflow:hidden; }
.page-heading { min-height:32px; display:flex; align-items:center; justify-content:space-between; gap:12px; margin:0 4px 3px; }
.page-heading>div { display:flex; align-items:baseline; gap:12px; min-width:0; }.page-heading h1 { margin:0; font-size:19px; line-height:1; letter-spacing:.04em; text-transform:uppercase; }.page-heading p { margin:0; color:var(--muted); font:11px var(--mono); }
.dirty-indicator { flex:none; padding:4px 7px; border:1px solid var(--warning); color:var(--warning); font:700 10px var(--mono); letter-spacing:.06em; text-transform:uppercase; }
h1,h2,h3,h4 { line-height:1.15; }h2 { font-size:13px; }h3 { font-size:11px; letter-spacing:.06em; text-transform:uppercase; }
.eyebrow { margin:0; color:var(--accent); font:800 10px var(--mono); letter-spacing:.12em; text-transform:uppercase; }
.status-chip,.run-state { display:inline-block; border:1px solid currentColor; border-radius:3px; padding:2px 5px; font:700 10px var(--mono); }.run-state { text-transform:uppercase; }
.console-section,.rail-section { margin:0; padding:0; border:1px solid var(--rule); border-radius:0; background:var(--panel); }
.console-section+.console-section { margin-top:8px; }.console-section>h2 { margin:0; padding:7px 9px; border-bottom:1px solid var(--rule); font:700 11px var(--mono); letter-spacing:.06em; text-transform:uppercase; }.console-section>h2 span { color:var(--accent); }
.console-section form,.console-section>output { margin-left:8px; margin-right:8px; }.console-section form { padding-bottom:7px; }
label,legend { color:var(--muted); font-size:10px; font-weight:650; }label { display:block; margin:5px 0 2px; }
input,select,textarea,button,.button { min-height:var(--control-h); padding:5px 7px; border:1px solid #3a4a59; border-radius:4px; background:var(--field); color:var(--text); font:12px/1.2 var(--sans); }
input,select,textarea { width:100%; }input[type=radio],input[type=checkbox] { width:auto; min-height:auto; accent-color:var(--accent); }
textarea { min-height:50px; resize:vertical; }::placeholder { color:var(--subdued); opacity:1; font-style:italic; }
button,.button { display:inline-flex; align-items:center; justify-content:center; width:auto; border-color:var(--accent); background:transparent; color:var(--text); font-weight:750; cursor:pointer; text-decoration:none; text-transform:uppercase; letter-spacing:.04em; }
button:hover { background:#12313a; }button:disabled { opacity:.42; cursor:not-allowed; }.queue-actions #queue-run:not(:disabled) { background:var(--accent); color:#061014; }
button.secondary,.button.secondary { color:var(--accent-strong); background:transparent; }.help,.optional,small { color:var(--muted); font-weight:400; }.error,[role=alert] { color:var(--danger); font-weight:700; }.empty { color:var(--muted); font-style:italic; }.compact { margin:8px; }
.field-grid,.summary-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:7px 10px; }.summary-grid dt { color:var(--muted); font-weight:700; }.summary-grid dd { margin:0 0 8px; overflow-wrap:anywhere; }
.segmented-control,.profile-selector { display:flex; padding:0; border:0; }.segmented-control { margin:6px 0; }.segmented-control legend,.profile-selector legend { position:absolute; width:1px; height:1px; overflow:hidden; clip:rect(0,0,0,0); }.segmented-control label,.profile-selector label { position:relative; flex:1; margin:0; min-height:28px; display:grid; place-items:center; border:1px solid #3a4a59; cursor:pointer; text-transform:uppercase; font:10px var(--mono); }.segmented-control label+label,.profile-selector label+label { border-left:0; }.segmented-control input,.profile-selector input { position:absolute; opacity:0; }.segmented-control label:has(input:checked),.profile-selector label:has(input:checked) { border-color:var(--accent); color:var(--accent-strong); background:#0d2630; box-shadow:inset 0 0 0 1px var(--accent); }
.subject-grid,.experiment-grid { display:grid; grid-template-columns:1fr 1fr; gap:0 12px; }.experiment-grid textarea { min-height:34px; height:34px; }.subform { padding-top:3px; border-top:1px solid var(--rule); }.subform h3 { margin:3px 0 0; }.subject-grid+button,.experiment-grid+button { float:right; margin-top:3px; }.console-section form::after { content:""; display:block; clear:both; }
.subject-section { display:grid; grid-template-columns:1fr 1.65fr; column-gap:10px; }.subject-section>h2 { grid-column:1/3; }.subject-section #subject-form { grid-column:1; grid-row:2; margin-right:0; }.subject-section #experiment-form { grid-column:2; grid-row:2; margin-left:0; padding-left:10px; border-top:0; border-left:1px solid var(--rule); }.subject-section #subject-result { grid-column:1; grid-row:3; }.subject-section #experiment-result { grid-column:2; grid-row:3; }.subject-section>output { align-self:start; min-height:0; }
.identity-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:0 8px; }.inventory-heading { display:flex; align-items:center; justify-content:space-between; gap:12px; margin-top:5px; }.inventory-heading h3 { margin:4px 0; }.inventory-heading p { margin:0; color:var(--muted); font-size:10px; }
.signal-table-scroll { overflow:visible; margin:0; }.signal-table { table-layout:fixed; }.signal-table th:nth-child(1) { width:14%; }.signal-table th:nth-child(2) { width:20%; }.signal-table th:nth-child(3) { width:13%; }.signal-table th:nth-child(4) { width:32%; }.signal-table th:nth-child(5) { width:10%; }.signal-table th:nth-child(6) { width:11%; }
table { width:100%; border-collapse:collapse; background:var(--panel); }caption { text-align:left; font-weight:750; padding:5px 0; }th,td { padding:5px 7px; border:1px solid var(--rule); text-align:left; vertical-align:top; }thead th { height:25px; background:#0b1118; color:var(--muted); font:700 9px var(--mono); letter-spacing:.06em; text-transform:uppercase; }td { overflow-wrap:anywhere; }.signal-row { height:33px; }.signal-row>th,.signal-row>td { padding:2px 5px; vertical-align:middle; }.signal-row>th small { display:none; }.signal-row select,.signal-row input { min-height:27px; height:27px; padding:2px 5px; }.signal-row .family { vertical-align:top; padding-top:7px; font:700 10px var(--mono); letter-spacing:.05em; text-transform:uppercase; }.family-capacity { color:var(--success); }.family-engagement { color:#68b9ed; }.family-affinity { color:#b48cef; }.family-intent { color:#f09556; }.family-life_stage { color:#f2cf57; }
.slot-card { height:29px; }.slot-card>th,.slot-card>td { padding:1px 5px; vertical-align:middle; }.slot-card>th small { display:none; }.slot-card select,.slot-card input { min-height:24px; height:24px; padding:1px 5px; }.slot-card .family { vertical-align:top; padding-top:5px; font:700 10px var(--mono); letter-spacing:.05em; text-transform:uppercase; }
.example-copy { display:none; }.confidence-input { font-family:var(--mono); }.row-disclosure { position:relative; }.row-disclosure summary { min-width:24px; min-height:24px; display:grid; place-items:center; cursor:pointer; color:var(--muted); font-size:0; }.row-disclosure summary::after { content:"•••"; font-size:11px; letter-spacing:1px; }.row-disclosure[open] { position:relative; }.row-disclosure[open] summary~* { position:relative; z-index:4; }.row-disclosure[open]::after { content:""; position:absolute; z-index:3; top:23px; right:-4px; width:230px; height:118px; border:1px solid var(--rule); background:var(--panel-raised); box-shadow:0 10px 25px #000a; }.row-disclosure[open] label { position:relative; z-index:4; width:220px; margin-left:-178px; padding:3px 7px; background:var(--panel-raised); }.compact-check { display:inline-flex!important; align-items:center; gap:5px; }.section-actions { display:flex; justify-content:flex-end; }.section-actions button { margin-top:0; }.inventory-footer { min-height:32px; display:flex; align-items:center; justify-content:space-between; gap:10px; }.inventory-footer p { margin:2px 0; font-size:9px; }
.preflight-strip { display:grid; grid-template-columns:1.15fr 1.15fr 1.35fr .85fr 1fr 1.05fr auto; gap:7px; align-items:end; }.preflight-strip .profile-selector { min-width:160px; }.preflight-strip>div>label { white-space:nowrap; }.queue-actions { display:grid; grid-template-columns:1fr; gap:5px; }.queue-actions button { white-space:nowrap; }.preflight { margin:5px 8px 8px!important; padding:7px!important; border:1px solid var(--rule)!important; background:var(--field)!important; }.preflight h3 { margin:0 0 5px; }.preflight-facts { display:grid; grid-template-columns:repeat(4,1fr); border:1px solid var(--rule); }.preflight-facts div { padding:6px 8px; border-right:1px solid var(--rule); }.preflight-facts div:last-child { border-right:0; }.preflight-facts span { display:block; color:var(--muted); font:9px var(--mono); text-transform:uppercase; }.preflight-facts strong { font:700 11px var(--mono); }.preflight details { margin-top:6px; }.preflight pre { max-height:240px; }
pre { max-width:100%; overflow:auto; white-space:pre-wrap; overflow-wrap:anywhere; font:11px/1.4 var(--mono); }.table-scroll { overflow:auto; margin:10px 0; }.comparison-table td { min-width:280px; }.dossier { padding:10px; border-left:3px solid var(--accent); background:var(--field); }.metric-card,.review-card { padding:10px; border:1px solid var(--rule); margin:7px 0; }.filter-panel { padding:10px; background:var(--panel); border:1px solid var(--rule); }
.coverage-panel { margin:6px 0 12px; padding:8px; border:1px solid var(--rule); background:var(--panel); border-radius:3px; }
.coverage-summary { font-weight:700; color:var(--text); margin-bottom:3px; font-size:11px; }
.coverage-legend { font-size:10px; color:var(--muted); font-family:var(--mono); margin-bottom:6px; }
.coverage-family-row { margin-bottom:5px; }
.coverage-family-title { font:700 9px var(--mono); letter-spacing:.05em; text-transform:uppercase; color:var(--muted); margin-bottom:2px; }
.coverage-bar { width:100%; border-collapse:collapse; table-layout:fixed; }
.coverage-segment { vertical-align:middle; text-align:center; font-size:9px; font-weight:700; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; padding:3px 2px; }
.coverage-segment.state-confirmed { background:#0f382a; color:#47d18c; border:1px solid #1f6b47; }
.coverage-segment.state-contradicted { background:#3d1616; color:#ee6464; border:1px solid #732a2a; }
.coverage-segment.state-absent { background:#382710; color:#e0a84e; border:1px solid #6b4d1b; }
.coverage-segment.state-unknown { background:#111923; color:var(--muted); border:1px dashed #3a4a59; }
.coverage-note { font-size:9px; color:var(--muted); font-style:italic; margin-top:5px; }
.conflict-set { padding:10px; border:1px solid var(--rule); margin:7px 0; }
.conflict-set>h3 { margin:0 0 4px; }
.conflict-set>p { margin:0 0 7px; color:var(--muted); }
.conflict-unresolved { border-left:3px solid var(--warning); }
.conflict-resolved_by_time,.conflict-corrected,.conflict-superseded,.conflict-human_dispositioned { border-left:3px solid var(--success); }
.rail-section { border-width:0 0 1px; }.system-rail { flex:0 0 auto; padding-bottom:8px; }.history-rail { min-height:0; flex:1 1 auto; display:flex; flex-direction:column; overflow:hidden; }.rail-heading { min-height:47px; display:flex; align-items:center; justify-content:space-between; gap:8px; padding:0 14px; border-bottom:1px solid var(--rule); }.rail-heading h2 { margin:0; font:700 11px var(--mono); letter-spacing:.06em; text-transform:uppercase; }.rail-heading a,.live-label { color:var(--muted); font:9px var(--mono); text-transform:uppercase; }.system-grid { display:grid; grid-template-columns:1fr 1fr; margin:0; }.system-grid>div { min-width:0; min-height:43px; display:grid; grid-template-columns:88px minmax(0,1fr); align-items:center; padding:6px 12px; border-right:1px solid var(--rule); border-bottom:1px solid var(--rule); }.system-grid>div:nth-child(even) { border-right:0; }.system-grid dt { color:var(--muted); font:9px var(--mono); letter-spacing:.06em; text-transform:uppercase; }.system-grid dd { min-width:0; margin:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font:11px var(--mono); }.state-success,.state-completed { color:var(--success)!important; }.state-running { color:var(--accent-strong)!important; }.state-failed,.state-attention_required { color:var(--danger)!important; }.state-queued,.state-completed_degraded { color:var(--warning)!important; }.active-run { margin:8px 12px 0; display:grid; grid-template-columns:auto minmax(0,1fr) auto; gap:5px 9px; align-items:center; padding:7px 9px; border:1px solid var(--rule); background:var(--field); }.active-run>span { color:var(--muted); font:9px var(--mono); text-transform:uppercase; }.active-run>a { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font:10px var(--mono); }.active-run>strong { font:10px var(--mono); text-transform:uppercase; }.active-run>small { grid-column:2/4; font:9px var(--mono); }
.rail-refresh-status { position:absolute; z-index:8; top:48px; right:8px; max-width:70%; margin:0; padding:5px 8px; border:1px solid var(--danger); background:var(--panel-raised); color:var(--danger); font:10px var(--mono); }.rail-refresh-status:empty { display:none; }
.rail-filters { flex:none; padding:7px 9px; border-bottom:1px solid var(--rule); }.rail-filter-primary { display:grid; grid-template-columns:1.7fr repeat(3,1fr); gap:6px; }.rail-filters label { margin:0 0 2px; }.rail-filters details { margin-top:6px; }.rail-filters summary { cursor:pointer; color:var(--muted); font:9px var(--mono); text-transform:uppercase; }.rail-filter-extra { display:grid; grid-template-columns:1fr 1fr 1fr auto; gap:6px; align-items:end; }.filter-actions { display:flex; align-items:center; gap:8px; margin-top:6px; }.filter-actions button { min-height:27px; }.rail-table-scroll { min-height:0; flex:1 1 auto; overflow:auto; }.history-table { table-layout:fixed; font-size:10px; }.history-table th:nth-child(1) { width:19%; }.history-table th:nth-child(2) { width:26%; }.history-table th:nth-child(3) { width:16%; }.history-table th:nth-child(4) { width:10%; }.history-table th:nth-child(5) { width:10%; }.history-table th:nth-child(6) { width:12%; }.history-table th:nth-child(7) { width:12%; }.history-table th,.history-table td { padding:6px; vertical-align:middle; }.history-table tbody tr:hover,.history-table tbody tr:focus-within { outline:1px solid var(--accent); outline-offset:-1px; }.history-table tbody th { font-weight:400; }.history-table tbody th a { display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font:10px var(--mono); }.history-table tbody th small { display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }.history-table td { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-family:var(--mono); }.history-table .run-state { max-width:100%; overflow:hidden; text-overflow:ellipsis; }.history-rail footer { min-height:39px; flex:none; display:flex; align-items:center; justify-content:space-between; padding:0 12px; border-top:1px solid var(--rule); color:var(--muted); font:9px var(--mono); }
@media (max-width:1439px) and (min-width:1100px) { .console-grid { grid-template-columns:minmax(0,62fr) minmax(0,38fr); }.history-table th:nth-child(6),.history-table td:nth-child(6) { display:none; }.history-table th:nth-child(2) { width:31%; }.signal-table th:nth-child(6),.signal-table td:nth-child(6) { width:7%; }.preflight-strip { grid-template-columns:repeat(6,minmax(0,1fr)); }.queue-actions { grid-column:5/7; grid-template-columns:1fr 1fr; } }
@media (max-width:1099px) { .app-header { grid-template-columns:auto 1fr auto; }.operator-label { display:none; }.console-grid { display:block; }.run-workspace { border-right:0; }.operations-rail { position:static; height:auto; overflow:visible; }.history-rail { max-height:none; overflow:visible; }.rail-table-scroll { overflow:auto; max-height:none; }.preflight-strip { grid-template-columns:repeat(3,minmax(0,1fr)); }.queue-actions { grid-column:2/4; grid-template-columns:1fr 1fr; }.history-table { min-width:700px; } }
@media (max-width:1099px) { .subject-section { display:block; }.subject-section #experiment-form { margin-left:8px; padding-left:0; border-left:0; border-top:1px solid var(--rule); } }
@media (max-width:699px) { :root { --control-h:36px; }.app-header { grid-template-columns:1fr auto; padding:0 8px; }.brand span:last-child,.shell-meta>.local-state { display:none; }.app-header nav { grid-row:2; grid-column:1/3; min-height:38px; justify-content:space-around; gap:0; }.app-header { padding-top:5px; }.console-grid { min-height:0; }.run-workspace { padding:8px 5px 16px; }.page-heading { align-items:flex-start; }.page-heading>div { display:block; }.page-heading p { margin-top:5px; }.console-section+.console-section { margin-top:6px; }.subject-grid,.experiment-grid,.identity-grid { grid-template-columns:1fr; }.inventory-heading { display:block; }.signal-table-scroll { overflow:visible; }.signal-table,.signal-table tbody,.signal-table tr,.signal-table th,.signal-table td { display:block; width:100%!important; }.signal-table thead { position:absolute; left:-9999px; }.signal-row { height:auto; display:grid!important; grid-template-columns:1fr 1fr!important; padding:7px; border-bottom:1px solid var(--rule); }.signal-row>* { border:0; padding:3px!important; }.signal-row>.family { grid-column:1/3; border-bottom:1px solid var(--rule); }.signal-row>th[scope=row] { grid-column:1/3; font-size:12px; }.signal-row>th small,.example-copy { display:block; margin-top:2px; }.signal-row>td:nth-of-type(2) { grid-column:1/3; }.row-disclosure[open]::after { display:none; }.row-disclosure[open] label { width:auto; margin-left:0; }.preflight-strip { grid-template-columns:1fr 1fr; }.preflight-strip>div:nth-child(1),.preflight-strip>div:nth-child(2),.preflight-strip .profile-selector,.queue-actions { grid-column:1/3; }.queue-actions { grid-template-columns:1fr 1fr; }.preflight-facts { grid-template-columns:1fr 1fr; }.preflight-facts div:nth-child(2) { border-right:0; }.rail-filter-primary,.rail-filter-extra { grid-template-columns:1fr 1fr; }.system-grid>div { grid-template-columns:76px minmax(0,1fr); padding:6px 8px; }.active-run { grid-template-columns:auto minmax(0,1fr); }.active-run>strong { grid-column:2; }.active-run>small { grid-column:2; }.history-table,.history-table tbody,.history-table tr,.history-table th,.history-table td { display:block; width:100%!important; min-width:0; }.history-table thead { position:absolute; left:-9999px; }.history-table tr { display:grid; grid-template-columns:1fr 1fr; padding:7px; border-bottom:1px solid var(--rule); }.history-table tr>* { border:0; padding:3px 5px; white-space:normal; }.history-table tr>th { grid-column:1/3; }.comparison-scroll { overflow:visible; }.comparison-table,.comparison-table tbody,.comparison-table tr,.comparison-table th,.comparison-table td { display:block; width:100%; min-width:0; }.comparison-table thead { position:absolute; left:-9999px; }.comparison-table tr { margin-bottom:10px; border:1px solid var(--rule); }.comparison-table th[scope=row] { background:var(--panel-raised); }main:not(.console-grid) { width:calc(100% - 10px); padding-top:12px; } }
@media (max-width:699px) { .slot-card { height:auto; display:grid!important; grid-template-columns:1fr 1fr!important; padding:7px; border-bottom:1px solid var(--rule); }.slot-card>* { border:0; padding:3px!important; }.slot-card>.family { grid-column:1/3; border-bottom:1px solid var(--rule); }.slot-card>th[scope=row] { grid-column:1/3; font-size:12px; }.slot-card>th small { display:block; margin-top:2px; }.slot-card>td:nth-of-type(2) { grid-column:1/3; } }
@media (prefers-reduced-motion:reduce) { *,*::before,*::after { scroll-behavior:auto!important; transition:none!important; } }
"""


WORKBENCH_JS = r"""
(() => {
  const csrfNode = document.getElementById('csrf-token');
  const csrf = csrfNode ? csrfNode.value : '';
  let preflight = null;
  const outputError = (form, message) => {
    const output = form.nextElementSibling && form.nextElementSibling.tagName === 'OUTPUT'
      ? form.nextElementSibling : form.querySelector('[role=status]');
    if (output) { output.textContent = message; output.setAttribute('role', 'alert'); output.tabIndex = -1; output.focus(); }
    const invalid = form.querySelector(':invalid'); if (invalid) invalid.focus();
  };
  const post = async (path, payload) => {
    const response = await fetch(path, {method:'POST', credentials:'same-origin',
      headers:{'Content-Type':'application/json','X-CSRF-Token':csrf}, body:JSON.stringify(payload)});
    if (!response.ok) throw new Error(response.status === 403 ? 'Your session or CSRF token expired. Sign in again.' :
      'The request was rejected. Review the first invalid field and try again.');
    return response.json();
  };
  const value = (form, name) => { const field=form.elements.namedItem(name); return field ? String(field.value).trim() : ''; };
  const checked = (form, name) => { const field=form.elements.namedItem(name); return Boolean(field && field.checked); };
  const snapshot = form => JSON.stringify(Array.from(new FormData(form).entries()));
  const durableForms = Array.from(document.querySelectorAll('[data-durable-form]'));
  const dirtyIndicator = document.getElementById('dirty-indicator');
  const updateDirty = () => {
    const dirty = durableForms.some(form => snapshot(form) !== form.dataset.savedSnapshot);
    if (dirtyIndicator) dirtyIndicator.hidden = !dirty;
  };
  const markSaved = form => { form.dataset.savedSnapshot=snapshot(form); updateDirty(); };
  durableForms.forEach(form => {
    markSaved(form);
    ['input','change'].forEach(kind => form.addEventListener(kind, updateDirty));
  });
  const refreshSlot = (row) => {
    const state=row.querySelector('[data-state]'); const applicable=row.querySelector('[data-applicable]');
    const enabled=(!applicable || applicable.checked) && state.value !== 'UNKNOWN';
    row.querySelectorAll('[data-value-control]').forEach(control => { control.disabled=!enabled; });
    if (applicable && !applicable.checked) state.value='UNKNOWN';
    const disclosure=row.querySelector('.row-disclosure'); if(disclosure && state.value==='ABSENT')disclosure.open=true;
  };
  document.querySelectorAll('[data-slot]').forEach(row => {
    row.querySelectorAll('[data-state],[data-applicable]').forEach(control => control.addEventListener('change',()=>refreshSlot(row)));
    refreshSlot(row);
  });
  const subjectForm=document.getElementById('subject-form');
  if (subjectForm) subjectForm.addEventListener('submit', async event => { event.preventDefault(); const form=event.currentTarget;
    if(!form.reportValidity()) return; try { const result=await post('/subjects',{display_name:value(form,'display_name')});
      document.getElementById('subject-result').textContent=`Subject saved: ${result.subject_id}`;
      document.getElementById('seed-subject-id').value=result.subject_id; document.getElementById('seed-subject-id').readOnly=true;
      document.getElementById('experiment-subject-id').value=result.subject_id; document.getElementById('experiment-subject-id').readOnly=true;
      markSaved(form); updateDirty();
    } catch(error){ outputError(form,error.message); } });
  const experimentForm=document.getElementById('experiment-form');
  if (experimentForm) experimentForm.addEventListener('submit', async event => { event.preventDefault(); const form=event.currentTarget;
    if(!form.reportValidity()) return; try { const result=await post('/experiments',{subject_id:value(form,'subject_id'),title:value(form,'title'),
      hypothesis:value(form,'hypothesis'),notes:value(form,'notes')}); document.getElementById('experiment-result').textContent=`Experiment saved: ${result.experiment_id}`;
      document.getElementById('run-experiment-id').value=result.experiment_id; document.getElementById('run-experiment-id').readOnly=true; markSaved(form); updateDirty();
    } catch(error){ outputError(form,error.message); } });
  const revisionForm=document.getElementById('revision-form');
  if (revisionForm) revisionForm.addEventListener('submit', async event => { event.preventDefault(); const form=event.currentTarget;
    if(!form.reportValidity()) return; try {
      const assertions=Array.from(form.querySelectorAll('[data-slot]')).map(row => {
        const slot=row.dataset.slot, state=value(form,`${slot}.state`), applicable=checked(form,`${slot}.applicable`) || !form.elements.namedItem(`${slot}.applicable`);
        const assertion={slot,state,applicable,confidence:Number(value(form,`${slot}.confidence`)||0.7),provenance:{source:'operator'}};
        if(state!=='UNKNOWN' && applicable){ const raw=value(form,`${slot}.value`), kind=row.dataset.valueKind;
          assertion.value={kind,value:kind==='boolean' ? raw==='true' : raw}; }
        if(state==='ABSENT'){ assertion.provenance.verified_absence=checked(form,`${slot}.verified_absence`); assertion.provenance.checked_at=value(form,`${slot}.checked_at`)||null; }
        return assertion;
      });
      const result=await post(`/subjects/${encodeURIComponent(value(form,'subject_id'))}/revisions`,{identity:{name:value(form,'name'),
        municipality:value(form,'municipality'),age_band:value(form,'age_band'),spouse_name:value(form,'spouse_name')||null,
        occupation_hint:value(form,'occupation_hint')||null},assertions});
      document.getElementById('revision-result').textContent=`Revision ${result.version} saved: ${result.revision_id}`;
      document.getElementById('run-seed-id').value=result.revision_id; document.getElementById('run-seed-id').readOnly=true; markSaved(form); updateDirty();
    } catch(error){ outputError(form,error.message); } });
  const runForm=document.getElementById('run-form');
  const runMode=runForm?.elements.namedItem('mode');
  const sourceRun=runForm?.elements.namedItem('source_run_id');
  const executionChoices=runForm?.querySelectorAll('[name=execution]');
  const profileChoices=runForm?.querySelectorAll('[name=profile]');
  const refreshExecution=()=>{if(!executionChoices||!profileChoices)return;
    const local=runForm.querySelector('[name=execution]:checked')?.value==='local';
    profileChoices.forEach(choice=>{choice.disabled=local&&choice.value!=='low';if(local&&choice.value==='low')choice.checked=true;});};
  executionChoices?.forEach(choice=>choice.addEventListener('change',refreshExecution)); refreshExecution();
  const refreshRunMode=()=>{if(!runMode||!sourceRun)return;const derived=runMode.value!=='full';sourceRun.disabled=!derived;sourceRun.required=derived;sourceRun.closest('div')?.classList.toggle('is-disabled',!derived);};
  if(runMode){runMode.addEventListener('change',refreshRunMode);refreshRunMode();}
  const invalidatePreflight = () => { preflight=null; const queue=document.getElementById('queue-run'); if(queue)queue.disabled=true; };
  if(runForm) ['input','change'].forEach(kind=>runForm.addEventListener(kind,invalidatePreflight));
  if (runForm) runForm.addEventListener('submit', async event => { event.preventDefault(); const form=event.currentTarget;
    if(!form.reportValidity()) return; try { const request={seed_revision_id:value(form,'seed_revision_id'),
      profile:form.querySelector('[name=profile]:checked').value,execution:form.querySelector('[name=execution]:checked').value,mode:value(form,'mode')};
      ['experiment_id','cache_generation'].forEach(name=>{if(value(form,name))request[name]=value(form,name);});
      if(sourceRun&&!sourceRun.disabled&&value(form,'source_run_id'))request.source_run_id=value(form,'source_run_id');
      preflight={request,...(await post('/preflight',request))};
      document.getElementById('run-result').textContent=`Current preflight ready. Expected ${preflight.estimated_cost}; hard ceiling ${preflight.ceiling}.`;
      const detail=document.getElementById('preflight-detail'); detail.hidden=false; detail.replaceChildren();
      const heading=document.createElement('h3'); heading.textContent='Exact preflight'; detail.append(heading);
      const facts=document.createElement('div'); facts.className='preflight-facts';
      const values=[['LLM execution',preflight.snapshot.execution],['Expected range',`${preflight.snapshot.expected_cost_low}–${preflight.snapshot.expected_cost_high}`],
        ['Hard ceiling',String(preflight.ceiling)],['Planned stages',String(preflight.stage_plan.length)],['Artifact policy',preflight.snapshot.artifact_policy]];
      values.forEach(([label,fact])=>{const node=document.createElement('div'); const key=document.createElement('span'); key.textContent=label;
        const val=document.createElement('strong'); val.textContent=fact; node.append(key,val); facts.append(node);}); detail.append(facts);
      const disclosure=document.createElement('details'); const label=document.createElement('summary'); label.textContent='Inspect exact outbound payload and routes · outbound_payload';
      const summary=document.createElement('pre'); summary.textContent=JSON.stringify({outbound_payload:JSON.parse(preflight.outbound_seed_json),
        routes:preflight.snapshot.routes,stages:preflight.stage_plan,reservation:preflight.snapshot.budget_reservation,
        ceiling:preflight.ceiling,cache:preflight.snapshot.cache_generation},null,2); disclosure.append(label,summary); detail.append(disclosure);
      document.getElementById('queue-run').disabled=preflight.blocking_reasons.length>0;
    } catch(error){ outputError(form,error.message); } });
  const queueButton=document.getElementById('queue-run');
  if(queueButton) queueButton.addEventListener('click', async event => { if(!preflight)return; const button=event.currentTarget;
    try { const result=await post('/queue',{request:preflight.request,preflight_fingerprint:preflight.fingerprint});
      document.getElementById('durable-progress').textContent=`Queued durable evaluation: ${result.run_id}. Opening its persisted status…`;
      button.disabled=true; window.location.assign(`/runs/${encodeURIComponent(result.run_id)}`);
    } catch(error){ outputError(runForm,error.message); } });
  document.addEventListener('keydown', event => {
    const command=event.metaKey||event.ctrlKey; if(!command)return;
    if(event.key.toLowerCase()==='s'){const form=document.activeElement?.closest?.('[data-durable-form]'); if(form){event.preventDefault();form.requestSubmit();}}
    if(event.key.toLowerCase()==='b'&&runForm){event.preventDefault();runForm.requestSubmit();}
    if(event.key==='Enter'&&queueButton&&!queueButton.disabled&&!document.activeElement?.matches('textarea')){event.preventDefault();queueButton.click();}
  });
  const formPayload=(form)=>{ const payload={},response={},correction={}; new FormData(form).forEach((raw,key)=>{
    let val=String(raw); if(key==='run_ids') val=val.split(',').map(v=>v.trim()).filter(Boolean);
    else if(key.startsWith('response.')) { const child=key.slice(9); response[child]=val && !Number.isNaN(Number(val)) && child!=='preferred_run_id' ? Number(val) : val; return; }
    else if(key.startsWith('correction.')) { correction[key.slice(11)]=val||null; return; }
    payload[key]=val; }); if(Object.keys(response).length)payload.response=response;
    if(Object.keys(correction).length)payload.correction=correction; return payload; };
  document.querySelectorAll('form.json-action').forEach(form=>form.addEventListener('submit',async event=>{ event.preventDefault();
    if(!form.reportValidity())return; try{ const result=await post(form.dataset.action,formPayload(form));
      let status=form.querySelector('[role=status]'); if(!status){status=document.createElement('output');status.setAttribute('role','status');form.append(status);}
      status.textContent=`Saved ${result.feedback_id||result.cohort_id||result.metric_id||'record'}.`; status.tabIndex=-1;status.focus();
    }catch(error){outputError(form,error.message);} }));
  const consoleRoot=document.querySelector('[data-rail-url]');
  if(consoleRoot){
    let lastRefresh=null; let railFilterDirty=false; let filters=document.querySelector('[data-rail-filters]');
    const bindFilters=()=>{filters=document.querySelector('[data-rail-filters]');if(filters)['input','change'].forEach(kind=>filters.addEventListener(kind,()=>{railFilterDirty=true;}));}; bindFilters();
    const replaceFragment=(targetId,markup)=>{const target=document.getElementById(targetId);const template=document.createElement('template');template.innerHTML=markup;target.replaceChildren(template.content.cloneNode(true));};
    const refreshRail=async()=>{if(document.hidden||railFilterDirty||document.activeElement?.closest?.('.operations-rail'))return;
      try{const query=filters?new URLSearchParams(new FormData(filters)).toString():'';const response=await fetch(`${consoleRoot.dataset.railUrl}${query?'?'+query:''}`,{credentials:'same-origin'});
        if(!response.ok)throw new Error('refresh failed');const payload=await response.json();replaceFragment('system-rail-content',payload.system_html);replaceFragment('history-rail-content',payload.history_html);bindFilters();
        lastRefresh=new Date();const status=document.getElementById('rail-refresh-status');if(status){status.textContent='';status.setAttribute('aria-label',`System and History refreshed from persisted local state at ${lastRefresh.toLocaleTimeString()}.`);}
      }catch(_error){const status=document.getElementById('rail-refresh-status');if(status)status.textContent=`System and History refresh is stale${lastRefresh?' since '+lastRefresh.toLocaleTimeString():''}; form values are preserved.`;}};
    window.setInterval(refreshRail,5000);document.addEventListener('visibilitychange',()=>{if(!document.hidden)refreshRail();});
  }
  const focusError=document.querySelector('[data-focus-error]'); if(focusError)focusError.focus();
  const resultMain=document.querySelector('[data-run-id]');
  if(resultMain && !['completed','completed_degraded','parked','held_budget','ambiguous','not_found','rejected','cancelled','attention_required','failed','archived'].includes(resultMain.dataset.runState)){
    window.setTimeout(()=>window.location.reload(),3000);
  }
})();
"""

__all__ = ["WORKBENCH_CSS", "WORKBENCH_JS"]
