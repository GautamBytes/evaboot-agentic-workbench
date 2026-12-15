function esc(s) {
  return String(s ?? '').replace(
    /[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
  );
}
const alertBar = document.querySelector('#error');
function showError(error) {
  alertBar.textContent = error.message || 'Could not load this run. Please retry.';
  alertBar.hidden = false;
}
async function api(path, body) {
  alertBar.hidden = true;
  try {
    const res = await fetch(
      path,
      body
        ? {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
          }
        : undefined,
    );
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Request failed');
    return data;
  } catch (error) {
    showError(error);
    throw error;
  }
}
if (new URLSearchParams(location.search).get('camera') === '1') {
  document.body.classList.add('recording');
}
const tabs = document.querySelectorAll('nav [data-tab]');
function switchTab(id) {
  for (const tab of tabs) {
    const active = tab.dataset.tab === id;
    if (active) tab.setAttribute('aria-current', 'page');
    else tab.removeAttribute('aria-current');
    document.getElementById(tab.dataset.tab).hidden = !active;
  }
  window.scrollTo(0, 0);
}
for (const tab of tabs)
  tab.onclick = async () => {
    const id = tab.dataset.tab;
    alertBar.hidden = true;
    switchTab(id);
    history.replaceState(null, '', '#' + id);
    if (id === 'p1' && !audData) await loadAudience();
    if (id === 'p4') await loadTraces();
    if (id === 'p2') await exportAction('status');
    if (id === 'p3' && !document.querySelector('#p3').children.length)
      renderOutreach(await api('/api/outreach', { action: 'status' }));
  };
document.querySelector('#run-all').onclick = async function () {
  this.disabled = true;
  this.textContent = 'Running checks…';
  try {
    const run = await api('/api/run-complete-demo', {});
    await loadTraces(run.trace_id);
    switchTab('p4');
    history.replaceState(null, '', '#p4');
  } finally {
    this.disabled = false;
    this.innerHTML = '<span aria-hidden="true">▷</span> Run all checks';
  }
};
async function init() {
  const info = await api('/api/status');
  document.querySelector('#engine').textContent = info.model_backend.includes('ollama')
    ? 'Rules for scoring · Ollama drafts with local fallback'
    : 'Deterministic simulation';
  const hash = location.hash.slice(1);
  if (['p2', 'p3', 'p4'].includes(hash)) document.querySelector('[data-tab="' + hash + '"]').click();
  else await loadAudience('v0_naive_prompt_only');
}
init().catch(showError);
