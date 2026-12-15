let traceRequest = 0;
let selectedTrace;
const stageNames = {
  part1_audience_policy_tests: 'Audience policies',
  part2_export_review_and_resume: 'Export recovery',
  part3_memory_backed_outreach_drafts: 'Outreach memory',
  evaboot_sdr_complete_workflow: 'All three workflows',
};
function readable(value) {
  return (
    stageNames[value] ||
    value
      .replaceAll('_', ' ')
      .replaceAll(':', ' · ')
      .replace(/^./, (x) => x.toUpperCase())
  );
}
async function loadTraces(id = selectedTrace) {
  const request = ++traceRequest;
  const data = await api('/api/traces' + (id ? '?id=' + encodeURIComponent(id) : ''));
  if (request !== traceRequest) return;
  const root = document.getElementById('p4'),
    detail = data.latest_detail;
  const title =
    '<div><h1>Execution timeline</h1><p>Each workflow uses its own sample data. Timings come from the local run.</p></div>';
  if (!detail) {
    root.innerHTML = `<div class="section-head">${title}</div><div class="card tpanel">Use Run all checks to record a trace.</div>`;
    return;
  }
  selectedTrace = detail.trace.id;
  if (!data.traces.some(t => t.trace_id === selectedTrace)) {
    data.traces.unshift({ trace_id: selectedTrace, name: detail.trace.name, observation_count: detail.observations.length });
  }
  const events = detail.observations;
  const stages = events.filter((e) => stageNames[e.name]);
  const rows = [];
  function visit(parent, depth) {
    for (const event of events.filter((e) => e.parentObservationId === parent)) {
      rows.push({ event, depth });
      visit(event.id, depth + 1);
    }
  }
  visit(null, 0);
  const max = Math.max(1, ...events.map((e) => e.latencyMs));
  root.innerHTML = `<div class="section-head">${title}
  <select class="tselect" aria-label="Recorded run">${data.traces.map((t) => `<option value="${esc(t.trace_id)}" ${t.trace_id === detail.trace.id ? 'selected' : ''}>${esc(readable(t.name))} · ${t.observation_count} events · ${esc(t.trace_id.slice(-5))}</option>`).join('')}</select></div>
  <div class="row" id="stages">${stages.map((s, i) => `<button class="btn" data-stage="${s.id}">0${i + 1}　${stageNames[s.name]} <span class="stage-time">${s.latencyMs} ms</span></button>`).join('')}</div>
  <div class="tgrid">
    <div class="card tpanel"><div class="row"><span class="eyebrow">Timeline</span><span class="pill violet">${events.length} events</span><span class="muted">Bar length shows relative duration</span></div>
    <input type="search" aria-label="Find event" placeholder="Search by lead, step or outcome">
    <div class="tscroll"></div></div>
    <div class="card tpanel" id="inspect" aria-live="polite"></div>
  </div>
  <details class="card xlist"><summary>Evaluation scores · ${detail.scores.length}</summary>
  ${detail.scores.map((s) => `<div><span class="mono">${esc(s.name)}</span><b>${esc(s.value)}</b><small>${esc(s.comment)}</small></div>`).join('')}</details>`;
  const list = root.querySelector('.tscroll'),
    search = root.querySelector('input');
  root.querySelector('select').onchange = (e) => loadTraces(e.target.value);
  function inspect(event) {
    root
      .querySelectorAll('[data-stage]')
      .forEach((b) => b.classList.toggle('primary', b.dataset.stage === event?.id));
    list
      .querySelectorAll('button')
      .forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.obs === event?.id)));
    const panel = root.querySelector('#inspect');
    if (!event) {
      panel.innerHTML = '<h2>No matching events</h2><p>Try another lead or decision.</p>';
      return;
    }
    const pairs = Object.entries(event.output || {}).filter(([, v]) => typeof v !== 'object');
    panel.innerHTML = `<div class="row"><span class="eyebrow">${esc(event.type)}</span><span class="pill ${event.status === 'OK' ? 'good' : 'warn'}">${esc(event.status)}</span><span class="muted">${event.latencyMs} ms</span></div>
      <h2>${esc(readable(event.name))}</h2>
      ${event.model ? `<p class="muted mono">${esc(event.model)}</p>` : ''}
      ${pairs
        .slice(0, 6)
        .map(
          ([k, v]) =>
            `<div class="tpair"><span>${esc(readable(k))}</span><b>${esc(typeof v === 'boolean' ? (v ? 'Yes' : 'No') : v)}</b></div>`,
        )
        .join('')}
      <details ${pairs.length ? '' : 'open'}><summary>Input and output</summary><pre>${esc(JSON.stringify({ input: event.input, output: event.output }, null, 2))}</pre></details>`;
  }
  function paint(target) {
    const q = search.value.toLowerCase().trim();
    const filtered = rows.filter(
      ({ event: e }) =>
        !q ||
        [readable(e.name), e.name, JSON.stringify(e.input), JSON.stringify(e.output)]
          .join(' ')
          .toLowerCase()
          .includes(q),
    );
    list.innerHTML = filtered
      .map(
        ({ event: e, depth }) =>
          `<button class="tstep" style="padding-left:${12 + depth * 15}px" data-obs="${esc(e.id)}"><span>${esc(readable(e.name))}</span><small>${esc(e.input.policy || e.type)} · ${e.latencyMs} ms</small><i style="width:${Math.max(1, (e.latencyMs / max) * 100)}%"></i></button>`,
      )
      .join('');
    list.querySelectorAll('button').forEach((btn, i) => (btn.onclick = () => inspect(filtered[i].event)));
    inspect(target || filtered[0]?.event);
    list.scrollTop = target
      ? list.querySelector('[aria-pressed=true]').offsetTop - list.firstElementChild.offsetTop
      : 0;
  }
  root.querySelectorAll('[data-stage]').forEach(
    (button, i) =>
      (button.onclick = () => {
        search.value = '';
        paint(stages[i]);
      }),
  );
  search.oninput = () => paint();
  paint();
}
