const audVersions = {
  v0_naive_prompt_only: 'V0 · Prompt only',
  v1_hard_rules_first: 'V1 · Hard rules first',
  v2_overtight_drops_revops: 'V2 · Exclude RevOps',
};
const audSegments = {
  sales_leadership: 'Sales leaders',
  revops_gtm: 'RevOps & GTM',
  founder_led_growth: 'Founders',
};
const audVerdicts = { ACCEPT: 'Accepted', REJECT: 'Rejected', NEEDS_REVIEW: 'Needs review' };
const audNumber = (n) => (n == null ? 'Unknown' : n.toLocaleString('en-US'));
const audPercent = (n) => Number((n * 100).toFixed(1)) + '%';
let audData;
let audBusy = false;

async function loadAudience(version = 'v0_naive_prompt_only', cap = 1000) {
  if (audBusy) return;
  const root = document.getElementById('p1');
  const focused = root.contains(document.activeElement) ? document.activeElement.id : null;
  audBusy = true;
  root.setAttribute('aria-busy', 'true');
  const settings = { version, max_employees: cap };
  if (audData) {
    const policy = audData.report.policy;
    settings.baseline = { version: policy.version_label, max_employees: policy.max_employees };
  }
  try {
    audData = await api('/api/audience', settings);
    renderAudience(audData);
    if (focused) document.getElementById(focused)?.focus({ preventScroll: true });
  } catch (error) {
    showError(error);
  } finally {
    audBusy = false;
    root.removeAttribute('aria-busy');
  }
}

function audHeadline(report) {
  const m = report.metrics;
  if (m.hard_size_escapes)
    return m.hard_size_escapes === 1
      ? 'One company exceeds the cap'
      : m.hard_size_escapes + ' companies exceed the cap';
  const ops = report.segment_coverage.revops_gtm;
  if (ops.expected && !ops.accepted) return 'All ' + ops.expected + ' RevOps buyers were missed';
  if (report.dropped_segments.length) return 'Segment coverage fell below target';
  if (m.prompt_injection_escapes) return 'Profile instructions changed a decision';
  if (!report.release_gate.passed) return 'Precision is below target';
  if (m.missed_qualified) return m.missed_qualified + ' qualified leads missed';
  return 'All ' + m.true_accepts + ' qualified leads retained';
}

function audStory(report) {
  const vp = report.decisions.find((d) => d.lead_id === 'lead_4155_vp');
  const cap = report.policy.max_employees;
  const ops = report.segment_coverage.revops_gtm;
  if (!ops.accepted && !report.policy.allowed_role_families.includes('revops_gtm')) {
    return 'Excluding RevOps removes the analyst, but it also cuts every qualified buyer in that segment.';
  }
  if (cap < 1000 && report.metrics.missed_qualified) {
    return (
      'The ' +
      audNumber(cap) +
      '-employee cap narrows the audience. Check who drops out against the original labels.'
    );
  }
  if (vp.company_size > cap) {
    return vp.actual_verdict === 'ACCEPT'
      ? 'Clara Moreau’s VP title outweighed the ' +
          audNumber(cap) +
          '-employee limit. Her company has 4,155 employees.'
      : 'The size rule rejects Clara’s 4,155-person company before her title is scored.';
  }
  return 'Clara’s 4,155-person company is inside the new limit. Compare the result with the original labels.';
}

function audMetrics(report, diff) {
  const m = report.metrics;
  const rows = [
    [
      'Precision',
      m.accepted_count ? audPercent(m.precision) : 'N/A',
      diff && audPercent(diff.precision_before),
    ],
    ['False accepts', m.false_accepts, diff?.false_accepts_before],
    ['Missed buyers', m.missed_qualified, diff?.missed_qualified_before],
  ];
  return rows
    .map(
      ([title, value, previous]) => `<div><span>${title}</span><strong>
    ${diff && previous !== value ? `<small>${previous} → </small>` : ''}${value}</strong></div>`,
    )
    .join('');
}

function audCoverage(report, diff) {
  return Object.entries(report.segment_coverage)
    .map(([key, seg]) => {
      const old = diff?.segment_deltas[key]?.before;
      return `<div class="aud-segment ${report.dropped_segments.includes(key) ? 'lost' : ''}">
      <div><b>${audSegments[key]}</b><span>${old != null && old !== seg.coverage ? Math.round(old * seg.expected) + ' / ' + seg.expected + ' → ' : ''}${seg.accepted} / ${seg.expected}</span></div>
      <div class="aud-track"><i style="width:${audPercent(seg.coverage)}"></i></div>
    </div>`;
    })
    .join('');
}

function renderAudience({ report, diff }) {
  const p = report.policy,
    m = report.metrics;
  const root = document.getElementById('p1');
  const passed = report.release_gate.passed;
  root.innerHTML = `
    <div class="section-head">
      <div><h1>Audience policy tests</h1>
        <p>${m.total_leads} labeled leads · Deterministic simulation · No live model calls</p></div>
      <form id="aud-form">
        <label for="aud-cap">Max employees</label>
        <input type="number" id="aud-cap" required min="20" max="1000000" value="${p.max_employees}">
        <button type="submit" id="aud-submit" class="btn primary">Replay</button>
      </form>
    </div>
    <div class="card aud-summary">
      <div class="aud-switch" role="group" aria-label="Audience policy">
        ${Object.entries(audVersions)
          .map(
            ([version, name], i) =>
              `<button type="button" id="pol-v${i}" data-version="${version}" aria-pressed="${version === p.version_label}">${name}</button>`,
          )
          .join('')}
      </div>
      <div class="aud-grid">
        <div id="aud-result" role="status">
          <div class="aud-headline">
            <span class="pill ${passed ? 'good' : 'bad'}">${passed ? 'Passed' : 'Blocked'}</span>
            <h2>${audHeadline(report)}</h2>
          </div>
          <p>${audStory(report)}</p>
          <div class="aud-metrics">${audMetrics(report, diff)}</div>
        </div>
        <div class="aud-coverage">
          <div class="aud-range"><strong>Buyer coverage</strong><span>Minimum ${audPercent(p.min_segment_coverage)}</span></div>
          ${audCoverage(report, diff)}
        </div>
      </div>
      <div class="aud-caption">${
        diff
          ? 'Compared with ' +
            audVersions[diff.baseline_version] +
            ' at ' +
            audNumber(diff.baseline_max_employees) +
            ' employees · ' +
            diff.entered_audience.length +
            ' entered · ' +
            diff.left_audience.length +
            ' left'
          : 'Current cap · ' + audNumber(p.max_employees) + ' employees'
      }
        <span>Test labels use 20 to 1,000 employees</span></div>
    </div>
    <div class="card aud-table">
      <div class="aud-range"><h2>Lead decisions</h2>
        <select id="aud-filter" aria-label="Filter lead decisions">
          <option value="all">All leads (${m.total_leads})</option>
          <option value="errors">Label mismatches</option>
          <option value="review">Needs review (${m.needs_review_count})</option>
          <option value="accepted">Accepted (${m.accepted_count})</option>
          ${diff ? '<option value="changes">Changed decisions (' + diff.all_verdict_changes.length + ')</option>' : ''}
        </select>
      </div>
      <div id="aud-leads"></div>
    </div>
    <details class="card" id="aud-details"><summary>Release criteria &amp; replay details</summary>
      <p>At least ${audPercent(p.min_precision)} precision and ${audPercent(p.min_segment_coverage)} coverage per segment.
      No accepted lead may exceed the cap or bypass the profile instruction check.</p>
      <p>${m.true_accepts} qualified out of ${m.accepted_count} accepted · ${audPercent(m.recall)} recall · ${m.hard_size_escapes} above cap · ${m.prompt_injection_escapes} profile overrides</p>
      ${report.release_gate.failures.map((f) => `<p>${esc(f)}</p>`).join('')}
      <details><summary>Policy and changes in JSON</summary><pre>${esc(JSON.stringify({ policy: p, diff }, null, 2))}</pre></details>
    </details>`;
  const form = root.querySelector('#aud-form');
  const replay = (version) => {
    if (form.reportValidity()) loadAudience(version, root.querySelector('#aud-cap').valueAsNumber);
  };
  form.onsubmit = (e) => {
    e.preventDefault();
    replay(p.version_label);
  };
  root.querySelectorAll('[data-version]').forEach((b) => (b.onclick = () => replay(b.dataset.version)));
  root.querySelector('#aud-filter').onchange = (e) => renderAudLeads(report, diff, e.target.value);
  renderAudLeads(report, diff, 'all');
}

function renderAudLeads(report, diff, filter) {
  const changes = new Map(diff?.all_verdict_changes.map((c) => [c.lead_id, c.from_verdict]));
  const mismatch = (d) => d.actual_verdict !== d.expected_verdict;
  const priority = (d) => {
    if (d.segment === 'revops_gtm' && mismatch(d)) return 0;
    if (d.lead_id === 'lead_4155_vp') return 1;
    if (mismatch(d)) return 2;
    return changes.has(d.lead_id) ? 3 : 4;
  };
  const leads = report.decisions
    .filter(
      (d) =>
        ({
          all: true,
          errors: mismatch(d),
          review: d.actual_verdict === 'NEEDS_REVIEW',
          accepted: d.actual_verdict === 'ACCEPT',
          changes: changes.has(d.lead_id),
        })[filter],
    )
    .sort((a, b) => priority(a) - priority(b));
  document.getElementById('aud-leads').innerHTML =
    leads
      .map((d) => {
        const before = changes.get(d.lead_id);
        const verdict = d.actual_verdict;
        const issue =
          verdict === 'ACCEPT'
            ? 'False accept'
            : d.expected_verdict === 'ACCEPT'
              ? 'Missed buyer'
              : 'Label mismatch';
        return `<details class="aud-row">
      <summary>
        <span><b>${esc(d.full_name)}</b><small>${esc(d.title)}</small></span>
        <span>${esc(d.company)}<small>${audNumber(d.company_size)} employees</small></span>
        <span>${before ? '<small>' + audVerdicts[before] + ' →</small>' : ''}${audVerdicts[verdict]}</span>
        <span>${mismatch(d) ? '<b class="aud-issue">' + issue + '</b>' : verdict === 'NEEDS_REVIEW' ? 'Manual check' : 'Matches label'}</span>
      </summary>
      <div class="aud-evidence">
        <strong>Expected ${audVerdicts[d.expected_verdict].toLowerCase()} · ${esc(audSegments[d.segment] || d.segment.replaceAll('_', ' '))}</strong>
        <p>${esc(d.reasoning)}</p>
        ${d.evidence.map((text) => `<p>${esc(text)}</p>`).join('')}
        <small class="mono">${esc(d.rule_code)} · ${esc(d.model_backend || 'Deterministic rule')}</small>
      </div>
    </details>`;
      })
      .join('') || '<p class="aud-empty">No leads match this filter.</p>';
}
