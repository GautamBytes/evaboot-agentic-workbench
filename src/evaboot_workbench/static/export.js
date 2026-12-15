let reviewedJob;
let exporting = false;
async function exportAction(action) {
  if (exporting) return;
  const panel = document.getElementById('p2');
  if (action === 'reset' && !confirm('Clear this demo’s export history and simulated charges?')) return;
  exporting = true;
  panel.querySelectorAll('button').forEach((b) => (b.disabled = true));
  const body = { action };
  if (!['plan', 'status'].includes(action) && reviewedJob) {
    body.job_id = reviewedJob.job_id;
    body.plan_hash = reviewedJob.plan_hash;
  }
  try {
    const response = await api('/api/export', body);
    renderExport(response, action);
  } catch (error) {
    if (action !== 'status') {
      renderExport(await api('/api/export', { action: 'status' }), 'status');
      showError(error);
    }
  } finally {
    exporting = false;
    panel.querySelectorAll('button').forEach((b) => (b.disabled = false));
  }
}

function renderExport({ job, jobs, provider_ledger: ledger, event_message }, action) {
  const retried =
    action === 'resume' && reviewedJob?.status === 'COMPLETED' && reviewedJob.job_id === job?.job_id;
  reviewedJob = job;
  const status = job?.status || 'EMPTY';
  const done = status === 'COMPLETED',
    cached = job?.fresh_count === 0;
  const states = {
    EMPTY: [
      0,
      'Review your search',
      'Check for repeat leads before spending credits.',
      'plan',
      'Create plan',
    ],
    DRAFT_PLAN: [
      1,
      'Review the cost',
      'Approval locks this exact list and its credit estimate.',
      'approve',
      'Approve plan',
    ],
    APPROVED: [
      2,
      'Ready to export',
      cached ? 'All leads are already available locally.' : 'Run normally or test a dropped connection.',
      'resume',
      cached ? 'Use saved leads' : 'Run export',
    ],
    PROVIDER_ACCEPTED: [
      3,
      'Connection interrupted',
      'The provider accepted the job. Resume it without creating a second list.',
      'resume',
      'Resume export',
    ],
    SUBMITTING: [
      3,
      'Awaiting confirmation',
      'Check the existing request before continuing.',
      'resume',
      'Resume export',
    ],
    NEEDS_RECONCILIATION: [
      3,
      'Confirmation missing',
      'Check the original request with the provider before trying again.',
      'reconcile',
      'Restore and reconcile',
    ],
    COMPLETED: [
      4,
      cached ? 'Reused saved leads' : retried ? 'Retry verified' : 'Export complete',
      cached
        ? 'No additional provider request was needed.'
        : 'The provider confirmed this job. Retrying checks the same request.',
      'resume',
      'Verify retry',
    ],
  };
  const [stage, title, reason, next, button] = states[status] || states.EMPTY;
  const root = document.getElementById('p2');
  const btn = (a, text, primary = false) =>
    `<button class="btn ${primary ? 'primary' : ''}" data-action="${a}">${text}</button>`;
  const count = job?.independent_export_would_charge || 0;
  const steps = ['Check overlap', 'Approval', 'Submit', 'Confirm', 'Complete'];
  const leads = job ? [...job.reusable_leads, ...job.fresh_leads] : [];
  root.innerHTML = `<div class="section-head"><div><h1>Review & resume exports</h1><p>Compare this search with previous exports before enriching new leads.</p></div>
    <div class="row">${done ? btn('plan', 'New plan') : ''}${btn(next, button, true)}</div></div>
    <div class="xsteps card">${steps.map((s, i) => `<div class="${done || i < stage ? 'done' : i === stage ? 'now' : ''}"><i>${done || i < stage ? '✓' : i + 1}</i>${s}</div>`).join('')}</div>
    <div class="xgrid"><div class="card xpanel">
      <div class="eyebrow">${count ? count + ' leads · ' : ''}Search overlap</div>
      <h2>${esc(job?.search_name || 'EU Mid-Market Sales + RevOps Q1 Refresh')}</h2>
      ${
        job
          ? `<div class="xsplit" aria-hidden="true">${leads.map((l, i) => `<span class="${l.reused_from_export ? 'free' : ''}" style="animation-delay:${i * 25}ms"></span>`).join('')}</div>
      <div class="row"><span class="pill good">${job.reusable_count} reusable</span><span class="pill violet">${job.fresh_count} new</span></div>
      <div class="xstats"><div><b>${count}</b>Without reuse</div><div><b>${job.estimated_credits}</b>Estimated credits</div><div><b style="color:var(--green)">${job.credits_saved_by_reuse}</b>Credits saved</div></div>`
          : '<p class="muted">The previous search covered EU sales leaders. This quarter’s search adds revenue operations.</p><br><div class="xnote">Create a plan to see which leads are already available.</div>'
      }
    </div>
    <div class="card xpanel"><div class="row"><span class="eyebrow">Simulated provider</span><span class="pill ${done ? 'good' : stage === 3 ? 'warn' : 'violet'}">${done ? 'Confirmed' : stage === 3 ? 'Paused' : 'Sandbox'}</span></div>
      <h2 role="status">${title}</h2><p class="muted">${reason}</p>
      <div class="xstats"><div><b>${ledger.list_count}</b>Lists created</div><div><b>${ledger.charge_count}</b>Charge events</div><div><b>${ledger.total_recorded_charges}</b>Credits recorded</div></div>
      ${
        stage === 2 && !cached
          ? `<div class="row">${btn('crash_after_ack', 'Interrupt after acceptance')}${btn('ambiguous', 'Lose confirmation')}</div>`
          : `<div class="xnote ${stage === 3 ? 'warn' : ''}">${done ? 'This plan · ' + job.recorded_charges + ' credits recorded' : stage === 3 ? 'Recovery uses the same request ID.' : stage === 1 ? 'No charge until you approve and run the plan.' : cached ? 'No new credits required.' : 'Totals reflect all exports in this session.'}</div>`
      }
    </div></div>
    ${
      job
        ? `<details class="card xlist"><summary>Lead breakdown · ${count}</summary>${leads.map((l) => `<div><b>${esc(l.full_name)}</b><span>${esc(l.company)}</span><span class="pill ${l.reused_from_export ? 'good' : 'violet'}">${l.reused_from_export ? 'Reused' : 'New'}</span></div>`).join('')}</details>
    <details class="card xlist"><summary>Plan history & provider ledger</summary>
    ${jobs.map((j) => `<div><span class="mono">${esc(j.job_id)}</span><b>${esc(j.status)}</b><span>${j.recorded_charges ?? 'Pending'} credits</span></div>`).join('')}
    <pre>${esc(JSON.stringify({ event_message, job, ledger }, null, 2))}</pre>${done ? `<div>${btn('reset', 'Reset export demo')}</div>` : ''}</details>`
        : ''
    }`;
  root.querySelectorAll('[data-action]').forEach((b) => (b.onclick = () => exportAction(b.dataset.action)));
}
