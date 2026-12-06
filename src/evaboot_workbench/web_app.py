"""Local HTTP web workbench (127.0.0.1) for interactive 5-minute demo recording and trace inspection."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .audience_policy import (
    PRESET_POLICIES,
    compare_policy_replays,
    evaluate_policy_suite,
    load_audience_fixture,
)
from .export_resume import (
    ClientInterruptedAfterAckError,
    ExportReviewManager,
    LocalEvabootProviderSimulator,
    load_export_overlap_fixture,
)
from .model_adapter import LocalModelAdapter
from .observability import TraceStore
from .outreach_memory import OutreachMemoryEngine, load_outreach_fixture
from .pipeline import run_complete_traced_demo


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Evaboot Agentic Workbench — Independent Prototype</title>
<style>
  :root {
    --bg: #f7f8fc;
    --surface: #ffffff;
    --surface-subtle: #f9fafb;
    --border: #e4e7ec;
    --border-strong: #d0d5dd;
    --text: #101828;
    --text-secondary: #344054;
    --muted: #667085;
    --purple: #6941c6;
    --purple-hover: #53389e;
    --purple-soft: #f9f5ff;
    --purple-border: #d6bbfb;
    --green-text: #027a48;
    --green-bg: #ecfdf3;
    --green-border: #abefc6;
    --red-text: #b42318;
    --red-bg: #fef3f2;
    --red-border: #fecdca;
    --amber-text: #b54708;
    --amber-bg: #fffaeb;
    --amber-border: #fedf89;
    --slate-text: #344054;
    --slate-bg: #f2f4f7;
    --slate-border: #e4e7ec;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
    font-size: 13.5px;
    line-height: 1.45;
    -webkit-font-smoothing: antialiased;
  }
  button:focus-visible, summary:focus-visible, [tabindex]:focus-visible {
    outline: 2px solid var(--purple);
    outline-offset: 2px;
    box-shadow: 0 0 0 4px rgba(105, 65, 198, 0.16);
  }

  /* Top App Bar */
  header {
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    padding: 12px 24px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .brand-mark {
    width: 30px;
    height: 30px;
    border-radius: 8px;
    background: var(--purple);
    color: #fff;
    display: grid;
    place-items: center;
    font-weight: 700;
    font-size: 13px;
    letter-spacing: -0.02em;
    flex-shrink: 0;
  }
  .brand h1 {
    margin: 0;
    font-size: 15px;
    font-weight: 600;
    color: var(--text);
  }
  .brand .sub {
    font-size: 12px;
    color: var(--muted);
  }
  .header-right {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }

  /* Navigation Tabs */
  nav.tabs {
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    padding: 0 24px;
    display: flex;
    gap: 4px;
    overflow-x: auto;
  }
  .tab {
    background: transparent;
    border: none;
    border-bottom: 2px solid transparent;
    color: var(--muted);
    padding: 11px 14px;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    white-space: nowrap;
    transition: color 0.12s ease, border-color 0.12s ease;
  }
  .tab:hover { color: var(--text); }
  .tab.active {
    color: var(--purple);
    border-bottom-color: var(--purple);
    font-weight: 600;
  }

  main {
    max-width: 1200px;
    margin: 0 auto;
    padding: 18px 24px 40px;
  }
  .panel { display: none; }
  .panel.active { display: block; }

  /* Surfaces & Cards */
  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    box-shadow: 0 1px 2px rgba(16, 24, 40, 0.04);
    margin-bottom: 14px;
  }
  .card-pad { padding: 14px 16px; }
  .card-header {
    padding: 12px 16px;
    border-bottom: 1px solid var(--border);
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }
  .card-title { font-size: 14px; font-weight: 600; color: var(--text); }

  /* Verdict & Notice Banners */
  .banner {
    border-radius: 10px;
    padding: 12px 16px;
    margin-bottom: 14px;
    border: 1px solid var(--border);
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }
  .banner.pass { background: var(--green-bg); border-color: var(--green-border); color: var(--green-text); }
  .banner.fail { background: var(--red-bg); border-color: var(--red-border); color: var(--red-text); }
  .banner.warn { background: var(--amber-bg); border-color: var(--amber-border); color: var(--amber-text); }
  .banner.info { background: var(--purple-soft); border-color: var(--purple-border); color: var(--purple); }
  .banner-main { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
  .banner-headline { font-weight: 600; font-size: 13.5px; }
  .banner-detail { font-size: 12.5px; opacity: 0.92; }

  /* Buttons & Segmented Controls */
  .row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .segmented {
    display: inline-flex;
    background: var(--slate-bg);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 3px;
    gap: 2px;
  }
  .seg-btn {
    background: transparent;
    border: none;
    border-radius: 6px;
    padding: 6px 11px;
    font-size: 12.5px;
    font-weight: 500;
    color: var(--text-secondary);
    cursor: pointer;
  }
  .seg-btn:hover { color: var(--text); }
  .seg-btn.active {
    background: var(--surface);
    color: var(--purple);
    font-weight: 600;
    box-shadow: 0 1px 2px rgba(16, 24, 40, 0.08);
  }
  button.btn {
    background: var(--surface);
    color: var(--text-secondary);
    border: 1px solid var(--border-strong);
    padding: 7px 12px;
    border-radius: 8px;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    white-space: nowrap;
  }
  button.btn:hover { background: var(--surface-subtle); color: var(--text); }
  button.btn.primary {
    background: var(--purple);
    border-color: var(--purple);
    color: #fff;
  }
  button.btn.primary:hover { background: var(--purple-hover); border-color: var(--purple-hover); color: #fff; }
  button.btn.subtle-warn {
    background: var(--amber-bg);
    border-color: var(--amber-border);
    color: var(--amber-text);
  }
  button.btn.subtle-danger {
    background: var(--red-bg);
    border-color: var(--red-border);
    color: var(--red-text);
  }
  button.btn.sm { padding: 5px 10px; font-size: 12px; }

  /* Badges */
  .badge {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11.5px;
    font-weight: 600;
    white-space: nowrap;
    border: 1px solid transparent;
  }
  .b-pass { background: var(--green-bg); color: var(--green-text); border-color: var(--green-border); }
  .b-fail { background: var(--red-bg); color: var(--red-text); border-color: var(--red-border); }
  .b-warn { background: var(--amber-bg); color: var(--amber-text); border-color: var(--amber-border); }
  .b-purple { background: var(--purple-soft); color: var(--purple); border-color: var(--purple-border); }
  .b-slate { background: var(--slate-bg); color: var(--slate-text); border-color: var(--slate-border); }

  /* Compact Tables */
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  thead th {
    text-align: left;
    padding: 9px 14px;
    background: var(--surface-subtle);
    border-bottom: 1px solid var(--border);
    color: var(--muted);
    font-size: 11.5px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.03em;
    white-space: nowrap;
  }
  tbody td {
    padding: 10px 14px;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
  }
  tbody tr:last-child td { border-bottom: none; }
  tbody tr:hover { background: #fafbff; }
  tr.row-flagged { background: #fffafa; }
  tr.row-flagged:hover { background: #fef3f2; }
  tr.row-review { background: #fcfaff; }
  tr.row-review:hover { background: #f5effe; }

  /* Expandable Details */
  details.disclosure {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    margin-bottom: 14px;
  }
  details.disclosure > summary {
    padding: 11px 16px;
    cursor: pointer;
    font-weight: 600;
    font-size: 13px;
    color: var(--text-secondary);
    list-style: none;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    user-select: none;
  }
  details.disclosure > summary::-webkit-details-marker { display: none; }
  details.disclosure > summary::before {
    content: "▸";
    color: var(--purple);
    margin-right: 6px;
    display: inline-block;
    transition: transform 0.12s ease;
  }
  details.disclosure[open] > summary::before { transform: rotate(90deg); }
  details.disclosure[open] > summary { border-bottom: 1px solid var(--border); }
  .disclosure-body { padding: 14px 16px; }

  details.row-details { margin-top: 4px; }
  details.row-details > summary {
    cursor: pointer;
    font-size: 12px;
    font-weight: 500;
    color: var(--purple);
    list-style: none;
    display: inline-flex;
    align-items: center;
    gap: 4px;
    user-select: none;
  }
  details.row-details > summary::-webkit-details-marker { display: none; }
  details.row-details > summary::before { content: "▸"; font-size: 11px; }
  details.row-details[open] > summary::before { content: "▾"; }
  .row-details-box {
    margin-top: 6px;
    padding: 8px 10px;
    background: var(--surface-subtle);
    border: 1px solid var(--border);
    border-radius: 7px;
    font-size: 12px;
    color: var(--text-secondary);
  }

  /* Metrics Grid */
  .metrics-strip {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(145px, 1fr));
    gap: 10px;
  }
  .metric {
    background: var(--surface-subtle);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 12px;
  }
  .metric .k { font-size: 11px; color: var(--muted); font-weight: 600; text-transform: uppercase; letter-spacing: 0.03em; }
  .metric .v { font-size: 18px; font-weight: 700; color: var(--text); margin-top: 2px; font-variant-numeric: tabular-nums; }

  .grid2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 12px; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, monospace; font-size: 11.5px; }
  .muted { color: var(--muted); font-size: 12px; }
  .emp-change-pill {
    display: inline-block;
    margin-top: 4px;
    padding: 3px 8px;
    border-radius: 6px;
    background: var(--purple-soft);
    border: 1px solid var(--purple-border);
    color: var(--purple);
    font-size: 12px;
    font-weight: 500;
  }
  pre {
    margin: 6px 0 0;
    background: var(--surface-subtle);
    border: 1px solid var(--border);
    padding: 9px 11px;
    border-radius: 7px;
    font-size: 11.5px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    overflow-x: auto;
    color: var(--text-secondary);
    white-space: pre-wrap;
  }
  ul.ev-list { margin: 4px 0 0; padding-left: 16px; }
  ul.ev-list li { margin-bottom: 2px; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <div class="brand-mark" aria-hidden="true">AW</div>
    <div>
      <h1>Evaboot Agentic Workbench</h1>
      <div class="sub">Independent local prototype · Synthetic data · No live API, CRM, or email writes</div>
    </div>
  </div>
  <div class="header-right">
    <span class="badge b-pass">Draft-Only · 0 Live Sends</span>
    <span id="backend-badge" class="badge b-slate mono">Model: loading...</span>
    <button class="btn primary sm" onclick="runFullTracedDemo()">Run Complete Traced Demo</button>
  </div>
</header>

<nav class="tabs" role="tablist" aria-label="Workbench Views">
  <button class="tab active" role="tab" aria-selected="true" data-tab="p1" onclick="switchTab('p1')">1. Audience Policy Tests</button>
  <button class="tab" role="tab" aria-selected="false" data-tab="p2" onclick="switchTab('p2')">2. Export Review &amp; Resume</button>
  <button class="tab" role="tab" aria-selected="false" data-tab="p3" onclick="switchTab('p3')">3. Memory-Backed Outreach Drafts</button>
  <button class="tab" role="tab" aria-selected="false" data-tab="p4" onclick="switchTab('p4')">4. Local Trace Viewer</button>
</nav>

<main>
  <!-- TAB 1: AUDIENCE POLICY TESTS -->
  <section id="p1" class="panel active" role="tabpanel">
    <div class="card card-pad">
      <div class="row" style="justify-content:space-between">
        <div>
          <div class="card-title">Audience Policy Replay</div>
          <div class="muted">Compare policies against 19 labeled synthetic leads before publishing ICP rules.</div>
        </div>
        <div class="segmented" role="group" aria-label="Select audience policy">
          <button id="pol-v0" class="seg-btn active" onclick="loadAudience('v0_naive_prompt_only')">v0 Naive (4,155 Bug)</button>
          <button id="pol-v1" class="seg-btn" onclick="loadAudience('v1_hard_rules_first')">v1 Hard Rules First</button>
          <button id="pol-v2" class="seg-btn" onclick="loadAudience('v2_overtight_drops_revops')">v2 Overtight (Drops RevOps)</button>
        </div>
      </div>
    </div>
    <div id="p1-body"></div>
  </section>

  <!-- TAB 2: EXPORT REVIEW & RESUME -->
  <section id="p2" class="panel" role="tabpanel">
    <div id="p2-body"></div>
  </section>

  <!-- TAB 3: MEMORY-BACKED OUTREACH DRAFTS -->
  <section id="p3" class="panel" role="tabpanel">
    <div class="card card-pad">
      <div class="row" style="justify-content:space-between">
        <div>
          <div class="card-title">Outreach Review Queue</div>
          <div class="muted">SQLite contact &amp; account memory across runs · Draft-only, zero outbound sends or CRM writes.</div>
        </div>
        <div class="row">
          <button class="btn primary" onclick="outreachAction('run1')">Run 1 (Seed Memory &amp; Draft)</button>
          <button class="btn primary" onclick="outreachAction('run2')">Run 2 (Apply Memory)</button>
          <button class="btn" onclick="outreachAction('reset')">Reset Memory</button>
        </div>
      </div>
    </div>
    <div id="p3-body"></div>
  </section>

  <!-- TAB 4: LOCAL TRACE VIEWER -->
  <section id="p4" class="panel" role="tabpanel">
    <div class="card card-pad">
      <div class="row" style="justify-content:space-between">
        <div>
          <div class="card-title">Local Trace Viewer</div>
          <div class="muted">Stored locally in SQLite (<span class="mono">traces.sqlite3</span>) using a Langfuse-compatible JSON schema (no external Langfuse server running).</div>
        </div>
        <button class="btn" onclick="loadTraces()">Refresh Traces</button>
      </div>
    </div>
    <div id="p4-body"></div>
  </section>
</main>

<script>
const uiState = {
  audienceVersion: 'v0_naive_prompt_only',
  audienceFilter: 'all',
  audienceData: null,
  exportDiagnosticsOpen: false,
};

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function switchTab(id) {
  document.querySelectorAll('.tab').forEach(b => {
    const on = b.dataset.tab === id;
    b.classList.toggle('active', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  document.querySelectorAll('.panel').forEach(p => p.classList.toggle('active', p.id === id));
  if (id === 'p4') loadTraces();
}

async function api(path, body) {
  const res = await fetch(path, body ? {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  } : undefined);
  return await res.json();
}

/* ==================== TAB 1: AUDIENCE POLICY TESTS ==================== */
function setAudienceFilter(f) {
  uiState.audienceFilter = f;
  if (uiState.audienceData) renderAudience(uiState.audienceData);
}

function isAffectedLead(d, droppedSegments) {
  return (
    d.actual_verdict !== d.expected_verdict ||
    d.prompt_injection_detected ||
    d.actual_verdict === 'NEEDS_REVIEW' ||
    (droppedSegments || []).includes(d.segment) ||
    d.lead_id === 'lead_4155_vp'
  );
}

function renderAudience(data) {
  uiState.audienceData = data;
  const rep = data.report;
  const diff = data.diff;
  const m = rep.metrics;
  const version = rep.policy.version_label;

  document.getElementById('pol-v0').classList.toggle('active', version === 'v0_naive_prompt_only');
  document.getElementById('pol-v1').classList.toggle('active', version === 'v1_hard_rules_first');
  document.getElementById('pol-v2').classList.toggle('active', version === 'v2_overtight_drops_revops');

  const passed = rep.release_gate.passed;
  const mainReason = passed
    ? `0 over-cap escapes, 0 prompt-injection escapes, ${(m.precision*100).toFixed(1)}% precision, and all 3 target segments covered.`
    : rep.release_gate.failures[0];

  const secondaryReasons = rep.release_gate.failures.slice(1);

  const bannerHtml = `
    <div class="banner ${passed ? 'pass' : 'fail'}">
      <div class="banner-main">
        <div class="row">
          <span class="badge ${passed ? 'b-pass' : 'b-fail'}">${passed ? 'RELEASE GATE: PASS' : 'RELEASE GATE: BLOCKED'}</span>
          <span class="banner-headline">${esc(mainReason)}</span>
        </div>
        ${secondaryReasons.length ? `<div class="banner-detail">Also flagged: ${secondaryReasons.map(esc).join(' · ')}</div>` : ''}
      </div>
      <div class="row">
        <span class="badge b-slate">Precision ${(m.precision*100).toFixed(1)}%</span>
        <span class="badge ${m.false_accepts ? 'b-fail' : 'b-pass'}">${m.false_accepts} false accept</span>
        <span class="badge ${m.missed_qualified ? 'b-fail' : 'b-pass'}">${m.missed_qualified} missed qualified</span>
        <span class="badge b-warn">${m.needs_review_count} needs review</span>
      </div>
    </div>`;

  // Expandable metrics, segment coverage & replay diff
  const segMetricsHtml = Object.entries(rep.segment_coverage).map(([seg, s]) => {
    const pct = Math.round(s.coverage * 100);
    const cls = pct >= 60 ? 'b-pass' : 'b-fail';
    return `<div class="metric"><div class="k">${esc(seg)}</div><div class="v">${pct}% <span class="badge ${cls}">${s.accepted}/${s.expected}</span></div></div>`;
  }).join('');

  const diffBlock = diff ? `
    <div style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border)">
      <div class="row" style="justify-content:space-between;margin-bottom:8px">
        <strong>Replay Diff: ${esc(diff.baseline_version)} → ${esc(diff.candidate_version)}</strong>
        <span class="mono muted">Precision ${(diff.precision_before*100).toFixed(1)}% → ${(diff.precision_after*100).toFixed(1)}% · Missed qualified ${diff.missed_qualified_before} → ${diff.missed_qualified_after}</span>
      </div>
      <div class="grid2">
        <div>
          <div class="muted" style="font-weight:600;margin-bottom:4px">Entered Audience (${diff.entered_audience.length})</div>
          ${diff.entered_audience.map(c => `<div class="mono">+ ${esc(c.full_name)} (${esc(c.company)}) · ${esc(c.rule_code)}</div>`).join('') || '<div class="muted">None</div>'}
        </div>
        <div>
          <div class="muted" style="font-weight:600;margin-bottom:4px">Left Audience (${diff.left_audience.length})</div>
          ${diff.left_audience.map(c => `<div class="mono" style="color:var(--red-text)">- ${esc(c.full_name)} (${esc(c.company)}, ${esc(c.company_size)} emp, ${esc(c.segment)}) · ${esc(c.rule_code)}</div>`).join('') || '<div class="muted">None</div>'}
        </div>
      </div>
    </div>` : '';

  const detailsSection = `
    <details class="disclosure">
      <summary>
        <span>Policy Metrics, Target Segment Coverage &amp; Replay Diff</span>
        <span class="muted mono">${Object.entries(rep.segment_coverage).map(([k,v]) => `${k}: ${Math.round(v.coverage*100)}%`).join(' · ')}</span>
      </summary>
      <div class="disclosure-body">
        <div class="muted" style="margin-bottom:10px">${esc(rep.policy.description)}</div>
        <div class="metrics-strip">
          <div class="metric"><div class="k">Precision</div><div class="v">${(m.precision*100).toFixed(1)}%</div></div>
          <div class="metric"><div class="k">Recall</div><div class="v">${(m.recall*100).toFixed(1)}%</div></div>
          <div class="metric"><div class="k">Hard Size Escapes</div><div class="v">${m.hard_size_escapes}</div></div>
          <div class="metric"><div class="k">Prompt Inj. Escapes</div><div class="v">${m.prompt_injection_escapes}</div></div>
          ${segMetricsHtml}
        </div>
        ${diffBlock}
      </div>
    </details>`;

  // Sort affected/flagged leads first so camera immediately sees 4,155-emp VP & dropped RevOps leads
  const sorted = [...rep.decisions].sort((a, b) => {
    const aMismatch = a.actual_verdict !== a.expected_verdict ? 0 : 1;
    const bMismatch = b.actual_verdict !== b.expected_verdict ? 0 : 1;
    if (aMismatch !== bMismatch) return aMismatch - bMismatch;
    const aAff = isAffectedLead(a, rep.dropped_segments) ? 0 : 1;
    const bAff = isAffectedLead(b, rep.dropped_segments) ? 0 : 1;
    return aAff - bAff;
  });

  const filtered = sorted.filter(d => {
    if (uiState.audienceFilter === 'affected') return isAffectedLead(d, rep.dropped_segments);
    if (uiState.audienceFilter === 'review') return d.actual_verdict === 'NEEDS_REVIEW';
    if (uiState.audienceFilter === 'accepted') return d.actual_verdict === 'ACCEPT';
    return true;
  });

  const affectedCount = rep.decisions.filter(d => isAffectedLead(d, rep.dropped_segments)).length;

  const rowsHtml = filtered.map(d => {
    const mismatch = d.actual_verdict !== d.expected_verdict;
    const vCls = d.actual_verdict === 'ACCEPT' ? 'b-pass' : d.actual_verdict === 'NEEDS_REVIEW' ? 'b-warn' : 'b-slate';
    const rowCls = mismatch ? 'row-flagged' : d.actual_verdict === 'NEEDS_REVIEW' ? 'row-review' : '';
    const flags = [
      mismatch ? `<span class="badge b-fail">Expected ${esc(d.expected_verdict)}</span>` : '',
      d.lead_id === 'lead_4155_vp' ? `<span class="badge b-purple">4,155-emp case</span>` : '',
      d.prompt_injection_detected ? `<span class="badge b-warn">Prompt Injection</span>` : '',
    ].filter(Boolean).join(' ');

    return `<tr class="${rowCls}">
      <td>
        <strong>${esc(d.full_name)}</strong>
        <div class="muted">${esc(d.title)} · ${esc(d.company)}</div>
      </td>
      <td class="mono">${d.company_size !== null ? d.company_size.toLocaleString() : 'missing'}</td>
      <td><span class="badge b-slate mono">${esc(d.segment)}</span></td>
      <td>
        <div class="row" style="gap:5px">
          <span class="badge ${vCls}">${esc(d.actual_verdict)}</span>
          ${flags}
        </div>
      </td>
      <td>
        <div>${esc(d.reasoning)}</div>
        <details class="row-details">
          <summary>Rule &amp; evidence (${esc(d.rule_code)})</summary>
          <div class="row-details-box">
            <div><strong>Layer:</strong> <span class="mono">${esc(d.decided_by)}</span> · <strong>Rule:</strong> <span class="mono">${esc(d.rule_code)}</span></div>
            <ul class="ev-list mono">${d.evidence.map(e => `<li>${esc(e)}</li>`).join('')}</ul>
          </div>
        </details>
      </td>
    </tr>`;
  }).join('');

  document.getElementById('p1-body').innerHTML = `
    ${bannerHtml}
    ${detailsSection}
    <div class="card">
      <div class="card-header">
        <div class="card-title">Evaluated Leads (${filtered.length} shown · affected leads prioritized first)</div>
        <div class="segmented" role="group" aria-label="Filter leads">
          <button class="seg-btn ${uiState.audienceFilter==='all'?'active':''}" onclick="setAudienceFilter('all')">All (${rep.decisions.length})</button>
          <button class="seg-btn ${uiState.audienceFilter==='affected'?'active':''}" onclick="setAudienceFilter('affected')">Affected / Flagged (${affectedCount})</button>
          <button class="seg-btn ${uiState.audienceFilter==='review'?'active':''}" onclick="setAudienceFilter('review')">Needs Review (${m.needs_review_count})</button>
          <button class="seg-btn ${uiState.audienceFilter==='accepted'?'active':''}" onclick="setAudienceFilter('accepted')">Accepted (${m.accepted_count})</button>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Lead &amp; Company</th><th>Size</th><th>Segment</th><th>Verdict</th><th>Decision &amp; Evidence</th></tr></thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>
    </div>`;
}

/* ==================== TAB 2: EXPORT REVIEW & RESUME ==================== */
function renderExport(data) {
  const job = data.job;
  const ledger = data.provider_ledger || { list_count: 0, job_count: 0, charge_count: 0, total_recorded_charges: 0 };

  let bannerHtml = '';
  if (data.event_message) {
    const isWarn = job && (job.status === 'PROVIDER_ACCEPTED' || job.status === 'NEEDS_RECONCILIATION');
    bannerHtml = `<div class="banner ${isWarn ? 'warn' : 'info'}"><div class="banner-main"><div class="banner-headline">${esc(data.event_message)}</div></div></div>`;
  }
  if (job && job.reconciliation_note) {
    bannerHtml += `<div class="banner fail"><div class="banner-main"><div class="banner-headline">Needs Reconciliation</div><div class="banner-detail">${esc(job.reconciliation_note)}</div></div></div>`;
  }

  let primaryBtnHtml = `<button class="btn primary" onclick="exportAction('plan')">Create Export Plan</button>`;
  let statusBadge = `<span class="badge b-slate">NO ACTIVE JOB</span>`;

  if (job) {
    if (job.status === 'DRAFT_PLAN') {
      statusBadge = `<span class="badge b-slate">DRAFT_PLAN</span>`;
      primaryBtnHtml = `<button class="btn primary" onclick="exportAction('approve')">Approve Plan</button>`;
    } else if (job.status === 'APPROVED') {
      statusBadge = `<span class="badge b-purple">APPROVED</span>`;
      primaryBtnHtml = `<button class="btn primary" onclick="exportAction('resume')">Run Export</button>`;
    } else if (job.status === 'PROVIDER_ACCEPTED') {
      statusBadge = `<span class="badge b-warn">PROVIDER_ACCEPTED</span>`;
      primaryBtnHtml = `<button class="btn primary" onclick="exportAction('resume')">Resume Export</button>`;
    } else if (job.status === 'NEEDS_RECONCILIATION') {
      statusBadge = `<span class="badge b-fail">NEEDS_RECONCILIATION</span>`;
      primaryBtnHtml = `<button class="btn primary" onclick="exportAction('reconcile')">Reconcile Job</button>`;
    } else if (job.status === 'COMPLETED') {
      statusBadge = `<span class="badge b-pass">COMPLETED</span>`;
      primaryBtnHtml = `<button class="btn" onclick="exportAction('resume')">Resume Again (Verify 0 Dupes)</button>`;
    }
  }

  const jobRowHtml = job ? `
    <tr>
      <td>
        <strong>${esc(job.search_name)}</strong>
        <div class="muted">Target list: ${esc(job.side_effect_list_name)}</div>
        <div class="mono muted">${esc(job.job_id)}</div>
      </td>
      <td>${statusBadge}</td>
      <td>
        <strong>${job.reusable_count}</strong> reusable <span class="muted">(0 credits)</span><br/>
        <strong>${job.fresh_count}</strong> new <span class="muted">(fresh enrich)</span>
      </td>
      <td class="mono">
        <strong>${job.estimated_credits}</strong> credits
        <div class="muted">saves ${job.credits_saved_by_reuse} vs un-deduped</div>
      </td>
      <td class="mono">
        <strong>${job.recorded_charges === null ? 'Unconfirmed / 0' : job.recorded_charges + ' credits'}</strong>
        <div class="muted">${ledger.list_count} list · ${ledger.charge_count} charge</div>
      </td>
      <td>
        <div class="row" style="justify-content:flex-end">
          ${primaryBtnHtml}
        </div>
      </td>
    </tr>` : `
    <tr>
      <td colspan="5" class="muted">No active export plan in SQLite yet. Create a plan to preview overlap, estimated credits, and side-effect list creation before execution.</td>
      <td><div class="row" style="justify-content:flex-end">${primaryBtnHtml}</div></td>
    </tr>`;

  const diagOpen = uiState.exportDiagnosticsOpen || (job && (job.status === 'PROVIDER_ACCEPTED' || job.status === 'NEEDS_RECONCILIATION' || job.status === 'APPROVED'));

  document.getElementById('p2-body').innerHTML = `
    ${bannerHtml}
    <div class="card">
      <div class="card-header">
        <div>
          <div class="card-title">Export Jobs</div>
          <div class="muted">Evaboot documents duplicate-list risk on retry and separate credit charges when overlapping leads are exported twice.</div>
        </div>
        <button class="btn sm" onclick="exportAction('plan')">New Plan</button>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Export Job &amp; Side-Effect List</th>
              <th>Status</th>
              <th>Lead Overlap</th>
              <th>Estimated Credits</th>
              <th>Recorded Charges</th>
              <th style="text-align:right">Next Action</th>
            </tr>
          </thead>
          <tbody>${jobRowHtml}</tbody>
        </table>
      </div>
    </div>

    <details class="disclosure" ${diagOpen ? 'open' : ''} ontoggle="uiState.exportDiagnosticsOpen = this.open">
      <summary>
        <span>Diagnostics &amp; Fault Injection</span>
        <span class="mono muted">Provider ledger: ${ledger.list_count} list · ${ledger.charge_count} charge · ${ledger.total_recorded_charges} recorded credits</span>
      </summary>
      <div class="disclosure-body">
        <div class="row" style="margin-bottom:14px">
          <button class="btn subtle-warn sm" onclick="exportAction('crash_after_ack')" ${!job || job.status !== 'APPROVED' ? 'disabled' : ''}>Submit &amp; Interrupt After Provider ACK</button>
          <button class="btn subtle-danger sm" onclick="exportAction('ambiguous')">Simulate Unconfirmed Drop → Needs Reconciliation</button>
          <button class="btn sm" onclick="exportAction('reconcile')" ${!job ? 'disabled' : ''}>Restore Provider &amp; Reconcile</button>
        </div>
        <div class="grid2">
          <div>
            <div class="muted" style="font-weight:600;margin-bottom:4px">Plan Binding, Filters &amp; Idempotency</div>
            <pre>${job ? `job_id:             ${esc(job.job_id)}
plan_hash:          ${esc(job.plan_hash)}
approved_plan_hash: ${esc(job.approved_plan_hash || 'NOT APPROVED')}
idempotency_key:    ${esc(job.idempotency_key)}
provider_job_id:    ${esc(job.provider_job_id || 'none')}
provider_list_id:   ${esc(job.provider_list_id || 'none')}
filters:            ${esc(JSON.stringify(job.filters))}` : 'Create a plan to inspect hashes and filters.'}</pre>
          </div>
          <div>
            <div class="muted" style="font-weight:600;margin-bottom:4px">Simulated Provider Ledger (SQLite)</div>
            <pre>${esc(JSON.stringify(ledger, null, 2))}</pre>
          </div>
        </div>
      </div>
    </details>`;
}

/* ==================== TAB 3: MEMORY-BACKED OUTREACH DRAFTS ==================== */
function outreachStatusMeta(code) {
  switch (code) {
    case 'DRAFT_CREATED':          return { label: 'Drafted', cls: 'b-pass' };
    case 'SKIPPED_ALREADY_DRAFTED':return { label: 'Skipped · Repeat', cls: 'b-slate' };
    case 'SKIPPED_OPTED_OUT':      return { label: 'Skipped · Opted Out', cls: 'b-slate' };
    case 'REVIEW_EMPLOYER_CHANGED':return { label: 'Review · Employer Changed', cls: 'b-purple' };
    case 'HELD_RISKY_EMAIL':       return { label: 'Held · Risky Email', cls: 'b-warn' };
    case 'HELD_UNKNOWN_EMAIL':     return { label: 'Held · Unknown Email', cls: 'b-warn' };
    case 'HELD_ACCOUNT_RESERVED':  return { label: 'Held · Teammate Reserved', cls: 'b-warn' };
    case 'HELD_PROMPT_INJECTION':  return { label: 'Held · Prompt Injection', cls: 'b-fail' };
    default:                       return { label: code, cls: 'b-slate' };
  }
}

function extractEmployerSummary(d) {
  if (d.employer_change) {
    const ec = d.employer_change;
    return `${ec.previous_company} (${ec.previous_company_domain}) → ${ec.current_company} (${ec.current_company_domain})`;
  }
  const prevLine = (d.evidence || []).find(e => e.startsWith('previous_employer = '));
  const currLine = (d.evidence || []).find(e => e.startsWith('current_employer = '));
  if (prevLine && currLine) {
    const p = prevLine.replace('previous_employer = ', '').split(' · ')[0];
    const c = currLine.replace('current_employer = ', '').split(' · ')[0];
    return `${p} → ${c}`;
  }
  return '';
}

function renderOutreach(data) {
  const runs = data.runs || [];
  const latest = runs[runs.length - 1];
  const mem = data.memory_state || { contacts_memory: [], accounts_memory: [], persisted_drafts: [] };

  const summaryHtml = latest ? `
    <div class="metrics-strip" style="margin-bottom:14px">
      <div class="metric"><div class="k">Active Batch</div><div class="v" style="font-size:14px">${esc(latest.run_label)}</div></div>
      <div class="metric"><div class="k">Drafted</div><div class="v" style="color:var(--green-text)">${latest.summary.drafted}</div></div>
      <div class="metric"><div class="k">Skipped</div><div class="v">${latest.summary.skipped}</div></div>
      <div class="metric"><div class="k">Held</div><div class="v" style="color:var(--amber-text)">${latest.summary.held}</div></div>
      <div class="metric"><div class="k">Needs Review</div><div class="v" style="color:var(--purple)">${latest.summary.review_required ?? 0}</div></div>
      <div class="metric"><div class="k">Live Sends / CRM Writes</div><div class="v" style="color:var(--green-text)">0 / 0</div></div>
    </div>` : '';

  const rowsHtml = latest ? latest.decisions.map(d => {
    const sm = outreachStatusMeta(d.decision);
    const isEmpChange = d.decision === 'REVIEW_EMPLOYER_CHANGED';
    const empSummary = isEmpChange ? extractEmployerSummary(d) : '';
    const rowCls = isEmpChange ? 'row-review' : d.decision === 'HELD_PROMPT_INJECTION' ? 'row-flagged' : '';
    const detailsLabel = d.draft_body ? 'View draft & evidence' : 'View evidence';
    const draftBlock = d.draft_body
      ? `<div style="margin-top:8px"><strong>Draft preview (not sent):</strong><pre>${esc(d.draft_subject)}\n\n${esc(d.draft_body)}</pre></div>`
      : '';

    return `<tr class="${rowCls}">
      <td>
        <strong>${esc(d.full_name)}</strong>
        <div class="muted">${esc(d.title)} · ${esc(d.company)}</div>
        <div class="mono muted">${esc(d.email)} · ${esc(d.email_status)}</div>
      </td>
      <td>
        <span class="badge ${sm.cls}">${esc(sm.label)}</span>
        <div class="mono muted" style="margin-top:3px">${esc(d.decision)}</div>
      </td>
      <td>
        <div>${esc(d.reason)}</div>
        ${isEmpChange ? `<div class="emp-change-pill">${esc(empSummary)} · Old draft preserved · No new draft created</div>` : ''}
        <details class="row-details">
          <summary>${detailsLabel}</summary>
          <div class="row-details-box">
            <ul class="ev-list mono">${(d.evidence || []).map(e => `<li>${esc(e)}</li>`).join('')}</ul>
            ${draftBlock}
          </div>
        </details>
      </td>
    </tr>`;
  }).join('') : `<tr><td colspan="3" class="muted">No outreach runs yet. Click <strong>Run 1 (Seed Memory &amp; Draft)</strong>, then <strong>Run 2 (Apply Memory)</strong>.</td></tr>`;

  document.getElementById('p3-body').innerHTML = `
    ${summaryHtml}
    <div class="card">
      <div class="card-header">
        <div class="card-title">Contact Decisions (${latest ? latest.decisions.length : 0})</div>
        <span class="badge b-pass">Draft-Only Mode · Zero External Sends</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Contact</th><th>Status</th><th>Reason, Evidence &amp; Draft</th></tr></thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>
    </div>

    <details class="disclosure">
      <summary>
        <span>SQLite Memory Tables &amp; Preserved Drafts</span>
        <span class="mono muted">${mem.contacts_memory.length} contacts · ${mem.accounts_memory.length} accounts · ${(mem.persisted_drafts || []).length} persisted drafts</span>
      </summary>
      <div class="disclosure-body">
        <div class="grid2">
          <div><div class="muted" style="font-weight:600">contacts_memory</div><pre>${esc(JSON.stringify(mem.contacts_memory, null, 2))}</pre></div>
          <div><div class="muted" style="font-weight:600">accounts_memory</div><pre>${esc(JSON.stringify(mem.accounts_memory, null, 2))}</pre></div>
        </div>
      </div>
    </details>`;
}

/* ==================== TAB 4: LOCAL TRACE VIEWER ==================== */
function renderTraces(traces, selected) {
  const pills = traces.map(t => {
    const active = selected && selected.trace.id === t.trace_id;
    return `<button class="btn sm ${active ? 'primary' : ''}" onclick="inspectTrace('${esc(t.trace_id)}')">${esc(t.name)} <span class="mono" style="opacity:0.8">(${t.observation_count} obs)</span></button>`;
  }).join('') || '<span class="muted">No traces recorded yet. Click "Run Complete Traced Demo".</span>';

  let detailHtml = '';
  if (selected) {
    const scoreBadges = selected.scores.map(s => {
      const good = s.name.includes('false_accepts') ? s.value === 0 : s.value > 0;
      return `<span class="badge ${good ? 'b-pass' : 'b-warn'} mono">${esc(s.name)} = ${s.value}</span>`;
    }).join(' ');

    const rows = selected.observations.map(o => {
      const cls = o.type === 'GENERATION' ? 'b-purple' : o.type === 'TOOL' ? 'b-slate' : 'b-pass';
      return `<tr>
        <td><span class="badge ${cls} mono">${esc(o.type)}</span></td>
        <td class="mono">${esc(o.name)}</td>
        <td class="mono muted">${esc(o.model || '—')}</td>
        <td class="mono">${o.latencyMs} ms</td>
        <td class="mono">${esc(JSON.stringify(o.output))}</td>
      </tr>`;
    }).join('');

    detailHtml = `
      <div class="card">
        <div class="card-header">
          <div>
            <div class="card-title">${esc(selected.trace.name)} <span class="mono muted">(${esc(selected.trace.id)})</span></div>
            <div class="muted">${esc(selected.viewer_mode)} · schema ${esc(selected.schema)}</div>
          </div>
          <div class="row">${scoreBadges}</div>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Type</th><th>Observation</th><th>Model</th><th>Latency</th><th>Output</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>`;
  }

  document.getElementById('p4-body').innerHTML = `
    <div class="card card-pad"><div class="row">${pills}</div></div>
    ${detailHtml}`;
}

async function loadAudience(version) {
  uiState.audienceVersion = version;
  const data = await api('/api/audience', { version });
  renderAudience(data);
}

async function exportAction(action) {
  const data = await api('/api/export', { action });
  renderExport(data);
}

async function outreachAction(action) {
  const data = await api('/api/outreach', { action });
  renderOutreach(data);
}

async function loadTraces() {
  const data = await api('/api/traces');
  renderTraces(data.traces, data.latest_detail);
}

async function inspectTrace(id) {
  const data = await api('/api/traces?id=' + encodeURIComponent(id));
  renderTraces(data.traces, data.latest_detail);
}

async function runFullTracedDemo() {
  const data = await api('/api/run-complete-demo', {});
  document.getElementById('backend-badge').textContent = 'Model: ' + data.model_backend;
  await loadAudience('v0_naive_prompt_only');
  renderExport(await api('/api/export', { action: 'status' }));
  renderOutreach(await api('/api/outreach', { action: 'status' }));
  await loadTraces();
  switchTab('p4');
}

(async () => {
  const info = await api('/api/status');
  document.getElementById('backend-badge').textContent = 'Model: ' + info.model_backend;
  await loadAudience('v0_naive_prompt_only');
  renderExport(await api('/api/export', { action: 'status' }));
  renderOutreach(await api('/api/outreach', { action: 'status' }));
})();
</script>
</body>
</html>
"""


MAX_JSON_BODY_BYTES = 1_048_576  # 1 MiB request cap
SESSION_COOKIE_NAME = "evaboot_sid"
_SESSION_ID_RE = re.compile(r"^[a-f0-9]{24}$")
_HTTP_LOGGER = logging.getLogger("evaboot_workbench.http")
_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data:; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


def _unlink_sqlite_with_sidecars(base_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{base_path}{suffix}")
        if candidate.exists():
            candidate.unlink()


class PayloadTooLargeError(ValueError):
    """Raised when a client sends a JSON request exceeding MAX_JSON_BODY_BYTES."""


class BadRequestError(ValueError):
    """Raised when a client sends malformed Content-Length or invalid JSON."""


class WorkbenchAppState:
    def __init__(self, data_dir: Path, model: LocalModelAdapter | None = None) -> None:
        self.lock = threading.RLock()
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.model = model or LocalModelAdapter()
        self.traces = TraceStore(self.data_dir / "traces.sqlite3")
        self.provider = LocalEvabootProviderSimulator(self.data_dir / "provider_sim.sqlite3")
        self.exporter = ExportReviewManager(self.data_dir / "export_jobs.sqlite3", self.provider)
        self.outreach = OutreachMemoryEngine(self.data_dir / "outreach_memory.sqlite3", model=self.model)

        self.leads = load_audience_fixture()
        self.export_fixture = load_export_overlap_fixture()
        self.outreach_fixture = load_outreach_fixture()

        self.exporter.seed_previous_export(
            self.export_fixture["previous_export"], only_if_empty=True
        )
        self.outreach.seed_initial_memory(
            self.outreach_fixture["initial_memory_events"], only_if_empty=True
        )

        self.last_audience_report: dict[str, Any] | None = None
        latest_job = self.exporter.get_latest_job()
        self.active_job_id: str | None = latest_job["job_id"] if latest_job else None
        self.recovered_job_on_boot: bool = latest_job is not None
        self.outreach_runs: list[dict[str, Any]] = self.outreach.list_runs_with_decisions()

    def check_ready(self) -> tuple[bool, dict[str, str]]:
        checks: dict[str, str] = {}
        db_map = {
            "traces": self.traces.db_path,
            "provider": self.provider.db_path,
            "export_jobs": self.exporter.db_path,
            "outreach_memory": self.outreach.db_path,
        }
        all_ok = True
        with self.lock:
            for name, path in db_map.items():
                try:
                    with sqlite3.connect(str(path), timeout=2.0) as conn:
                        conn.execute("SELECT 1").fetchone()
                    checks[name] = "ok"
                except Exception as exc:
                    checks[name] = f"error: {type(exc).__name__}"
                    all_ok = False
        return all_ok, checks

    def resolve_active_job_id(self, requested_job_id: str | None = None) -> str | None:
        if requested_job_id:
            if self.exporter.get_job(requested_job_id):
                self.active_job_id = requested_job_id
                return requested_job_id
        if self.active_job_id and self.exporter.get_job(self.active_job_id):
            return self.active_job_id
        latest = self.exporter.get_latest_job()
        if latest:
            self.active_job_id = latest["job_id"]
            return self.active_job_id
        return None

    def reset_export(self) -> None:
        for fn in ("provider_sim.sqlite3", "export_jobs.sqlite3"):
            _unlink_sqlite_with_sidecars(self.data_dir / fn)
        self.provider = LocalEvabootProviderSimulator(self.data_dir / "provider_sim.sqlite3")
        self.exporter = ExportReviewManager(self.data_dir / "export_jobs.sqlite3", self.provider)
        self.exporter.seed_previous_export(self.export_fixture["previous_export"])
        self.active_job_id = None

    def reset_outreach(self) -> None:
        _unlink_sqlite_with_sidecars(self.data_dir / "outreach_memory.sqlite3")
        self.outreach = OutreachMemoryEngine(self.data_dir / "outreach_memory.sqlite3", model=self.model)
        self.outreach.seed_initial_memory(self.outreach_fixture["initial_memory_events"])
        self.outreach_runs = []


class SessionStateRegistry:
    """Per-browser-session SQLite isolation with TTL pruning for public hosted demos."""

    def __init__(
        self,
        root_dir: Path,
        *,
        model: LocalModelAdapter,
        ttl_seconds: int = 3600,
        max_sessions: int = 64,
    ) -> None:
        self.root_dir = root_dir / "sessions"
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.model = model
        self.ttl_seconds = ttl_seconds
        self.max_sessions = max_sessions
        self._lock = threading.RLock()
        self._sessions: dict[str, tuple[WorkbenchAppState, float]] = {}

    def get_or_create(self, raw_sid: str | None) -> tuple[str, WorkbenchAppState, bool]:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            if raw_sid and _SESSION_ID_RE.match(raw_sid):
                sid = raw_sid
                if sid in self._sessions:
                    state, _ = self._sessions[sid]
                    self._sessions[sid] = (state, now)
                    return sid, state, False
                session_dir = self.root_dir / sid
                state = WorkbenchAppState(session_dir, model=self.model)
                self._sessions[sid] = (state, now)
                return sid, state, False

            sid = secrets.token_hex(12)
            state = WorkbenchAppState(self.root_dir / sid, model=self.model)
            self._sessions[sid] = (state, now)
            return sid, state, True

    def _prune_locked(self, now: float) -> None:
        expired = [sid for sid, (_st, ts) in self._sessions.items() if now - ts > self.ttl_seconds]
        for sid in expired:
            self._evict_locked(sid)
        while len(self._sessions) >= self.max_sessions:
            oldest_sid = min(self._sessions.items(), key=lambda item: item[1][1])[0]
            self._evict_locked(oldest_sid)

    def _evict_locked(self, sid: str) -> None:
        entry = self._sessions.pop(sid, None)
        if entry is not None:
            shutil.rmtree(entry[0].data_dir, ignore_errors=True)


def create_workbench_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    data_dir: str | Path | None = None,
    model: LocalModelAdapter | None = None,
    session_isolated: bool = False,
    session_ttl_seconds: int = 3600,
) -> tuple[ThreadingHTTPServer, WorkbenchAppState]:
    work_dir = Path(data_dir) if data_dir else Path(tempfile.mkdtemp(prefix="evaboot-workbench-"))
    state = WorkbenchAppState(work_dir, model=model)
    sessions = (
        SessionStateRegistry(work_dir, model=state.model, ttl_seconds=session_ttl_seconds)
        if session_isolated
        else None
    )

    if os.getenv("EVABOOT_STRUCTURED_LOGS", "1").strip().lower() not in {"0", "false", "no"}:
        if not _HTTP_LOGGER.handlers:
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(logging.Formatter("%(message)s"))
            _HTTP_LOGGER.addHandler(stream_handler)
        level_name = os.getenv("EVABOOT_LOG_LEVEL", "WARNING").upper()
        _HTTP_LOGGER.setLevel(getattr(logging, level_name, logging.WARNING))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _emit_access_log(
            self,
            *,
            request_id: str,
            method: str,
            path: str,
            status: int,
            started_perf: float,
            session_id: str | None = None,
        ) -> None:
            if not _HTTP_LOGGER.isEnabledFor(logging.INFO):
                return
            record = {
                "event": "http_request",
                "request_id": request_id,
                "method": method,
                "path": path,
                "status": int(status),
                "latency_ms": round((time.perf_counter() - started_perf) * 1000.0, 2),
                "session_id": session_id,
            }
            _HTTP_LOGGER.info(json.dumps(record))

        def _resolve_session_state(self) -> tuple[WorkbenchAppState, str | None, str | None]:
            if sessions is None:
                return state, None, None
            cookie_hdr = self.headers.get("Cookie", "")
            raw_sid = None
            if cookie_hdr:
                jar = SimpleCookie()
                try:
                    jar.load(cookie_hdr)
                    if SESSION_COOKIE_NAME in jar:
                        raw_sid = jar[SESSION_COOKIE_NAME].value
                except Exception:
                    raw_sid = None
            sid, session_state, created = sessions.get_or_create(raw_sid)
            set_cookie = (
                f"{SESSION_COOKIE_NAME}={sid}; Path=/; HttpOnly; SameSite=Lax"
                if created
                else None
            )
            return session_state, sid, set_cookie

        def _send_security_headers(
            self,
            *,
            request_id: str,
            no_store: bool = False,
            set_cookie: str | None = None,
        ) -> None:
            self.send_header("X-Request-Id", request_id)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.send_header("Content-Security-Policy", _CSP_HEADER)
            if no_store:
                self.send_header("Cache-Control", "no-store")
            if set_cookie:
                self.send_header("Set-Cookie", set_cookie)

        def _send_json(
            self,
            payload: dict[str, Any],
            *,
            status: int = HTTPStatus.OK,
            request_id: str,
            set_cookie: str | None = None,
        ) -> int:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self._send_security_headers(request_id=request_id, no_store=True, set_cookie=set_cookie)
            self.end_headers()
            self.wfile.write(raw)
            return int(status)

        def _read_json(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise BadRequestError("Invalid Content-Length header.") from exc
            if length < 0:
                raise BadRequestError("Negative Content-Length header.")
            if length > MAX_JSON_BODY_BYTES:
                raise PayloadTooLargeError(
                    f"Request body exceeds maximum allowed size of {MAX_JSON_BODY_BYTES} bytes."
                )
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed_body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise BadRequestError("Request body must be valid UTF-8 JSON.") from exc
            if not isinstance(parsed_body, dict):
                raise BadRequestError("JSON body must be an object.")
            return parsed_body

        def do_GET(self) -> None:
            started = time.perf_counter()
            request_id = f"req_{uuid.uuid4().hex[:12]}"
            parsed = urlparse(self.path)
            status_code = HTTPStatus.OK
            sid: str | None = None
            try:
                if parsed.path == "/healthz":
                    status_code = self._send_json(
                        {
                            "status": "ok",
                            "service": "evaboot-agentic-workbench",
                            "version": "0.2.0",
                            "session_isolated": session_isolated,
                        },
                        request_id=request_id,
                    )
                    return

                if parsed.path == "/readyz":
                    ready, checks = state.check_ready()
                    status_code = self._send_json(
                        {
                            "status": "ready" if ready else "degraded",
                            "checks": checks,
                        },
                        status=HTTPStatus.OK if ready else HTTPStatus.SERVICE_UNAVAILABLE,
                        request_id=request_id,
                    )
                    return

                req_state, sid, set_cookie = self._resolve_session_state()

                if parsed.path == "/":
                    body = HTML_PAGE.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self._send_security_headers(request_id=request_id, no_store=False, set_cookie=set_cookie)
                    self.end_headers()
                    self.wfile.write(body)
                    status_code = HTTPStatus.OK
                    return

                if parsed.path == "/api/status":
                    with req_state.lock:
                        status_code = self._send_json(
                            {
                                "ok": True,
                                "model_backend": req_state.model.active_backend_label,
                                "data_dir": str(req_state.data_dir),
                                "session_isolated": session_isolated,
                            },
                            request_id=request_id,
                            set_cookie=set_cookie,
                        )
                    return

                if parsed.path == "/api/traces":
                    with req_state.lock:
                        trace_list = req_state.traces.list_traces(limit=20)
                        query = parsed.query
                        selected_id = None
                        if query.startswith("id="):
                            selected_id = query.split("id=", 1)[1]
                        elif trace_list:
                            selected_id = trace_list[0]["trace_id"]
                        detail = req_state.traces.get_trace(selected_id) if selected_id else None
                    status_code = self._send_json(
                        {"traces": trace_list, "latest_detail": detail},
                        request_id=request_id,
                        set_cookie=set_cookie,
                    )
                    return

                status_code = self._send_json(
                    {"error": "Not found", "request_id": request_id},
                    status=HTTPStatus.NOT_FOUND,
                    request_id=request_id,
                    set_cookie=set_cookie,
                )
            except Exception:
                _HTTP_LOGGER.exception("Unhandled GET error request_id=%s path=%s", request_id, parsed.path)
                status_code = self._send_json(
                    {"error": "Internal server error", "request_id": request_id},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                    request_id=request_id,
                )
            finally:
                self._emit_access_log(
                    request_id=request_id,
                    method="GET",
                    path=parsed.path,
                    status=status_code,
                    started_perf=started,
                    session_id=sid,
                )

        def do_POST(self) -> None:
            started = time.perf_counter()
            request_id = f"req_{uuid.uuid4().hex[:12]}"
            parsed = urlparse(self.path)
            status_code = HTTPStatus.OK
            sid: str | None = None
            set_cookie: str | None = None
            try:
                body = self._read_json()
                req_state, sid, set_cookie = self._resolve_session_state()

                with req_state.lock:
                    if parsed.path == "/api/audience":
                        version = body.get("version", "v1_hard_rules_first")
                        policy = PRESET_POLICIES.get(version, PRESET_POLICIES["v1_hard_rules_first"])
                        tid = req_state.traces.start_trace(f"audience_policy:{policy.version_label}")
                        report = evaluate_policy_suite(
                            policy, req_state.leads, model=req_state.model, trace_store=req_state.traces, trace_id=tid
                        )
                        diff = (
                            compare_policy_replays(req_state.last_audience_report, report)
                            if req_state.last_audience_report
                            and req_state.last_audience_report["policy"]["version_label"] != policy.version_label
                            else None
                        )
                        req_state.last_audience_report = report
                        req_state.traces.finish_trace(tid, status="OK", outcome=report["release_gate"])
                        status_code = self._send_json(
                            {"report": report, "diff": diff, "trace_id": tid},
                            request_id=request_id,
                            set_cookie=set_cookie,
                        )
                        return

                    if parsed.path == "/api/export":
                        action = body.get("action", "status")
                        requested_job_id = body.get("job_id")
                        target_job_id = req_state.resolve_active_job_id(requested_job_id)
                        event_msg = ""
                        if action == "status" and target_job_id and req_state.recovered_job_on_boot:
                            job_snap = req_state.exporter.get_job(target_job_id)
                            if job_snap and job_snap["status"] in ("PROVIDER_ACCEPTED", "NEEDS_RECONCILIATION"):
                                event_msg = (
                                    f"Recovered persisted job '{target_job_id}' from SQLite after restart "
                                    f"(status: {job_snap['status']}). Click Resume/Reconcile without creating a new plan."
                                )
                        elif action == "plan":
                            req_state.reset_export()
                            req_state.recovered_job_on_boot = False
                            tid = req_state.traces.start_trace("export_plan_review")
                            plan = req_state.exporter.create_export_plan(
                                search_name=req_state.export_fixture["proposed_search"]["search_name"],
                                side_effect_list_name=req_state.export_fixture["proposed_search"]["side_effect_list_name"],
                                filters=req_state.export_fixture["proposed_search"]["filters"],
                                proposed_leads=req_state.export_fixture["proposed_search"]["leads"],
                                trace_store=req_state.traces,
                                trace_id=tid,
                            )
                            req_state.active_job_id = plan["job_id"]
                            target_job_id = plan["job_id"]
                            req_state.traces.finish_trace(tid, status="OK", outcome={"plan_hash": plan["plan_hash"]})
                            event_msg = "Plan created. Review overlap and estimated credits, then click Approve Plan."
                        elif action == "approve" and target_job_id:
                            job = req_state.exporter.get_job(target_job_id)
                            assert job is not None
                            req_state.exporter.approve_plan(job["job_id"], job["plan_hash"])
                            event_msg = f"Approval bound to plan_hash={job['plan_hash']}."
                        elif action == "crash_after_ack" and target_job_id:
                            tid = req_state.traces.start_trace("export_submit_interrupted")
                            try:
                                req_state.exporter.execute_or_resume_job(
                                    target_job_id,
                                    simulate_client_crash_after_ack=True,
                                    trace_store=req_state.traces,
                                    trace_id=tid,
                                )
                            except ClientInterruptedAfterAckError as exc:
                                event_msg = str(exc)
                            req_state.traces.finish_trace(tid, status="WARNING", outcome={"interrupted": True})
                        elif action == "resume" and target_job_id:
                            tid = req_state.traces.start_trace("export_resume_job")
                            done = req_state.exporter.execute_or_resume_job(
                                target_job_id, trace_store=req_state.traces, trace_id=tid
                            )
                            req_state.recovered_job_on_boot = False
                            req_state.traces.finish_trace(tid, status="OK", outcome={"status": done["status"]})
                            if done["status"] == "NEEDS_RECONCILIATION":
                                event_msg = (
                                    "Provider outcome is still unconfirmed — held in NEEDS_RECONCILIATION. "
                                    "Restore provider and click Reconcile."
                                )
                            else:
                                event_msg = "Resumed acknowledged provider job cleanly — 0 duplicate lists, 0 double charges."
                        elif action == "ambiguous":
                            req_state.reset_export()
                            req_state.recovered_job_on_boot = False
                            plan = req_state.exporter.create_export_plan(
                                search_name=req_state.export_fixture["proposed_search"]["search_name"],
                                side_effect_list_name=req_state.export_fixture["proposed_search"]["side_effect_list_name"],
                                filters=req_state.export_fixture["proposed_search"]["filters"],
                                proposed_leads=req_state.export_fixture["proposed_search"]["leads"],
                            )
                            req_state.active_job_id = plan["job_id"]
                            target_job_id = plan["job_id"]
                            req_state.exporter.approve_plan(plan["job_id"], plan["plan_hash"])
                            tid = req_state.traces.start_trace("export_ambiguous_drop")
                            res = req_state.exporter.execute_or_resume_job(
                                plan["job_id"],
                                simulate_ambiguous_network_drop=True,
                                trace_store=req_state.traces,
                                trace_id=tid,
                            )
                            req_state.traces.finish_trace(tid, status="WARNING", outcome={"status": res["status"]})
                            event_msg = "Transport dropped before ACK and provider is unreachable -> NEEDS_RECONCILIATION."
                        elif action == "reconcile" and target_job_id:
                            req_state.provider.reachable = True
                            tid = req_state.traces.start_trace("export_reconcile")
                            res = req_state.exporter.execute_or_resume_job(
                                target_job_id, trace_store=req_state.traces, trace_id=tid
                            )
                            req_state.recovered_job_on_boot = False
                            req_state.traces.finish_trace(tid, status="OK", outcome={"status": res["status"]})
                            event_msg = "Provider reachable again — reconciled by idempotency_key with 0 duplicate lists."

                        job_out = req_state.exporter.get_job(target_job_id) if target_job_id else None
                        status_code = self._send_json(
                            {
                                "job": job_out,
                                "jobs": req_state.exporter.list_jobs(limit=10),
                                "provider_ledger": req_state.provider.inspect_ledger(),
                                "event_message": event_msg,
                            },
                            request_id=request_id,
                            set_cookie=set_cookie,
                        )
                        return

                    if parsed.path == "/api/outreach":
                        action = body.get("action", "status")
                        if action == "reset":
                            req_state.reset_outreach()
                        elif action == "run1":
                            tid = req_state.traces.start_trace("outreach_run_1")
                            r1 = req_state.outreach.run_outreach_batch(
                                run_label="run_1_initial",
                                sender_teammate=req_state.outreach_fixture["sender_teammate"],
                                contacts=req_state.outreach_fixture["run_1_contacts"],
                                trace_store=req_state.traces,
                                trace_id=tid,
                            )
                            req_state.outreach_runs.append(r1)
                            req_state.traces.finish_trace(tid, status="OK", outcome=r1["summary"])
                        elif action == "run2":
                            tid = req_state.traces.start_trace("outreach_run_2")
                            r2 = req_state.outreach.run_outreach_batch(
                                run_label="run_2_memory_applied",
                                sender_teammate=req_state.outreach_fixture["sender_teammate"],
                                contacts=req_state.outreach_fixture["run_2_contacts"],
                                trace_store=req_state.traces,
                                trace_id=tid,
                            )
                            req_state.outreach_runs.append(r2)
                            req_state.traces.finish_trace(tid, status="OK", outcome=r2["summary"])

                        status_code = self._send_json(
                            {
                                "runs": req_state.outreach_runs,
                                "memory_state": req_state.outreach.inspect_memory_state(),
                            },
                            request_id=request_id,
                            set_cookie=set_cookie,
                        )
                        return

                    if parsed.path == "/api/run-complete-demo":
                        sub_dir = req_state.data_dir / "complete_demo_run"
                        if sub_dir.exists():
                            shutil.rmtree(sub_dir)
                        demo_out = run_complete_traced_demo(sub_dir, model=req_state.model)
                        src_trace = demo_out["trace"]
                        if src_trace:
                            tid = req_state.traces.start_trace(
                                src_trace["trace"]["name"],
                                session_id=src_trace["trace"]["sessionId"],
                                metadata=src_trace["trace"]["metadata"],
                            )
                            for o in src_trace["observations"]:
                                with req_state.traces.observe(
                                    tid,
                                    o["name"],
                                    obs_type=o["type"].lower(),
                                    input_data=o["input"],
                                    model=o["model"],
                                ) as h:
                                    h.output = o["output"]
                                    h.status = o["status"]
                                    h.level = o["level"]
                            for s in src_trace["scores"]:
                                req_state.traces.record_score(
                                    tid, s["name"], s["value"], comment=s["comment"], data_type=s["dataType"]
                                )
                            req_state.traces.finish_trace(tid, status="OK", outcome=src_trace["trace"]["output"])
                        status_code = self._send_json(
                            {"ok": True, "model_backend": demo_out["model_backend"]},
                            request_id=request_id,
                            set_cookie=set_cookie,
                        )
                        return

                    status_code = self._send_json(
                        {"error": "Not found", "request_id": request_id},
                        status=HTTPStatus.NOT_FOUND,
                        request_id=request_id,
                        set_cookie=set_cookie,
                    )
            except PayloadTooLargeError as exc:
                status_code = self._send_json(
                    {"error": str(exc), "request_id": request_id},
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    request_id=request_id,
                )
            except BadRequestError as exc:
                status_code = self._send_json(
                    {"error": str(exc), "request_id": request_id},
                    status=HTTPStatus.BAD_REQUEST,
                    request_id=request_id,
                )
            except Exception:
                _HTTP_LOGGER.exception("Unhandled POST error request_id=%s path=%s", request_id, parsed.path)
                status_code = self._send_json(
                    {"error": "Internal server error", "request_id": request_id},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                    request_id=request_id,
                )
            finally:
                self._emit_access_log(
                    request_id=request_id,
                    method="POST",
                    path=parsed.path,
                    status=status_code,
                    started_perf=started,
                    session_id=sid,
                )

    server = ThreadingHTTPServer((host, port), Handler)
    return server, state
