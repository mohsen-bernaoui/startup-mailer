/* Startup Mailer UI.
 *
 * Vanilla JS on purpose: this is a handful of forms, a table and an SSE stream,
 * and a framework would mean a Node build stage inside an otherwise pure-Python
 * image for no benefit.
 *
 * State lives in `state` below. Individual picks are kept in a Set so a
 * selection survives paging and filter changes - which is the whole point of
 * being able to hand-pick specific addresses.
 */

const state = {
  view: 'dashboard',
  campaignId: null,
  page: 1,
  perPage: 100,
  picks: new Set(),
  filters: {},
  sources: [],
  stream: null,
};

const $ = (id) => document.getElementById(id);
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(document.createElement(tag), props);
  kids.flat().forEach((k) => node.append(k?.nodeType ? k : document.createTextNode(String(k))));
  return node;
};

function toast(message, kind = 'ok', ms = 5000) {
  const node = el('div', { className: kind }, message);
  $('toast').append(node);
  setTimeout(() => node.remove(), ms);
}

async function api(path, options = {}) {
  const response = await fetch(`/api${path}`, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  const text = await response.text();
  const data = text ? JSON.parse(text) : {};
  if (!response.ok) throw new Error(data.detail || `${response.status} ${response.statusText}`);
  return data;
}

/* ---------------------------------------------------------------- routing */

document.querySelectorAll('nav button').forEach((button) => {
  button.onclick = () => show(button.dataset.view);
});

function show(view) {
  state.view = view;
  document.querySelectorAll('nav button').forEach((b) =>
    b.classList.toggle('active', b.dataset.view === view));
  document.querySelectorAll('main section').forEach((s) =>
    s.classList.toggle('active', s.id === view));
  const loaders = {
    dashboard: loadDashboard,
    recipients: loadRecipients,
    campaign: loadCampaigns,
    suspects: loadSuspects,
    stats: loadStats,
    settings: loadSettings,
  };
  guard(loaders[view])();
}

/* Every handler goes through this. Most of them used to call the API bare, so a
 * failure became an unhandled promise rejection: the button appeared to do
 * nothing at all and no error was ever shown. */
function guard(fn) {
  return async (...args) => {
    if (!fn) return undefined;
    try {
      return await fn(...args);
    } catch (error) {
      toast(error.message || String(error), 'bad', 10000);
      return undefined;
    }
  };
}

function onClick(id, fn) {
  const node = $(id);
  if (node) node.onclick = guard(fn);
}

/* -------------------------------------------------------------- dashboard */

async function loadDashboard() {
  const data = await api('/dashboard');
  const today = data.today;

  $('dash-stats').replaceChildren(
    stat(today.sent, 'sent today'),
    stat(today.allowed ? 'open' : 'closed', 'daily allowance', today.reason),
    stat(data.window.open ? 'open' : 'closed', 'send window', data.window.reason),
    stat(today.warmup_day === null ? 'off' : `day ${today.warmup_day + 1}`, 'warm-up'),
    stat(data.worker.running ? 'running' : 'stopped', 'worker', data.worker.last_error),
  );

  const campaign = data.active_campaign;
  $('dash-campaign').replaceChildren(
    campaign
      ? el('div', {},
          el('strong', {}, `#${campaign.id} ${campaign.name}`),
          campaign.dry_run ? el('span', { className: 'tag warn' }, ' dry run') : '',
          el('div', { className: 'note' },
            `${campaign.progress.sent} sent · ${campaign.progress.pending} pending · ` +
            `${campaign.progress.failed} failed · ${campaign.progress.skipped} skipped`))
      : el('span', { className: 'note' }, 'Nothing running.'),
  );

  $('event-log').replaceChildren(...data.events.map((e) =>
    el('div', { className: e.level === 'critical' ? 'bad' : e.level === 'high' ? 'warn' : '' },
       `${(e.ts || '').replace('T', ' ').slice(0, 19)}  ${e.message}`)));

  connectStream();
}

function stat(value, key, hint = '') {
  return el('div', { className: 'stat' },
    el('div', { className: 'n' }, value),
    el('div', { className: 'k' }, key),
    hint ? el('div', { className: 'note' }, hint) : '');
}

function connectStream() {
  if (state.stream) return;
  // Campaign 0 means "every campaign".  The server used to compare this against
  // each event's real campaign id, so the live log matched nothing at all.
  const source = new EventSource('/api/campaigns/0/stream');
  state.stream = source;
  const log = $('live-log');
  const append = (text, cls = '') => {
    if (log.firstChild?.classList?.contains('note')) log.replaceChildren();
    log.prepend(el('div', { className: cls }, `${new Date().toLocaleTimeString()}  ${text}`));
    while (log.childElementCount > 200) log.lastChild.remove();
  };
  ['sent', 'failed', 'skipped', 'retry', 'preview', 'followup', 'campaign.finished']
    .forEach((name) => source.addEventListener(name, (event) => {
      const d = JSON.parse(event.data);
      const cls = name === 'failed' ? 'bad' : name === 'sent' ? 'ok' : '';
      append(`${name}: ${d.email || d.campaign_id || ''} ${d.reason || d.file || ''}`, cls);
    }));
  source.onerror = () => { source.close(); state.stream = null; setTimeout(connectStream, 5000); };
}

/* ------------------------------------------------------------- recipients */

async function loadSources() {
  const data = await api('/sources');
  state.sources = data.sources;
  const select = $('f-source');
  select.replaceChildren(el('option', { value: '' }, 'All files'));
  data.sources.forEach((s) => select.append(
    el('option', { value: s.filename },
       `${s.filename}  (${s.available} available, ${s.suspect} suspect)`)));
}

function currentFilters() {
  return {
    source: $('f-source').value || undefined,
    quality: $('f-quality').value || undefined,
    status: $('f-status').value || undefined,
    domain: $('f-domain').value || undefined,
    local_part: $('f-local').value || undefined,
    q: $('f-q').value || undefined,
  };
}

async function loadRecipients() {
  if (!state.sources.length) await loadSources();
  const filters = currentFilters();
  state.filters = filters;
  const params = new URLSearchParams({ page: state.page, per_page: state.perPage });
  Object.entries(filters).forEach(([k, v]) => { if (v) params.append(k, v); });

  const data = await api(`/recipients?${params}`);
  $('rec-total').textContent = `${data.total} matching`;
  $('rec-page').textContent = `page ${data.page} of ${data.pages}`;

  $('rec-body').replaceChildren(...data.recipients.map((r) => {
    const box = el('input', { type: 'checkbox', checked: state.picks.has(r.email) });
    box.disabled = !r.selectable;
    box.onchange = () => {
      box.checked ? state.picks.add(r.email) : state.picks.delete(r.email);
      renderSelection();
    };
    return el('tr', { className: r.selectable ? '' : 'unselectable' },
      el('td', {}, box),
      el('td', { className: 'mono' }, r.email),
      el('td', { className: 'mono' }, r.domain),
      el('td', {}, el('span', { className: `tag ${r.quality}` }, r.quality)),
      el('td', {}, el('span', { className: `tag ${r.status}` }, r.status)),
      el('td', { className: 'note' }, r.source));
  }));
  renderSelection();
}

function renderSelection() {
  $('sel-count').textContent = state.picks.size
    ? `${state.picks.size} address(es) picked by hand`
    : 'Nothing picked. Use the checkboxes, or add a whole file or filter.';
  $('active-campaign-hint').textContent = state.campaignId
    ? `Adding to campaign #${state.campaignId}.`
    : 'No campaign selected — create one in the Campaign tab first.';
}

onClick('f-apply', () => { state.page = 1; return loadRecipients(); });
onClick('rec-prev', () => { if (state.page > 1) { state.page--; return loadRecipients(); } });
onClick('rec-next', () => { state.page++; return loadRecipients(); });
onClick('sel-clear', () => { state.picks.clear(); return loadRecipients(); });
onClick('sel-all-page', () => {
  document.querySelectorAll('#rec-body input[type=checkbox]:not(:disabled)').forEach((box) => {
    box.checked = true;
    box.dispatchEvent(new Event('change'));
  });
});

function requireCampaign() {
  if (!state.campaignId) { toast('Create or select a campaign first', 'warn'); return false; }
  return true;
}

onClick('add-picks', async () => {
  if (!requireCampaign()) return;
  if (!state.picks.size) return toast('No addresses picked', 'warn');
  for (const email of state.picks) {
    await api(`/campaigns/${state.campaignId}/selection`, {
      method: 'POST', body: { mode: 'include_one', email },
    });
  }
  toast(`Added ${state.picks.size} hand-picked address(es)`);
  state.picks.clear();
  loadRecipients();
});

onClick('add-filter', async () => {
  if (!requireCampaign()) return;
  const f = state.filters;
  const result = await api(`/campaigns/${state.campaignId}/selection`, {
    method: 'POST',
    body: {
      mode: 'include_filter',
      filters: {
        source: f.source || null,
        quality: f.quality ? [f.quality] : [],
        domain: f.domain || null,
        local_part: f.local_part || null,
        search: f.q || null,
        exclude_contacted: true,
      },
    },
  });
  toast(`Filter added — selection is now ${result.selected} recipients`);
});

onClick('add-source', async () => {
  if (!requireCampaign()) return;
  const source = $('f-source').value;
  if (!source) return toast('Choose a source file first', 'warn');
  const result = await api(`/campaigns/${state.campaignId}/selection`, {
    method: 'POST', body: { mode: 'include_source', source },
  });
  toast(`Whole file added — selection is now ${result.selected} recipients`);
});

/* --------------------------------------------------------------- campaign */

async function loadCampaigns() {
  const [campaigns, templates] = await Promise.all([api('/campaigns'), api('/templates')]);

  const select = $('c-select');
  select.replaceChildren(el('option', { value: '' }, '— select a campaign —'));
  campaigns.campaigns.forEach((c) => select.append(
    el('option', { value: c.id }, `#${c.id} ${c.name} (${c.state})`)));
  if (state.campaignId) select.value = String(state.campaignId);

  const templateSelect = $('c-template');
  templateSelect.replaceChildren();
  templates.templates.filter((t) => t.step === 0).forEach((t) =>
    templateSelect.append(el('option', { value: t.id }, `${t.name} — ${t.kind}`)));

  if (state.campaignId) await loadCampaignDetail();
}

async function loadCampaignDetail() {
  if (!state.campaignId) return;
  const c = await api(`/campaigns/${state.campaignId}`);

  $('c-steps').replaceChildren(
    step('selection', c.selections.length > 0),
    step('send list built', c.queue_fresh),
    step('preview', c.previewed),
    step('schedule', !!c.schedule),
    c.ab_test ? step('A/B on', true) : '',
    step(`state: ${c.state}`, ['running', 'queued', 'done'].includes(c.state)),
  );

  $('c-selection').replaceChildren(
    c.selections.length
      ? el('div', {}, ...c.selections.map((s) =>
          el('div', { className: 'mono' },
             `${s.mode}  ${JSON.stringify(s.payload)}`)))
      : el('span', { className: 'note' }, 'No selection yet.'),
    el('div', { className: 'note', style: 'margin-top:8px' },
       `Queue: ${c.progress.pending} pending · ${c.progress.sent} sent · ` +
       `${c.progress.failed} failed · ${c.progress.skipped} skipped`),
  );

  if (c.template_id) $('c-template').value = String(c.template_id);
  if (c.schedule) {
    $('s-quota').value = c.schedule.daily_quota;
    $('s-start').value = c.schedule.window_start;
    $('s-end').value = c.schedule.window_end;
    $('s-days').value = c.schedule.weekdays;
    $('s-delay').value = c.schedule.delay_seconds;
    $('s-batch').value = c.schedule.batch_size;
    $('s-pause').value = c.schedule.batch_pause_minutes;
    $('s-domain').value = c.schedule.per_domain_cap;
  }
}

const step = (label, done) => el('span', { className: done ? 'done' : '' }, label);

$('c-select').onchange = guard(async (e) => {
  state.campaignId = e.target.value ? Number(e.target.value) : null;
  renderSelection();
  return loadCampaignDetail();
});

onClick('c-create', async () => {
  const name = $('c-name').value.trim();
  if (!name) return toast('Give the campaign a name', 'warn');
  const campaign = await api('/campaigns', {
    method: 'POST',
    body: {
      name,
      template_id: Number($('c-template').value) || null,
      dry_run: $('c-dry').checked,
      ab_test: $('c-ab').checked,
    },
  });
  state.campaignId = campaign.id;
  $('c-name').value = '';
  toast(`Created campaign #${campaign.id}`);
  loadCampaigns();
});

onClick('c-clear-selection', async () => {
  if (!requireCampaign()) return;
  await api(`/campaigns/${state.campaignId}/selection`, { method: 'DELETE' });
  toast('Selection cleared');
  loadCampaignDetail();
});

onClick('c-build-queue', async () => {
  if (!requireCampaign()) return;
  const result = await api(`/campaigns/${state.campaignId}/queue`, { method: 'POST' });
  toast(`Send list built: ${result.queued} queued, ${result.already_contacted} already contacted, ` +
        `${result.suspect_skipped} suspect skipped, ${result.per_domain_trimmed} trimmed per company`);
  loadCampaignDetail();
});

onClick('c-preview', async () => {
  if (!requireCampaign()) return;
  try {
    const result = await api(`/campaigns/${state.campaignId}/preview`, {
      method: 'POST', body: { template_id: Number($('c-template').value) || null },
    });
    $('c-preview-out').replaceChildren(
      result.attachment_warning
        ? el('p', { className: 'bad' }, result.attachment_warning)
        : el('p', { className: 'ok note' }, `CV attached: ${result.attachment}`),
      ...result.samples.map((s) => el('div', {},
        el('p', { className: 'note mono' }, `To: ${s.to}   Subject: ${s.subject}`),
        el('pre', {}, s.body))),
    );
    toast('Preview written to data/preview/');
    loadCampaignDetail();
  } catch (error) { toast(error.message, 'bad', 9000); }
});

onClick('s-apply', async () => {
  if (!requireCampaign()) return;
  try {
    const result = await api(`/campaigns/${state.campaignId}/schedule`, {
      method: 'POST',
      body: {
        daily_quota: Number($('s-quota').value),
        window_start: $('s-start').value,
        window_end: $('s-end').value,
        weekdays: $('s-days').value,
        delay_seconds: Number($('s-delay').value),
        batch_size: Number($('s-batch').value),
        batch_pause_minutes: Number($('s-pause').value),
        per_domain_cap: Number($('s-domain').value),
        start_date: $('s-date').value || null,
      },
    });
    const plan = result.plan;
    $('s-plan').replaceChildren(
      el('p', {}, el('strong', {}, plan.summary)),
      el('p', { className: 'note' },
         `${plan.days_needed} sending day(s) · needs ${plan.minutes_needed} min/day ` +
         `inside a ${plan.window_minutes} min window`),
      ...plan.warnings.map((w) => el('p', { className: 'warn' }, `! ${w}`)),
    );
  } catch (error) {
    $('s-plan').replaceChildren(el('p', { className: 'bad' }, error.message));
  }
});

onClick('q-show', async () => {
  if (!requireCampaign()) return;
  const result = await api(`/campaigns/${state.campaignId}/queue`);
  const box = $('q-out');
  box.style.display = 'block';
  box.replaceChildren(el('table', {},
    el('thead', {}, el('tr', {},
      el('th', {}, '#'), el('th', {}, 'Email'), el('th', {}, 'Quality'), el('th', {}, 'State'))),
    el('tbody', {}, ...result.queue.map((q) => el('tr', {},
      el('td', {}, q.position + 1),
      el('td', { className: 'mono' }, q.email),
      el('td', {}, el('span', { className: `tag ${q.quality}` }, q.quality)),
      el('td', { className: 'note' }, q.state))))));
});

onClick('a-check', async () => {
  if (!requireCampaign()) return;
  const check = await api(`/campaigns/${state.campaignId}/approval`);
  $('a-out').replaceChildren(
    el('p', {}, check.ok
      ? el('span', { className: 'ok' }, `Ready — ${check.total} recipients. ${check.confirmation_hint}`)
      : el('span', { className: 'bad' }, 'Not ready:')),
    ...check.problems.map((p) => el('p', { className: 'bad' }, `x ${p}`)),
    ...check.warnings.map((w) => el('p', { className: 'warn' }, `! ${w}`)),
  );
});

onClick('a-approve', async () => {
  if (!requireCampaign()) return;
  try {
    const result = await api(`/campaigns/${state.campaignId}/approve`, {
      method: 'POST', body: { confirmation: $('a-confirm').value },
    });
    toast(`Approved — ${result.total} recipients queued`);
    loadCampaignDetail();
  } catch (error) { toast(error.message, 'bad', 12000); }
});

for (const [id, action] of [['c-pause', 'pause'], ['c-resume', 'resume'], ['c-stop', 'stop']]) {
  onClick(id, async () => {
    if (!requireCampaign()) return;
    const result = await api(`/campaigns/${state.campaignId}/${action}`, { method: 'POST' });
    toast(`Campaign is now ${result.state}`);
    await loadCampaignDetail();
  });
}

onClick('kill', async () => {
  if (!confirm('Stop every campaign immediately?')) return;
  const result = await api('/kill', { method: 'POST', body: { reason: 'stopped from the UI' } });
  toast(`Stopped ${result.stopped} campaign(s)`, 'warn');
  loadDashboard();
});

/* ----------------------------------------------------------------- triage */

let suspectPage = 1;

async function loadSuspects() {
  const data = await api(`/recipients/suspects?page=${suspectPage}&per_page=100`);
  $('sus-page').textContent = `page ${suspectPage} · ${data.total} to review`;
  $('sus-body').replaceChildren(...data.recipients.map((r) => {
    const fixed = el('input', { value: r.email, className: 'mono', style: 'width:100%' });
    return el('tr', {},
      el('td', { className: 'mono note' }, r.raw || '—'),
      el('td', {}, fixed),
      el('td', { className: 'note' }, r.suspect_reason || r.repair_rule || '—'),
      el('td', { className: 'note' }, r.source),
      el('td', {},
        el('button', { onclick: () => decide(r.id, 'approve') }, 'Keep'),
        ' ',
        el('button', { onclick: () => decide(r.id, 'fix', fixed.value) }, 'Save fix'),
        ' ',
        el('button', { className: 'danger', onclick: () => decide(r.id, 'reject') }, 'Drop')));
  }));
}

async function decide(id, decision, corrected = '') {
  try {
    await api(`/recipients/${id}/triage`, {
      method: 'POST', body: { decision, corrected_email: corrected },
    });
    toast(`Marked ${decision}`);
    loadSuspects();
  } catch (error) { toast(error.message, 'bad'); }
}

onClick('sus-prev', () => { if (suspectPage > 1) { suspectPage--; return loadSuspects(); } });
onClick('sus-next', () => { suspectPage++; return loadSuspects(); });

/* ------------------------------------------------------------------ stats */

async function loadStats() {
  const data = await api('/stats');
  $('st-totals').replaceChildren(
    stat(data.sent_total, 'sent'),
    stat(data.replied, 'replies'),
    stat(`${(data.reply_rate * 100).toFixed(1)}%`, 'reply rate'),
    stat(data.bounced, 'bounced'),
    stat(`${(data.bounce_rate * 100).toFixed(1)}%`, 'bounce rate'),
  );

  // Which pitch actually works. Without this the variant column was decoration.
  $('st-templates').replaceChildren(
    (data.by_template || []).length
      ? el('table', {},
          el('thead', {}, el('tr', {},
            el('th', {}, 'Template'), el('th', {}, 'Variant'),
            el('th', {}, 'Sent'), el('th', {}, 'Replies'), el('th', {}, 'Reply rate'))),
          el('tbody', {}, ...data.by_template.map((t) => el('tr', {},
            el('td', { className: 'note' }, t.template),
            el('td', {}, el('span', { className: 'tag' }, t.variant)),
            el('td', {}, t.sent),
            el('td', {}, t.replied),
            el('td', {}, `${(t.reply_rate * 100).toFixed(1)}%`)))))
      : el('p', { className: 'note' },
           'Nothing sent yet. Enable A/B on a campaign to compare two variants.'),
  );

  const max = Math.max(1, ...data.by_day.map((d) => d.count));
  $('st-days').replaceChildren(...data.by_day.map((d) => el('div', { className: 'mono' },
    `${d.day}  ${'█'.repeat(Math.round((d.count / max) * 40))} ${d.count}`)));

  $('st-sources').replaceChildren(el('table', {},
    el('thead', {}, el('tr', {}, el('th', {}, 'Source'), el('th', {}, 'Sent'))),
    el('tbody', {}, ...data.by_source.map((s) => el('tr', {},
      el('td', { className: 'note' }, s.source), el('td', {}, s.sent))))));
}

/* --------------------------------------------------------------- settings */

async function loadSettings() {
  const [health, suppression] = await Promise.all([api('/health'), api('/suppression')]);
  const ready = health.send_readiness;
  $('set-ready').replaceChildren(
    ready.ready
      ? el('p', { className: 'ok' }, 'Ready to send.')
      : el('p', { className: 'bad' }, 'Cannot send yet:'),
    ...ready.problems.map((p) => el('p', { className: 'bad' }, `x ${p}`)),
    el('p', { className: 'note' },
       `Notifications: ${health.notifications.backend} · timezone ${health.timezone}`),
  );
  $('set-suppression').value = suppression.content;
}

onClick('set-smtp', async () => {
  const result = await api('/smtp/verify', { method: 'POST' });
  toast(result.ok ? 'Gmail login works' : result.detail, result.ok ? 'ok' : 'bad', 12000);
});

onClick('set-notify', async () => {
  const result = await api('/notify/test', { method: 'POST' });
  toast(result.delivered ? 'Sent — check your phone' : result.hint,
        result.delivered ? 'ok' : 'bad', 12000);
});

onClick('set-extract', async () => {
  await api('/sources/extract', { method: 'POST' });
  toast('Extraction started — this takes about a minute', 'warn', 8000);
});

onClick('set-save-suppression', async () => {
  const result = await api('/suppression', {
    method: 'PUT', body: { content: $('set-suppression').value },
  });
  toast(`Saved ${result.entries} entries`);
});

/* ------------------------------------------------------------------- boot */

async function pollHealth() {
  try {
    const health = await api('/health');
    const ok = health.status === 'ok';
    $('health').textContent = ok ? 'healthy' : 'degraded';
    $('health').className = ok ? 'ok note' : 'bad note';
  } catch {
    $('health').textContent = 'unreachable';
    $('health').className = 'bad note';
  }
}

pollHealth();
setInterval(pollHealth, 20000);
setInterval(() => { if (state.view === 'dashboard') loadDashboard(); }, 15000);
show('dashboard');
