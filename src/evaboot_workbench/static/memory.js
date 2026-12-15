const memoryOutcomes = {
  DRAFT_CREATED: ['Drafted', 'good', 'Ready for review'],
  SKIPPED_ALREADY_DRAFTED: ['Repeat', '', 'Already drafted at this company'],
  SKIPPED_OPTED_OUT: ['Opted out', 'bad', 'Opt-out respected'],
  REVIEW_EMPLOYER_CHANGED: ['Changed jobs', 'violet', 'New employer, review required'],
  HELD_RISKY_EMAIL: ['Risky email', 'warn', 'Catch-all address'],
  HELD_UNKNOWN_EMAIL: ['Unverified', 'warn', 'Verification pending'],
  HELD_ACCOUNT_RESERVED: ['Reserved', 'warn', 'A teammate owns this account'],
  HELD_PROMPT_INJECTION: ['Unsafe bio', 'bad', 'Instructions in profile blocked'],
};

function memoryFact(contact, key) {
  const prefix = key + ' = ';
  return contact.evidence.find((line) => line.startsWith(prefix))?.slice(prefix.length);
}

function memoryPreview(contact) {
  const body = contact.draft_body.replace(/\s*\[DRAFT ONLY[^\]]+\]\s*$/, '');
  const fact = memoryFact(contact, 'supplied_fact');
  const pos = fact ? body.indexOf(fact) : -1;
  const text =
    pos < 0
      ? esc(body)
      : esc(body.slice(0, pos)) + '<mark>' + esc(fact) + '</mark>' + esc(body.slice(pos + fact.length));
  return `<article class="mem-mail">
    <div class="mem-wrap"><span class="eyebrow">Draft preview</span><span class="pill">Unsent</span></div>
    <p class="muted">To　${esc(contact.email)}</p>
    <strong>${esc(contact.draft_subject)}</strong>
    <div class="mem-copy">${text}</div>
    ${pos >= 0 ? '<div class="mem-key">Highlighted text comes from a supplied profile fact.</div>' : ''}
  </article>`;
}

function memoryHistory(d, previous) {
  if (d.draft_body) return memoryPreview(d);
  if (previous) {
    const profile = (contact, label) => `<div>
      <span class="eyebrow">${label}</span>
      <strong>${esc(contact.company)}</strong>
      <span>${esc(contact.title)}</span>
      <small class="muted">${esc(contact.email)}</small>
    </div>`;
    const changed = d.decision === 'REVIEW_EMPLOYER_CHANGED';
    return `<div class="mem-history">
      ${profile(previous, 'Previous draft')}
      ${profile(d, 'This batch')}
    </div>
    <p class="mem-explain">${
      changed
        ? 'The same person moved to a new company. The earlier draft stays with the previous employer. A reviewer must check the new role before drafting again.'
        : 'A draft already exists for this contact at the same company. No duplicate was created.'
    }</p>
    <details><summary>Previous draft</summary>${memoryPreview(previous)}</details>`;
  }

  const notices = {
    SKIPPED_OPTED_OUT: [
      'Do not contact',
      memoryFact(d, 'opt_out_evidence'),
      'A valid email never overrides a request to stop outreach.',
    ],
    HELD_ACCOUNT_RESERVED: [
      'Reserved by ' + memoryFact(d, 'reserved_by'),
      memoryFact(d, 'reservation_note'),
      'The account owner is already in touch. No competing draft was created.',
    ],
    HELD_RISKY_EMAIL: [
      'Delivery risk',
      d.email,
      'The domain accepts catch-all mail. Drafting is paused until the address is verified.',
    ],
    HELD_UNKNOWN_EMAIL: [
      'Awaiting verification',
      d.email,
      'The verifier could not confirm this address. Only verified addresses qualify for drafts.',
    ],
    HELD_PROMPT_INJECTION: [
      'Blocked profile text',
      d.evidence
        .filter((line) => line.startsWith('quarantined_span = '))
        .map((line) => line.slice('quarantined_span = '.length))
        .join(' · '),
      'The profile contains instructions. Drafting stopped before this text could influence the message.',
    ],
  };
  const [label, quote, note] = notices[d.decision] || ['No new draft', d.email, d.reason];
  return `<div class="mem-notice"><span class="eyebrow">${esc(label)}</span>
    <strong>${esc(quote)}</strong>
    <p>${esc(note)}</p></div>`;
}

function memoryInspect(d, runs) {
  const [label, tone, title] = memoryOutcomes[d.decision] || [d.decision, '', 'Review decision'];
  const priorId = d.employer_change?.previous_run_id || memoryFact(d, 'previous_run_id');
  const priorRun = priorId && runs.find((r) => r.run_id === priorId);
  const priorAddress =
    d.employer_change?.previous_email || memoryFact(d, 'previous_employer')?.split(' · email=')[1] || d.email;
  const previous = priorRun?.decisions.find((item) => item.email === priorAddress && item.draft_body);
  return `<div class="mem-wrap">
    <div><h2>${esc(d.full_name)}</h2><div class="muted">${esc(d.title)} · ${esc(d.company)}</div></div>
    <span class="pill ${tone}">${esc(label)}</span>
  </div>
  ${d.draft_body ? '' : '<h3>' + title + '</h3>'}
  ${memoryHistory(d, previous)}
  <details>
    <summary>Decision evidence</summary>
    <p>${esc(d.email)} · ${esc(d.email_status)}</p><p>${esc(d.reason)}</p>
    <pre>${esc([d.decision, ...d.evidence].join('\n'))}</pre>
  </details>`;
}

function memorySeed(memory) {
  const opt = memory.contacts_memory.find((c) => c.status === 'opted_out');
  const owner = memory.accounts_memory.find((a) => a.reservation_status === 'reserved');
  return `<div class="mem-start card">
    <div><span class="eyebrow">Before the first batch</span>
      <h2>Who should we skip?</h2>
      <p>Check contact history and account ownership before writing a draft. Run both batches to see what changes when a lead switches jobs.</p>
    </div>
    <div class="mem-seeds">
      ${opt ? `<div><span class="pill bad">Opted out</span><strong>${esc(opt.email)}</strong><span>${esc(opt.evidence)}</span></div>` : ''}
      ${owner ? `<div><span class="pill warn">Reserved</span><strong>${esc(owner.company_domain)}</strong><span>${esc(owner.note)}</span></div>` : ''}
    </div>
  </div>`;
}

function renderOutreach(data, index = data.runs.length - 1) {
  const count = (records, name) => records.length + ' ' + name + (records.length === 1 ? '' : 's');
  const root = document.getElementById('p3');
  const { runs, memory_state: memory } = data;
  const batch = runs[index];
  const next = runs.length === 0 ? 'run1' : runs.length === 1 ? 'run2' : null;
  const runPicker =
    runs.length > 1
      ? `<select aria-label="View batch">${runs
          .map(
            (run, i) =>
              `<option value="${i}" ${i === index ? 'selected' : ''}>Batch ${i + 1} · ${run.summary.total} contacts</option>`,
          )
          .join('')}</select>`
      : '';
  const queue = batch
    ? `<div class="mem-card card">
    <div class="mem-bar mem-wrap" role="status">
      <strong>Batch ${index + 1} · ${batch.summary.total} contacts</strong>
      <span>${batch.summary.drafted} drafted</span><span>${batch.summary.skipped} skipped</span>
      <span>${batch.summary.held} held</span><span>${batch.summary.review_required} for review</span>
      <span class="pill good">${batch.live_sends_executed} sent · ${batch.crm_writes_executed} CRM writes</span>
    </div>
    <div class="mem-grid">
      <div class="mem-list" role="group" aria-label="Contact decisions">
        ${batch.decisions
          .map((d, i) => {
            const [label, tone] = memoryOutcomes[d.decision] || [d.decision, ''];
            return `<button type="button" data-person="${i}" aria-pressed="false">
            <strong>${esc(d.full_name)}</strong>
            <span class="pill ${tone}">${esc(label)}</span>
          </button>`;
          })
          .join('')}
      </div>
      <div class="mem-detail" aria-live="polite"></div>
    </div>
  </div>`
    : memorySeed(memory);
  root.innerHTML = `<div class="section-head">
    <div><h1>Outreach memory</h1><p>Review draft decisions across batches. No emails leave this workspace.</p></div>
    <div class="mem-controls">
      ${runs.length ? '<button class="btn" data-memory="reset">Reset memory</button>' : ''}
      ${runPicker}
      ${next ? `<button class="btn primary" data-memory="${next}">Run ${next === 'run1' ? 'first' : 'second'} batch</button>` : ''}
    </div>
  </div>
  ${queue}
  <details class="mem-storage card">
    <summary>SQLite memory · ${count(memory.contacts_memory, 'contact')} · ${count(memory.accounts_memory, 'account')} · ${count(memory.persisted_drafts, 'saved draft')}</summary>
    ${Object.entries(memory)
      .map(
        ([key, rows]) =>
          `<details><summary>${esc(key)}</summary><pre>${esc(JSON.stringify(rows, null, 2))}</pre></details>`,
      )
      .join('')}
  </details>`;
  const picker = root.querySelector('.mem-controls select');
  if (picker)
    picker.onchange = () => {
      renderOutreach(data, Number(picker.value));
      root.querySelector('.mem-controls select').focus();
    };
  for (const button of root.querySelectorAll('[data-memory]')) {
    button.onclick = async () => {
      if (button.dataset.memory === 'reset' && !confirm('Reset the sample batches and their draft history?')) return;
      const controls = root.querySelectorAll('.mem-controls > *');
      controls.forEach((el) => (el.disabled = true));
      try {
        const result = await api('/api/outreach', { action: button.dataset.memory });
        renderOutreach(result);
      } finally {
        controls.forEach((el) => (el.disabled = false));
      }
    };
  }
  if (!batch) return;
  const buttons = root.querySelectorAll('[data-person]');
  const inspect = (i) => {
    buttons.forEach((el, j) => el.setAttribute('aria-pressed', String(i === j)));
    const detail = root.querySelector('.mem-detail');
    detail.innerHTML = memoryInspect(batch.decisions[i], runs);
    const list = root.querySelector('.mem-list');
    if (list.scrollWidth > list.clientWidth) {
      list.scrollLeft += buttons[i].getBoundingClientRect().left - list.getBoundingClientRect().left - 10;
    }
  };
  buttons.forEach((button, i) => (button.onclick = () => inspect(i)));
  const change = batch.decisions.findIndex((d) => d.decision === 'REVIEW_EMPLOYER_CHANGED');
  if (buttons.length) inspect(Math.max(0, change));
}
