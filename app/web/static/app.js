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
  templates: [],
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
    templates: loadTemplates,
    suspects: loadSuspects,
    blocklist: loadBlocklist,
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
  const { today, progress, replies, bounces, health, followups } = data;

  // --- outcomes -----------------------------------------------------------
  $('dash-replies').replaceChildren(
    el('div', { className: 'big ok' }, replies.total),
    el('div', { className: 'k' }, `replies · ${pct(replies.rate)} of everything sent`),
    replies.recent.length
      ? el('div', { className: 'mini' }, ...replies.recent.map((r) =>
          el('div', {}, el('span', { className: 'mono' }, r.email),
             el('span', { className: 'note' }, `  ${ago(r.last_sent)}`))))
      : el('p', { className: 'note' }, 'None yet. They arrive as the inbox is scanned.'),
  );

  $('dash-bounces').replaceChildren(
    el('div', { className: `big ${bounces.rate > 0.05 ? 'bad' : ''}` }, bounces.total),
    el('div', { className: 'k' }, `bounced · ${pct(bounces.rate)} bounce rate`),
    el('div', { className: 'mini note' },
      el('div', {}, `${progress.blocked} blacklisted`),
      el('div', {}, `${progress.awaiting_triage} awaiting triage`),
      bounces.rate > 0.05
        ? el('div', { className: 'bad' }, 'Above 5% - the list needs cleaning.')
        : ''),
  );

  $('dash-progress').replaceChildren(
    el('div', { className: 'big' }, `${progress.contacted} / ${progress.total}`),
    el('div', { className: 'k' }, `contacted · ${progress.percent}%`),
    bar(progress.percent),
    el('div', { className: 'mini note' },
      el('div', {}, `${progress.remaining} remaining`),
      progress.days_left_at_current_pace
        ? el('div', {}, `about ${progress.days_left_at_current_pace} sending days left`)
        : ''),
  );

  // --- right now ----------------------------------------------------------
  $('dash-today').replaceChildren(
    stat(`${today.sent} / ${today.ceiling}`, 'sent today',
         today.allowed ? '' : today.reason),
    stat(countdown(data.next_send_at), 'next send'),
    stat(data.window.open ? 'open' : 'closed', `window ${data.window.start}-${data.window.end}`,
         data.window.open ? data.window.weekdays : data.window.reason),
    stat(today.warmup_day === null ? 'off'
         : `day ${today.warmup_day + 1}`, 'warm-up',
         today.warmup_day !== null && today.warmup_day < today.warmup_rungs
           ? `capped at ${today.ceiling}` : 'full quota'),
    stat(data.timezone, 'timezone', (data.now || '').replace('T', ' ').slice(11, 16)),
  );

  // --- campaigns ----------------------------------------------------------
  const campaign = data.active_campaign;
  $('dash-campaign').replaceChildren(
    campaign
      ? el('div', {},
          el('div', {},
            el('strong', {}, `#${campaign.id} ${campaign.name}`),
            el('span', { className: `tag ${campaign.state}` }, ` ${campaign.state}`),
            campaign.dry_run ? el('span', { className: 'tag warn' }, ' dry run') : '',
            campaign.ab_test ? el('span', { className: 'tag' }, ' A/B') : ''),
          bar(campaign.progress.total
            ? (campaign.progress.sent / campaign.progress.total) * 100 : 0),
          el('div', { className: 'note' },
            `${campaign.progress.sent} sent · ${campaign.progress.pending} pending · ` +
            `${campaign.progress.failed} failed · ${campaign.progress.skipped} skipped`),
          campaign.starts
            ? el('p', { className: 'warn' }, `Scheduled to start ${campaign.starts}.`) : '',
          campaign.last_error
            ? el('p', { className: 'bad' }, `Paused: ${campaign.last_error}`) : '',
          campaign.variants.length > 1
            ? el('div', { className: 'mini note' }, ...campaign.variants.map((v) =>
                el('div', {}, `variant ${v.variant}: ${v.sent} sent, ` +
                              `${v.replied} replies (${pct(v.reply_rate)})`)))
            : '')
      : el('span', { className: 'note' }, 'Nothing running.'),
  );

  $('dash-queued').replaceChildren(
    data.queued.length
      ? el('div', { className: 'note' }, 'Next up: ',
          ...data.queued.map((c) => el('div', {},
            `#${c.id} ${c.name} — ${c.pending} recipients` +
            (c.starts ? `, starts ${c.starts}` : '') +
            (c.state === 'paused' ? `  (paused${c.last_error ? ': ' + c.last_error : ''})` : ''))))
      : '',
  );

  // --- charts ---------------------------------------------------------------
  const charts = data.charts || {};
  $('chart-daily').replaceChildren(dailyChart(charts.daily));
  $('chart-statuses').replaceChildren(statusChart(charts.statuses));
  $('chart-variants').replaceChildren(variantChart(charts.variants));

  // --- follow-ups and health ----------------------------------------------
  $('dash-followups').replaceChildren(
    stat(followups.due_today, 'due today'),
    stat(followups.due_this_week, 'due this week'),
    stat(followups.scheduled, 'scheduled'),
    stat(followups.sent, 'sent'),
    stat(followups.cancelled, 'cancelled', 'replied or bounced'),
  );

  $('dash-health').replaceChildren(
    line('Gmail', health.ready ? 'ok' : 'not ready', health.ready),
    line('Alerts', health.notify_backend || 'none', health.notify_backend !== 'none'),
    line('IMAP', health.imap_enabled ? (health.last_inbox_scan
      ? `last reply ${ago(health.last_inbox_scan)}` : 'no replies yet') : 'disabled',
      health.imap_enabled),
    line('Worker', health.worker_running ? 'running' : 'stopped', health.worker_running),
    // Blockers stop a campaign being approved; warnings never do.  Shown
    // differently so an unconfigured alert channel is not mistaken for the
    // reason nothing is sending.
    ...health.problems.map((p) => el('div', { className: 'bad note' }, `x ${p}`)),
    ...(health.warnings || []).map((w) => el('div', { className: 'warn note' }, `! ${w}`)),
    health.worker_error ? el('div', { className: 'bad note' }, health.worker_error) : '',
  );

  $('event-log').replaceChildren(...data.events.map((e) =>
    el('div', { className: e.level === 'critical' ? 'bad' : e.level === 'high' ? 'warn' : '' },
       `${(e.ts || '').replace('T', ' ').slice(0, 19)}  ${e.message}`)));

  connectStream();
}

const pct = (rate) => `${((rate || 0) * 100).toFixed(1)}%`;

function bar(percent) {
  const filled = Math.max(0, Math.min(100, Math.round(percent || 0)));
  return el('div', { className: 'bar' }, el('span', { style: `width:${filled}%` }));
}

function line(label, value, ok) {
  return el('div', { className: 'kv' },
    el('span', { className: 'note' }, label),
    el('span', { className: ok ? 'ok' : 'warn' }, value));
}

function ago(iso) {
  if (!iso) return '';
  const seconds = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (seconds < 90) return 'just now';
  if (seconds < 5400) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 172800) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}

function countdown(iso) {
  if (!iso) return 'idle';
  const seconds = Math.round((new Date(iso).getTime() - Date.now()) / 1000);
  if (seconds <= 0) return 'now';
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  return `${Math.round(seconds / 3600)}h`;
}

function stat(value, key, hint = '') {
  return el('div', { className: 'stat' },
    el('div', { className: 'n' }, value),
    el('div', { className: 'k' }, key),
    hint ? el('div', { className: 'note' }, hint) : '');
}

/* ----------------------------------------------------------------- charts */
/* Hand-drawn SVG rather than a charting library: the page has no build step
   and loads nothing from a CDN, and these four shapes are less code than the
   glue any library would need. Colours come from CSS custom properties so the
   charts follow the theme instead of hardcoding it. */

const SVG_NS = 'http://www.w3.org/2000/svg';

function svg(tag, attrs = {}, ...kids) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  kids.flat().filter(Boolean).forEach((k) => node.append(k));
  return node;
}

function svgText(x, y, text, cls = 'c-label', anchor = 'middle') {
  const node = svg('text', { x, y, class: cls, 'text-anchor': anchor });
  node.textContent = String(text);
  return node;
}

function empty(message) {
  return el('div', { className: 'note' }, message);
}

/** Stacked daily bars: sent (of which replied, highlighted) plus bounced. */
function dailyChart(days) {
  if (!days || !days.length) return empty('No sends yet.');
  const W = 720, H = 200, PAD_L = 34, PAD_B = 26, PAD_T = 10;
  const peak = Math.max(1, ...days.map((d) => d.sent + d.bounced + d.failed));
  const plotH = H - PAD_B - PAD_T;
  const slot = (W - PAD_L) / days.length;
  const barW = Math.max(2, slot * 0.68);

  const node = svg('svg', {
    viewBox: `0 0 ${W} ${H}`, class: 'chart', role: 'img',
    'aria-label': `Daily sending over ${days.length} days`,
  });

  // Gridlines with real values - a bar chart with no scale is a decoration.
  for (let i = 0; i <= 2; i += 1) {
    const value = Math.round((peak / 2) * i);
    const y = PAD_T + plotH - (value / peak) * plotH;
    node.append(svg('line', { x1: PAD_L, y1: y, x2: W, y2: y, class: 'c-grid' }));
    node.append(svgText(PAD_L - 6, y + 4, value, 'c-label', 'end'));
  }

  days.forEach((day, i) => {
    const x = PAD_L + i * slot + (slot - barW) / 2;
    let y = PAD_T + plotH;
    const scale = (n) => (n / peak) * plotH;

    for (const [count, cls] of [
      [day.sent - day.replied, 'c-sent'],
      [day.replied, 'c-replied'],
      [day.bounced + day.failed, 'c-bounced'],
    ]) {
      if (count <= 0) continue;
      const h = scale(count);
      y -= h;
      node.append(svg('rect', { x, y, width: barW, height: h, class: cls, rx: 1 },
        svg('title', {}, titleText(`${day.day}: ${count} ${cls.slice(2)}`))));
    }
    // Weekly ticks only; 30 labels on a 720px axis is an unreadable smear.
    if (i % 7 === 0 || i === days.length - 1) {
      node.append(svgText(x + barW / 2, H - 8, day.day.slice(5), 'c-label'));
    }
  });

  const totals = days.reduce((a, d) => ({
    sent: a.sent + d.sent, replied: a.replied + d.replied,
    bounced: a.bounced + d.bounced + d.failed,
  }), { sent: 0, replied: 0, bounced: 0 });

  return el('div', {},
    node,
    el('div', { className: 'legend' },
      swatch('c-sent', `${totals.sent - totals.replied} awaiting reply`),
      swatch('c-replied', `${totals.replied} replied`),
      swatch('c-bounced', `${totals.bounced} bounced or failed`)));
}

function titleText(text) {
  return document.createTextNode(text);
}

function swatch(cls, label) {
  return el('span', { className: 'legend-item' },
    el('span', { className: `swatch ${cls}` }), label);
}

/** One horizontal bar split by status - the whole list in a single picture. */
function statusChart(rows) {
  if (!rows || !rows.length) return empty('Nothing extracted yet.');
  const total = rows.reduce((sum, r) => sum + r.count, 0);
  if (!total) return empty('Nothing extracted yet.');

  const W = 720, H = 34;
  const node = svg('svg', {
    viewBox: `0 0 ${W} ${H}`, class: 'chart chart-thin', role: 'img',
    'aria-label': 'Recipients by status',
  });
  let x = 0;
  rows.forEach((row) => {
    const width = (row.count / total) * W;
    node.append(svg('rect', {
      x, y: 0, width, height: H, class: `c-status c-${row.status}`,
    }, svg('title', {}, titleText(`${row.status}: ${row.count} (${pct(row.share)})`))));
    x += width;
  });

  return el('div', {},
    node,
    el('div', { className: 'legend' },
      ...rows.map((r) => swatch(`c-${r.status}`, `${r.status} ${r.count.toLocaleString()}`))));
}

/** Reply rate per variant, with the sample size beside it.
    A rate on nine sends is noise, and showing it without the count invites
    acting on it. */
function variantChart(rows) {
  const withSends = (rows || []).filter((r) => r.sent > 0);
  if (!withSends.length) return empty('Nothing sent yet — no variants to compare.');
  const best = Math.max(...withSends.map((r) => r.reply_rate), 0.0001);

  return el('div', { className: 'vbars' }, ...withSends.map((row) => el('div', {},
    el('div', { className: 'kv' },
      el('span', {}, `${row.template} (${row.variant})`),
      el('span', { className: 'note' },
        `${row.replied}/${row.sent} · ${pct(row.reply_rate)}`)),
    el('div', { className: 'bar' },
      el('span', { style: `width:${Math.round((row.reply_rate / best) * 100)}%` })),
    row.sent < 30
      ? el('div', { className: 'note' }, `only ${row.sent} sent — too few to trust yet`)
      : '')));
}

onClick('dash-scan', async () => {
  toast('Scanning the inbox…', 'warn', 3000);
  const result = await api('/inbox/scan', { method: 'POST' });
  toast(result.summary, 'ok', 9000);
  await loadDashboard();
});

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
       s.duplicate_of
         ? `${s.filename}  (identical to ${s.duplicate_of})`
         : `${s.filename}  (${s.available} available, ${s.suspect} suspect)`)));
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
    const actions = el('td', {},
      r.status === 'blocked'
        ? el('button', { onclick: guard(() => bulkAction([r.email], 'unblock')) }, 'Unblock')
        : el('button', { onclick: guard(() => bulkAction([r.email], 'block')) }, 'Block'),
      ' ',
      el('button', { className: 'ghost', onclick: guard(() => showHistory(r.id)) }, 'History'),
    );
    return el('tr', { className: r.selectable ? '' : 'unselectable' },
      el('td', {}, box),
      el('td', { className: 'mono' }, r.email),
      el('td', { className: 'mono' }, r.domain),
      el('td', {}, el('span', { className: `tag ${r.quality}` }, r.quality)),
      el('td', {},
        el('span', { className: `tag ${r.status}` }, r.status),
        r.optout_phrase ? el('div', { className: 'note' }, r.optout_phrase) : ''),
      el('td', { className: 'note' }, r.source),
      actions);
  }));
  renderSelection();
}

async function bulkAction(emails, action) {
  const body = { emails, action };
  if (action === 'block') {
    const reason = prompt(`Never contact ${emails[0]}?\nReason (optional):`, '');
    if (reason === null) return;
    body.reason = reason;
  }
  await api('/recipients/bulk', { method: 'POST', body });
  toast(`${emails.length} address(es) ${action}ed`);
  await loadRecipients();
}

async function showHistory(id) {
  const r = await api(`/recipients/${id}`);
  const rows = [];
  rows.push(el('p', { className: 'mono' }, r.email));
  if (r.blocked_by) rows.push(el('p', { className: 'bad' }, r.blocked_by));
  rows.push(el('p', { className: 'note' },
    `Appears in: ${r.appears_in.join(', ') || 'no source file'}`));
  if (r.raw && r.raw !== r.email) {
    rows.push(el('p', { className: 'note mono' }, `Raw in file: ${r.raw}`));
  }
  rows.push(el('h3', {}, 'Messages'));
  rows.push(r.sends.length
    ? el('ul', {}, ...r.sends.map((s) => el('li', { className: 'note' },
        `step ${s.step} · ${s.status} · ${(s.sent_at || '').replace('T', ' ').slice(0, 16)}` +
        (s.campaign_id ? ` · campaign #${s.campaign_id}` : ''))))
    : el('p', { className: 'note' }, 'Never contacted.'));
  rows.push(el('h3', {}, 'Follow-ups'));
  rows.push(r.followups.length
    ? el('ul', {}, ...r.followups.map((f) => el('li', { className: 'note' },
        `step ${f.step} · due ${(f.due_at || '').slice(0, 10)}` +
        (f.sent_at ? ' · sent' : f.cancelled_at ? ` · cancelled (${f.cancel_reason})` : ' · pending'))))
    : el('p', { className: 'note' }, 'None scheduled.'));
  openDrawer(rows);
}

function openDrawer(children) {
  const close = () => $('drawer').remove();
  const existing = $('drawer');
  if (existing) existing.remove();
  document.body.append(
    el('div', { id: 'drawer' },
      el('button', { className: 'ghost', onclick: close, style: 'float:right' }, 'Close'),
      ...children));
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
  const [campaigns, templates, defaults] = await Promise.all(
    [api('/campaigns'), api('/templates'), api('/defaults')]);

  // Seed the schedule form from .env rather than from values hardcoded in the
  // HTML, so changing DEFAULT_* actually changes what the form proposes.
  if (!state.campaignId) {
    $('s-quota').value = defaults.daily_quota;
    $('s-start').value = defaults.window_start;
    $('s-end').value = defaults.window_end;
    $('s-days').value = defaults.weekdays;
    $('s-delay').value = defaults.delay_seconds;
    $('s-batch').value = defaults.batch_size;
    $('s-pause').value = defaults.batch_pause_minutes;
    $('s-domain').value = defaults.per_domain_cap;
  }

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
  toast(
    `Send list built: ${result.queued} queued · ${result.already_contacted} already contacted · ` +
    `${result.blacklisted} blacklisted · ${result.suspect_skipped} suspect · ` +
    `${result.per_domain_trimmed} trimmed per company` +
    (result.isp_exempt ? ` · ${result.isp_exempt} kept at shared providers` : ''),
    'ok', 12000);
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

onClick('c-clone', async () => {
  if (!requireCampaign()) return;
  const clone = await api(`/campaigns/${state.campaignId}/clone`, { method: 'POST', body: {} });
  state.campaignId = clone.id;
  toast(`Cloned into draft #${clone.id} — edit and approve it as usual`);
  await loadCampaigns();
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
  const reason = $('sus-reason').value;
  const params = new URLSearchParams({ page: suspectPage, per_page: '100' });
  if (reason === '__all__') params.set('include_unrecoverable', 'true');
  else if (reason) params.set('reason', reason);

  const data = await api(`/recipients/suspects?${params}`);

  // Most of the pile is unrecoverable - domains truncated inside the source
  // PDFs - so the default view is the rows a person can actually resolve.
  if (!$('sus-reason').options.length) {
    $('sus-reason').replaceChildren(
      el('option', { value: '' }, `Needs a decision (${data.actionable})`),
      ...data.breakdown.filter((b) => b.recoverable).map((b) =>
        el('option', { value: b.reason === 'repaired' ? '' : b.reason },
           `${b.reason} (${b.count})`)),
      el('option', { value: '__all__' },
         `Everything, including ${data.unrecoverable} unrecoverable`),
    );
  }
  $('sus-summary').textContent =
    `${data.actionable} worth reviewing · ${data.unrecoverable} unrecoverable ` +
    '(domain truncated inside the source PDF - nothing can fix these)';
  $('sus-page').textContent = `page ${suspectPage} of ${data.pages} · ${data.total} shown`;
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

$('sus-reason').onchange = guard(() => { suspectPage = 1; return loadSuspects(); });
onClick('sus-prev', () => { if (suspectPage > 1) { suspectPage--; return loadSuspects(); } });
onClick('sus-next', () => { suspectPage++; return loadSuspects(); });

/* -------------------------------------------------------------- templates */

async function loadTemplates() {
  const data = await api('/templates');
  state.templates = data.templates;
  const select = $('t-select');
  // The state is in the option text so an unapproved follow-up is visible
  // without selecting it one at a time.
  select.replaceChildren(...data.templates.map((t) =>
    el('option', { value: t.id },
       `${t.name} — ${t.kind} (variant ${t.variant})`
       + (t.approval.usable ? '' : `  ·  ${APPROVAL_LABEL[t.approval.state]}`))));
  showTemplate();
  showTemplateStatus();
}

function showTemplate() {
  const template = state.templates.find((t) => String(t.id) === $('t-select').value)
    || state.templates[0];
  if (!template) return;
  $('t-select').value = String(template.id);
  $('t-subject').value = template.subject;
  $('t-body').value = template.body;
  showApproval(template);
}

const APPROVAL_LABEL = {
  approved: 'Approved', stale: 'Needs re-approval',
  tested: 'Awaiting your approval', untested: 'Never tested',
};

function showApproval(template) {
  const a = template.approval;
  $('t-approval').replaceChildren(
    el('div', { className: 'approval' },
      el('span', { className: `pill pill-${a.state}` }, APPROVAL_LABEL[a.state]),
      el('span', { className: 'note' }, a.hint)),
    a.test_sent_at
      ? el('p', { className: 'note', style: 'margin-top:8px' },
          `Last sent to ${a.test_sent_to} ${ago(a.test_sent_at)}`
          + (a.approved_at ? ` · approved ${ago(a.approved_at)}` : ''))
      : '',
  );
  // Approving something you have not read is the failure this whole check
  // exists to prevent, so the button is not available until a test has gone.
  $('t-approve').disabled = !a.test_sent_at || a.state === 'approved';
  $('t-revoke').disabled = a.state !== 'approved' && a.state !== 'stale';
}

/** Every template with its state — the campaign gate reads this same set, so
    the blocked list on the Review step can never be a surprise. */
function showTemplateStatus() {
  $('t-status').replaceChildren(el('table', {},
    el('thead', {}, el('tr', {},
      ...['Template', 'Kind', 'Variant', 'State', 'Last tested'].map((h) =>
        el('th', {}, h)))),
    el('tbody', {}, ...state.templates.map((t) => el('tr', {},
      el('td', {}, t.name),
      el('td', { className: 'note' }, t.kind),
      el('td', { className: 'note' }, t.variant),
      el('td', {}, el('span', { className: `pill pill-${t.approval.state}` },
        APPROVAL_LABEL[t.approval.state])),
      el('td', { className: 'note' },
        t.approval.test_sent_at ? ago(t.approval.test_sent_at) : 'never'))))));
}

$('t-select').onchange = showTemplate;

function currentTemplate() {
  return state.templates.find((t) => String(t.id) === $('t-select').value);
}

onClick('t-test', async () => {
  const template = currentTemplate();
  if (!template) return;
  toast('Sending it to you…', 'warn', 4000);
  const result = await api(`/templates/${template.id}/test`, { method: 'POST' });
  toast(`Sent to ${result.sent_to}`
        + (result.attached ? ' with the CV attached' : ' — WARNING: no CV attached')
        + '. Read it, then approve.',
        result.attached ? 'ok' : 'warn', 14000);
  await loadTemplates();
});

onClick('t-approve', async () => {
  const template = currentTemplate();
  if (!template) return;
  await api(`/templates/${template.id}/approve`, { method: 'POST' });
  toast(`'${template.name}' approved — campaigns may use it.`, 'ok', 8000);
  await loadTemplates();
});

onClick('t-revoke', async () => {
  const template = currentTemplate();
  if (!template) return;
  await api(`/templates/${template.id}/revoke`, { method: 'POST' });
  toast(`'${template.name}' withdrawn. Campaigns using it are blocked again.`, 'warn', 8000);
  await loadTemplates();
});

onClick('t-render', async () => {
  const id = $('t-select').value;
  const email = $('t-sample').value.trim() || 'rh@example.tn';
  const result = await api(`/templates/${id}/render?email=${encodeURIComponent(email)}`,
    { method: 'POST' });
  $('t-preview').replaceChildren(
    el('p', { className: 'note mono' },
       `To: ${result.to}` + (result.company ? `   Company: ${result.company}`
                                            : '   (no company name for this domain)')),
    el('p', { className: 'note mono' }, `Subject: ${result.subject}`),
    el('pre', {}, result.body),
  );
});

onClick('t-save', async () => {
  const template = state.templates.find((t) => String(t.id) === $('t-select').value);
  if (!template) return;
  await api(`/templates/${template.id}`, {
    method: 'PUT',
    body: {
      name: template.name,
      subject: $('t-subject').value,
      body: $('t-body').value,
      variant: template.variant,
      step: template.step,
      active: true,
    },
  });
  toast('Saved. The next preview and every future send use this.');
  await loadTemplates();
});

/* -------------------------------------------------------------- blacklist */

async function loadBlocklist() {
  const data = await api('/blocklist');
  $('b-summary').textContent =
    `${data.total} entries, blocking ${data.recipients_blocked} addresses in the list.`;
  $('b-body').replaceChildren(...data.entries.map((entry) =>
    el('tr', {},
      el('td', { className: 'mono' }, entry.pattern),
      el('td', {}, el('span', { className: 'tag' }, entry.kind)),
      el('td', { className: 'note' }, entry.reason || '—'),
      el('td', { className: 'note' }, entry.source),
      el('td', {}, el('button', {
        onclick: guard(async () => {
          const result = await api(`/blocklist/${encodeURIComponent(entry.pattern)}`,
            { method: 'DELETE' });
          toast(`Lifted — ${result.recipients_released} address(es) released`);
          await loadBlocklist();
        }),
      }, 'Unblock')))));
}

onClick('b-add', async () => {
  const pattern = $('b-pattern').value.trim();
  if (!pattern) return toast('Enter an address or a domain', 'warn');
  const result = await api('/blocklist', {
    method: 'POST', body: { pattern, reason: $('b-reason').value.trim() },
  });
  toast(`${result.pattern} blocked — ${result.recipients_blocked} address(es) removed from the list`);
  $('b-pattern').value = '';
  $('b-reason').value = '';
  await loadBlocklist();
});

onClick('b-import', async () => {
  const result = await api('/blocklist/import', { method: 'POST' });
  toast(`Imported ${result.imported} new entries, blocking ${result.recipients_blocked}`);
  await loadBlocklist();
});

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
    // Warnings never gate approval, so they read as advice rather than failure.
    ...(ready.warnings || []).map((w) => el('p', { className: 'warn' }, `! ${w}`)),
    el('p', { className: 'note' },
       `Alerts: ${health.notifications.active || 'none'} · timezone ${health.timezone}`),
  );
  $('set-suppression').value = suppression.content;
}

onClick('set-smtp', async () => {
  const result = await api('/smtp/verify', { method: 'POST' });
  toast(result.ok ? 'Gmail login works' : result.detail, result.ok ? 'ok' : 'bad', 12000);
});

onClick('set-notify', async () => {
  const result = await api('/notify/test', { method: 'POST' });
  // Name the channels: with both email and WhatsApp configured, "sent" alone
  // does not say which one you should go and look at.
  const where = (result.configured || []).join(' + ') || 'nothing';
  toast(result.delivered ? `Sent via ${where} — go and look` : result.hint,
        result.delivered ? 'ok' : 'bad', 12000);
  await loadSettings();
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
