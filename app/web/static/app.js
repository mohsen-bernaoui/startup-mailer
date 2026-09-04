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

/* Which campaign you are working on survives a reload.

   A campaign is a draft on the server the moment it is created, so the work was
   never actually lost - but `state.campaignId` lived only in memory, so a
   refresh dropped you back to "pick a campaign" with a half-built draft sitting
   there unnamed in a dropdown. Building one is not a single sitting: you choose
   files, go and look at Triage, come back.

   localStorage rather than the URL, because the campaign you are working on is
   not part of what the address bar means here - `#campaign` is the screen, and
   a link to it should open on whatever you had open. */
const CAMPAIGN_KEY = 'mailer.campaign';

function rememberCampaign(id) {
  state.campaignId = id;
  try {
    if (id) localStorage.setItem(CAMPAIGN_KEY, String(id));
    else localStorage.removeItem(CAMPAIGN_KEY);
  } catch { /* private mode, or storage disabled - the session still works */ }
}

function rememberedCampaign() {
  try {
    return Number(localStorage.getItem(CAMPAIGN_KEY)) || null;
  } catch { return null; }
}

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
  //: Which triage view is showing: '' for the undecided queue, otherwise
  //: 'dropped' | 'kept' | 'fixed' | 'any'. Changes what a row's actions mean.
  triageView: '',
  //: Last /queue/upcoming payload, so the live stream can settle a row without
  //: refetching the whole projection.
  upNext: null,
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
  // Animated out rather than deleted mid-frame: an element vanishing with no
  // transition reads as a glitch, and the exit direction matches the entrance
  // so it is obvious the message left rather than was replaced.
  setTimeout(() => {
    node.classList.add('leaving');
    setTimeout(() => node.remove(), 160);
  }, ms);
}

/* Placeholders shaped like the content that replaces them, so the panel does
   not resize when real data lands. */
function skeleton(rows = 3, tall = false) {
  return el('div', {},
    ...Array.from({ length: rows }, (_, i) =>
      el('div', { className: `skel ${tall && i === 0 ? 'tall' : i % 2 ? 'half' : 'wide'}` })));
}

function showSkeletons(...ids) {
  ids.forEach((id) => $(id)?.replaceChildren(skeleton(id.startsWith('dash-') ? 3 : 4, true)));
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

/* Each view names itself once, here. The sidebar, the title bar, the command
   palette and the deep links all read from this, so a view cannot be called one
   thing in the nav and another at the top of the screen. */
const VIEWS = {
  dashboard: { title: 'Overview', sub: 'Everything at a glance', icon: 'i-gauge' },
  recipients: { title: 'Recipients', sub: 'Every address, and what happened to it', icon: 'i-users' },
  suspects: { title: 'Triage', sub: 'Addresses that need a human decision', icon: 'i-triage' },
  blocklist: { title: 'Blacklist', sub: 'Never contact these', icon: 'i-ban' },
  templates: { title: 'Message', sub: 'Write it, test it, approve it', icon: 'i-mail' },
  campaign: { title: 'Campaigns', sub: 'Build, schedule and approve a send', icon: 'i-send' },
  stats: { title: 'Stats', sub: 'What the sending produced', icon: 'i-chart' },
  settings: { title: 'Settings', sub: 'Credentials, sources and readiness', icon: 'i-settings' },
};

const LOADERS = {
  dashboard: () => loadDashboard(),
  recipients: () => loadRecipients(),
  campaign: () => loadCampaigns(),
  templates: () => loadTemplates(),
  suspects: () => loadSuspects(),
  blocklist: () => loadBlocklist(),
  stats: async () => { await fillStatsCampaigns(); return loadStats(); },
  settings: () => loadSettings(),
};

/* The nav items are real links with real hrefs, so focus, Enter, middle-click
   and browser back all work without any of this. The handler exists only to
   skip the hashchange round trip; preventDefault keeps the URL update in one
   place (`show`). */
document.querySelectorAll('.side a[data-view]').forEach((link) => {
  link.onclick = (event) => {
    event.preventDefault();
    show(link.dataset.view);
  };
});

function show(view) {
  if (!VIEWS[view]) return;
  state.view = view;
  document.querySelectorAll('.side a[data-view]').forEach((a) => {
    const here = a.dataset.view === view;
    a.classList.toggle('active', here);
    // Announced by screen readers as the current location, which the class
    // alone does not convey.
    here ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current');
  });
  document.querySelectorAll('main section').forEach((s) =>
    s.classList.toggle('active', s.id === view));

  $('crumb').textContent = VIEWS[view].title;
  $('crumb-sub').textContent = VIEWS[view].sub;
  // The hash makes a view linkable and survives a refresh, which matters for a
  // tool you leave open for weeks and come back to.
  if (location.hash.slice(1) !== view) history.replaceState(null, '', `#${view}`);
  document.querySelector('.main').scrollTo?.({ top: 0 });

  guard(LOADERS[view])();
}

/* Jump to a view and do something once it is there - used by the setup
   checklist and by the readiness report, which both name work that lives on a
   different screen. Without this they could only describe the destination. */
async function goto(view, after) {
  show(view);
  if (!after) return;
  // Let the view's own loader settle first, or the thing being focused does not
  // exist yet.
  await new Promise((resolve) => setTimeout(resolve, 60));
  await guard(after)();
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

/* A submit is a state change, so it has to report one. Exactly one control in
 * this app used to lock while its request was in flight - the extraction
 * watcher - and every other one was double-clickable. Two of them mattered:
 * "Send this to me" puts a real message in your inbox, and Create makes a
 * campaign. Double-click either and you got two.
 *
 * Applied through onClick rather than at thirty call sites, so a handler added
 * later cannot quietly skip it. Restores on settle, success or failure, and
 * keeps the button's width so the row does not reflow under the cursor. */
function submitting(node, fn, busy) {
  return async (...args) => {
    if (node.disabled) return undefined;
    const label = node.textContent;
    const width = node.getBoundingClientRect().width;
    node.disabled = true;
    node.dataset.busy = '1';
    if (busy) {
      node.style.minWidth = `${Math.round(width)}px`;
      node.textContent = busy;
    }
    try {
      return await fn(...args);
    } finally {
      // `data-managed` marks a control whose enabled state belongs to a render
      // function - c-template and c-ab-live go inert once a campaign is running.
      // Blindly re-enabling here would hand them back after the very request
      // that made them illegal.
      if (!node.dataset.managed) node.disabled = false;
      delete node.dataset.busy;
      if (busy) { node.textContent = label; node.style.minWidth = ''; }
    }
  };
}

/** The same lock, for a button built inside a generated table row.

    `onClick` binds by id and a row's buttons have none, so every row action in
    the app was double-clickable: Skip, Block, Unblock, Re-contact and all four
    triage decisions. Re-contact is the worst of them - its own handler is
    documented as "the one action here that can result in someone being mailed
    twice". */
function rowAction(fn, busy = '…') {
  return guard((event) => submitting(event.currentTarget, () => fn(event), busy)());
}

function onClick(id, fn, { busy = '' } = {}) {
  const node = $(id);
  if (!node) return;
  // Navigation and other pure-local handlers pass no busy label and are not
  // worth locking - there is no request to be in flight.
  node.onclick = busy ? guard(submitting(node, fn, busy)) : guard(fn);
}

/* -------------------------------------------------------- setup checklist */

/* This product can be completely built, loaded with 9,222 real addresses, and
 * still have sent nothing - which is exactly the state it was found in. Every
 * screen reported healthy, because every screen answered a narrower question
 * than "what is left to do before the first message goes out?".
 *
 * Nothing here is new capability. It reads the same endpoints the rest of the
 * page already reads and puts the answer in one ordered list, where the order
 * is the real dependency order enforced by the backend.
 */

const icon = (name, size = 15) => {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('width', size);
  svg.setAttribute('height', size);
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  use.setAttribute('href', `#${name}`);
  svg.append(use);
  return svg;
};

async function setupSteps(dashboard) {
  const [sources, templates, campaigns] = await Promise.all([
    api('/sources'), api('/templates'), api('/campaigns'),
  ]);

  const extracted = sources.sources.reduce((sum, s) => sum + (s.available || 0), 0);
  const unapproved = templates.templates.filter((t) => !t.approval.usable);
  const triage = dashboard.progress.awaiting_triage;
  const drafts = campaigns.campaigns.filter((c) => c.state === 'draft');
  const live = campaigns.campaigns.filter((c) => c.state !== 'draft');
  const health = dashboard.health;

  return [
    {
      done: extracted > 0,
      title: extracted > 0
        ? `${extracted.toLocaleString()} addresses loaded from ${sources.sources.length} files`
        : 'Read the source files',
      why: 'Extraction reads every file in your inputs folder and collects the addresses.',
      go: 'Settings', view: 'settings',
    },
    {
      done: !health.problems.length,
      title: health.problems.length
        ? health.problems[0]
        : 'Gmail credentials and CV are ready',
      why: 'A live campaign cannot be approved until Gmail accepts the App Password and the CV is readable.',
      go: 'Fix in Settings', view: 'settings',
    },
    {
      // Not a blocker, so it never reports as incomplete once you have made a
      // dent in it. Reporting 3,245 unread rows as a failure forever would train
      // you to ignore the whole list.
      done: triage < 500,
      optional: true,
      title: triage
        ? `${triage.toLocaleString()} addresses need a decision`
        : 'Triage is clear',
      why: 'Suspect addresses are excluded from campaigns by default. Resolving them is how the list grows.',
      go: 'Triage', view: 'suspects',
    },
    {
      done: unapproved.length === 0,
      title: unapproved.length
        ? `${unapproved.length} of ${templates.templates.length} messages still need your approval`
        : 'Every message has been read and approved',
      why: 'Each template, follow-ups included, is mailed to you first. Nothing goes to a stranger unread.',
      go: 'Message', view: 'templates',
    },
    {
      done: campaigns.campaigns.length > 0,
      title: campaigns.campaigns.length
        ? `${campaigns.campaigns.length} campaign${campaigns.campaigns.length > 1 ? 's' : ''} created`
        : 'Create your first campaign',
      why: 'A campaign is a chosen slice of the list plus a schedule. Start with a dry run.',
      go: 'Campaigns', view: 'campaign',
    },
    {
      done: live.length > 0,
      title: live.length ? 'A campaign has been approved' : 'Approve a campaign to start sending',
      why: 'Nothing is ever sent until you approve a list of exactly who gets mailed.',
      go: drafts.length ? 'Review the draft' : 'Campaigns', view: 'campaign',
    },
  ];
}

async function renderSetup(dashboard) {
  const steps = await setupSteps(dashboard);
  const required = steps.filter((s) => !s.optional);
  const doneCount = required.filter((s) => s.done).length;

  // Retired once the thing it exists to produce has happened. A permanent
  // checklist on a working product is nagging, not guidance.
  const finished = doneCount === required.length;
  $('setup-panel').hidden = finished;
  if (finished) return;

  $('setup-progress').textContent = `${doneCount} of ${required.length} done`;

  // The first unfinished required step is "now" - the one thing to do next.
  const nowIndex = steps.findIndex((s) => !s.done && !s.optional);

  $('setup-check').replaceChildren(...steps.map((step, index) => {
    const isNow = index === nowIndex;
    const node = el('button', {
      className: `check-item${step.done ? ' done' : ''}${isNow ? ' now' : ''}`,
      type: 'button',
    },
      el('span', { className: 'check-mark' }, icon('i-check', 10)),
      el('span', {},
        el('div', { className: 'check-title' }, step.title),
        el('div', { className: 'check-why' }, step.why)),
      step.done ? '' : el('span', { className: 'check-go' }, step.go));
    node.onclick = () => show(step.view);
    return node;
  }));
}

/* -------------------------------------------------------------- dashboard */

let dashboardPainted = false;

async function loadDashboard() {
  // Only on the very first paint. The dashboard refreshes itself every 15
  // seconds, and replacing live numbers with shimmer on every tick would make a
  // working screen look permanently unresolved.
  if (!dashboardPainted) {
    showSkeletons('dash-replies', 'dash-bounces', 'dash-progress', 'chart-daily');
  }
  const data = await api('/dashboard');
  dashboardPainted = true;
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

  $('event-log').replaceChildren(...(data.events.length
    ? data.events.map((e) =>
        el('div', { className: e.level === 'critical' ? 'bad' : e.level === 'high' ? 'warn' : '' },
           `${(e.ts || '').replace('T', ' ').slice(0, 19)}  ${e.message}`))
    : [emptyState('i-file', 'Nothing has happened yet',
        'Events appear here as extraction runs and campaigns send.')]));

  // Not awaited: the checklist makes three extra calls and the dashboard above
  // is already useful without it.
  guard(renderSetup)(data);
  guard(loadUpNext)();
  updateNavCounts(data);
  connectStream();
}

/* Counts in the sidebar, so work that needs attention is visible from any
   screen. Only non-zero counts render - a row of zeroes is noise. */
function updateNavCounts(data) {
  const set = (id, value, attention = false) => {
    const node = $(id);
    if (!node) return;
    node.hidden = !value;
    node.textContent = value > 999 ? `${Math.round(value / 1000)}k` : String(value);
    node.classList.toggle('attn', attention);
  };
  set('nav-triage', data.progress.awaiting_triage, data.progress.awaiting_triage > 0);
  set('nav-blocklist', data.progress.blocked);
  set('nav-recipients', data.progress.remaining);
}

function emptyState(iconName, title, body, action) {
  return el('div', { className: 'empty' },
    icon(iconName, 26),
    el('h3', {}, title),
    el('p', {}, body),
    action || '');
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

/* Four charts, each answering a question the screen could not answer before.
   None is here because it looks good.

   No entrance animation on any of them: Stats renders on every visit to the
   tab, and a chart that animates itself in several times a day stops being
   information. The funnel is the one exception and it earns it - its shape is
   the message, so the bars grow once on first paint and never again. */

/** Where the list leaks: sent -> delivered -> replied.
    Three numbers that were on the page separately and never in a line, so it
    was impossible to see which step lost people. */
function funnelChart(stats) {
  const sent = stats.sent_total || 0;
  if (!sent) return empty('Nothing sent yet — no funnel to draw.');
  const delivered = Math.max(0, sent - (stats.bounced || 0));
  const replied = stats.replied || 0;

  const stages = [
    { label: 'Sent', value: sent, cls: 'c-sent' },
    { label: 'Delivered', value: delivered, cls: 'c-status c-sent' },
    { label: 'Replied', value: replied, cls: 'c-replied' },
  ];

  return el('div', { className: 'funnel' }, ...stages.map((stage, i) => {
    const share = stage.value / sent;
    const previous = i === 0 ? stage.value : stages[i - 1].value;
    const lost = previous - stage.value;
    return el('div', { className: 'funnel-row' },
      el('div', { className: 'kv' },
        el('span', {}, stage.label),
        el('span', { className: 'note' },
          `${stage.value.toLocaleString()} · ${pct(share)}`
          + (i && lost ? `  (−${lost.toLocaleString()})` : ''))),
      el('div', { className: 'bar funnel-bar' },
        // scaleX rather than width: see the note in app.css. A hair of scale is
        // kept at zero so an empty stage is still visibly a bar.
        el('span', {
          className: stage.cls,
          style: `--share:${Math.max(share, 0.006)}`,
        })));
  }));
}

/** Am I on pace? Cumulative contacted against the size of the list.
    The daily bars answer "what happened each day" and never answered this. */
function cumulativeChart(days, total) {
  if (!days || !days.length) return empty('No sends yet.');
  const W = 720, H = 180, PAD_L = 44, PAD_B = 24, PAD_T = 10;
  const plotH = H - PAD_B - PAD_T;

  let running = 0;
  const points = days.map((d, i) => {
    running += d.sent;
    return { x: PAD_L + (i / Math.max(1, days.length - 1)) * (W - PAD_L), y: running, day: d.day };
  });
  // Scaled against the list, not against the highest bar: the question is how
  // much of the list is done, and a curve rescaled to its own maximum always
  // looks finished.
  const peak = Math.max(total || 0, running, 1);

  const node = svg('svg', {
    viewBox: `0 0 ${W} ${H}`, class: 'chart', role: 'img',
    'aria-label': `Cumulative contacted, ${running} of ${peak}`,
  });
  for (let i = 0; i <= 2; i += 1) {
    const value = Math.round((peak / 2) * i);
    const y = PAD_T + plotH - (value / peak) * plotH;
    node.append(svg('line', { x1: PAD_L, y1: y, x2: W, y2: y, class: 'c-grid' }));
    node.append(svgText(PAD_L - 6, y + 4, value.toLocaleString(), 'c-label', 'end'));
  }

  const at = (p) => `${p.x},${PAD_T + plotH - (p.y / peak) * plotH}`;
  node.append(svg('polyline', {
    points: points.map(at).join(' '), class: 'c-line', fill: 'none',
  }));
  node.append(svg('polygon', {
    points: `${PAD_L},${PAD_T + plotH} ${points.map(at).join(' ')} ${W},${PAD_T + plotH}`,
    class: 'c-area',
  }));

  const done = total ? running / total : 0;
  return el('div', {},
    node,
    el('p', { className: 'note' },
      `${running.toLocaleString()} contacted`
      + (total ? ` of ${total.toLocaleString()} in the list — ${pct(done)}` : '')));
}

/** Which of the 36 files is worth re-scraping.
    The table under it showed sends only: how many you chose to write, not how
    many answered. */
function sourceChart(rows) {
  const withSends = (rows || []).filter((r) => r.sent > 0);
  if (!withSends.length) return empty('Nothing sent yet — no files to compare.');
  const best = Math.max(...withSends.map((r) => r.reply_rate), 0.0001);

  return el('div', { className: 'vbars' }, ...withSends.slice(0, 12).map((row) =>
    el('div', {},
      el('div', { className: 'kv' },
        el('span', { className: 'mono' }, row.source),
        el('span', { className: 'note' },
          `${row.replied}/${row.sent} · ${pct(row.reply_rate)}`)),
      el('div', { className: 'bar' },
        el('span', { style: `width:${Math.round((row.reply_rate / best) * 100)}%` })),
      // The same honesty the variant chart already applies: a rate on nine
      // sends is noise, and showing it bare invites acting on it.
      row.sent < 30
        ? el('div', { className: 'note' }, `only ${row.sent} sent — too few to trust yet`)
        : '')));
}

/** Are the follow-ups earning their keep?
    Send.step carried this all along and nothing read it. */
function stepChart(rows) {
  const withSends = (rows || []).filter((r) => r.sent > 0);
  if (!withSends.length) return empty('Nothing sent yet.');
  if (withSends.length === 1) {
    const only = withSends[0];
    return el('p', { className: 'note' },
      `Only ${only.group} sent so far — ${only.sent} message(s), `
      + `${only.replied} repl${only.replied === 1 ? 'y' : 'ies'}. `
      + 'The comparison appears once follow-ups start going out.');
  }
  const best = Math.max(...withSends.map((r) => r.reply_rate), 0.0001);
  return el('div', { className: 'vbars' }, ...withSends.map((row) =>
    el('div', {},
      el('div', { className: 'kv' },
        el('span', {}, row.group === 'initial' ? 'Initial message' : 'Follow-ups'),
        el('span', { className: 'note' },
          `${row.replied}/${row.sent} · ${pct(row.reply_rate)}`)),
      el('div', { className: 'bar' },
        el('span', { style: `width:${Math.round((row.reply_rate / best) * 100)}%` })))));
}

onClick('dash-scan', async () => {
  toast('Scanning the inbox…', 'warn', 3000);
  const result = await api('/inbox/scan', { method: 'POST' });
  toast(result.summary, 'ok', 9000);
  // What it actually did, not only what it found. "0 new replies" reads the
  // same whether it read four hundred messages or could not reach the mailbox,
  // and a reply discarded as automatic used to vanish into a counter.
  (result.detail || []).forEach((line, i) =>
    setTimeout(() => toast(line, 'warn', 14000), 300 * (i + 1)));
  await loadDashboard();
}, { busy: 'Scanning…' });

/* ----------------------------------------------------------------- up next */

/* What is about to be sent, in the order the worker will take it, with a
 * projected time for each and - when nothing is moving - why, and when it
 * resumes. The queue was always ordered and never visible outside a static
 * per-campaign list, so at nine at night with a 09:00-17:00 window the screen
 * could say "idle" and nothing else.
 *
 * Kept live two ways: the SSE stream settles rows the moment they are sent, and
 * the dashboard's own refresh re-projects the times.
 */

async function loadUpNext() {
  const data = await api('/queue/upcoming?limit=25');
  state.upNext = data;

  const cls = data.sending ? 'ok' : data.blocking ? 'bad' : 'warn';
  $('upnext-state').replaceChildren(
    el('div', { className: 'sendstate' },
      el('span', { className: `tag ${data.sending ? 'sent' : data.blocking ? 'bounced' : 'queued'}` },
         data.sending ? 'sending' : 'paused'),
      el('span', { className: cls }, data.reason),
      data.resumes_at
        // The single most useful fact when the window is shut, and the reason
        // this panel exists.
        ? el('span', { className: 'note' },
            `Resumes ${whenText(data.resumes_at)} (${untilText(data.resumes_at)})`)
        : ''),
    data.campaign
      ? el('div', { className: 'note mt-2' },
          `Campaign #${data.campaign.id} ${data.campaign.name} (${data.campaign.state})`)
      : '');

  $('upnext-count').textContent = data.pending_total
    ? `${data.pending_total.toLocaleString()} still queued`
    : '';

  if (!data.items.length) {
    $('upnext-list').replaceChildren(emptyState('i-send', 'Nothing queued',
      data.campaign
        ? 'This campaign has sent everything in its list.'
        : 'Approve a campaign and the next addresses appear here.'));
    $('upnext-foot').textContent = '';
    return;
  }

  $('upnext-list').replaceChildren(el('table', {},
    el('thead', {}, el('tr', {},
      el('th', { style: 'width:120px' }, 'Expected'),
      el('th', {}, 'Address'),
      el('th', {}, 'Message'),
      el('th', { style: 'width:90px' }, ''))),
    el('tbody', { id: 'upnext-body' }, ...data.items.map((item) => upNextRow(item)))));

  const foot = [];
  if (data.followups_due) foot.push(`${data.followups_due} follow-up(s) due first`);
  if (data.finishes_at) foot.push(`the whole queue finishes around ${whenText(data.finishes_at)}`);
  foot.push('times are projections: the delay carries jitter and an address can be skipped');
  $('upnext-foot').textContent = foot.join(' · ');
}

function upNextRow(item) {
  const row = el('tr', {},
    el('td', { className: 'note mono' }, whenText(item.projected_at)),
    el('td', { className: 'mono' }, item.email),
    el('td', { className: 'note' },
      item.kind === 'followup'
        ? el('span', { className: 'tag queued' }, `follow-up ${item.step}`)
        : `${item.template || 'default'}${item.variant ? ` (${item.variant})` : ''}`),
    el('td', {},
      // Skipping one address needed a blacklist entry before this - permanent
      // and global, for "I already applied there".
      item.entry_id
        ? el('button', {
            className: 'ghost',
            title: 'Take this one out of the queue without blacklisting it',
            onclick: rowAction(async () => {
              await api(`/queue/${item.entry_id}/skip`, { method: 'POST', body: {} });
              toast(`${item.email} skipped for this campaign`, 'warn');
              await loadUpNext();
            }, 'Skipping…'),
          }, 'Skip')
        : ''));
  row.dataset.email = item.email;
  return row;
}

/* Marks a row as it happens, rather than waiting for the next poll. The row
   stays visible for a moment showing what became of it, which is what makes
   this readable as a live queue rather than a list that mysteriously shortens. */
function settleUpNext(email, outcome) {
  const body = $('upnext-body');
  if (!body) return;
  const row = [...body.children].find((r) => r.dataset.email === email);
  if (!row) return;
  row.classList.add('settled', outcome);
  const cell = row.firstChild;
  cell.textContent = outcome === 'sent' ? 'sent just now' : outcome;
  setTimeout(() => {
    row.remove();
    if (!body.childElementCount) guard(loadUpNext)();
  }, 4000);
}

function whenText(iso) {
  if (!iso) return '';
  const when = new Date(iso);
  const today = new Date();
  const sameDay = when.toDateString() === today.toDateString();
  const time = when.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  if (sameDay) return time;
  const tomorrow = new Date(today.getTime() + 86400000);
  if (when.toDateString() === tomorrow.toDateString()) return `tomorrow ${time}`;
  return `${when.toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' })} ${time}`;
}

function untilText(iso) {
  const seconds = Math.round((new Date(iso).getTime() - Date.now()) / 1000);
  if (seconds <= 0) return 'now';
  if (seconds < 3600) return `in ${Math.round(seconds / 60)}m`;
  if (seconds < 86400) return `in ${Math.floor(seconds / 3600)}h ${Math.round((seconds % 3600) / 60)}m`;
  return `in ${Math.round(seconds / 86400)}d`;
}

/* ------------------------------------------------------------ command palette */

/* Eight destinations and roughly forty actions. Pointing at all of them works,
 * but this is a console someone operates daily for weeks, and the fastest route
 * to "pause the campaign" should not be three clicks through a sidebar.
 *
 * Every entry here maps to a control that already exists on a screen; the
 * palette clicks it rather than duplicating its logic, so a command can never
 * drift away from the button it stands for.
 */

const COMMANDS = [
  ...Object.entries(VIEWS).map(([view, meta]) => ({
    label: `Go to ${meta.title}`, hint: meta.sub, icon: meta.icon, run: () => show(view),
  })),
  { label: 'Scan inbox for replies', where: 'Dashboard', icon: 'i-inbox',
    run: () => goto('dashboard', () => $('dash-scan').click()) },
  { label: 'Re-scan source files', where: 'Settings', icon: 'i-refresh',
    run: () => goto('settings', () => $('set-extract').click()) },
  { label: 'Verify Gmail login', where: 'Settings', icon: 'i-shield',
    run: () => goto('settings', () => $('set-smtp').click()) },
  { label: 'Send a test alert', where: 'Settings', icon: 'i-mail',
    run: () => goto('settings', () => $('set-notify').click()) },
  { label: 'Export everything contacted as CSV', where: 'Settings', icon: 'i-download',
    run: () => { window.location.href = '/api/export.csv'; } },
  { label: 'Send the current message to myself', where: 'Message', icon: 'i-mail',
    run: () => goto('templates', () => $('t-test').click()) },
  { label: 'Approve the current message', where: 'Message', icon: 'i-check',
    run: () => goto('templates', () => $('t-approve').click()) },
  { label: 'Check campaign readiness', where: 'Campaigns', icon: 'i-check',
    run: () => goto('campaign', () => $('a-check').click()) },
  { label: 'Build the send list', where: 'Campaigns', icon: 'i-send',
    run: () => goto('campaign', () => $('c-build-queue').click()) },
  { label: 'Generate a preview', where: 'Campaigns', icon: 'i-file',
    run: () => goto('campaign', () => $('c-preview').click()) },
  { label: 'Show the send list', where: 'Campaigns', icon: 'i-file',
    run: () => goto('campaign', () => $('q-show').click()) },
  { label: 'Pause the campaign', where: 'Campaigns', icon: 'i-stop',
    run: () => goto('campaign', () => $('c-pause').click()) },
  { label: 'Resume the campaign', where: 'Campaigns', icon: 'i-play',
    run: () => goto('campaign', () => $('c-resume').click()) },
  { label: 'Stop everything now', where: 'Emergency', icon: 'i-stop',
    run: () => $('kill').click() },
];

let paletteMatches = [];
let paletteIndex = 0;

function openPalette() {
  $('palette').hidden = false;
  $('palette-input').value = '';
  $('palette-input').focus();
  filterPalette('');
}

function closePalette() {
  $('palette').hidden = true;
  $('palette-input').blur();
}

function filterPalette(query) {
  const q = query.trim().toLowerCase();
  paletteMatches = q
    ? COMMANDS.filter((c) => `${c.label} ${c.where || ''} ${c.hint || ''}`.toLowerCase().includes(q))
    : COMMANDS;
  paletteIndex = 0;
  renderPalette();
}

function renderPalette() {
  const list = $('palette-list');
  if (!paletteMatches.length) {
    list.replaceChildren(el('div', { className: 'palette-empty' }, 'No matching command.'));
    return;
  }
  list.replaceChildren(...paletteMatches.map((command, index) => {
    const node = el('button', {
      className: 'palette-item', type: 'button', role: 'option',
    },
      icon(command.icon || 'i-arrow'),
      el('span', {}, command.label),
      command.where || command.hint
        ? el('span', { className: 'where' }, command.where || command.hint)
        : '');
    node.setAttribute('aria-selected', String(index === paletteIndex));
    node.onclick = () => { closePalette(); guard(command.run)(); };
    return node;
  }));
  list.children[paletteIndex]?.scrollIntoView({ block: 'nearest' });
}

$('palette-input').oninput = (event) => filterPalette(event.target.value);

$('palette-input').onkeydown = (event) => {
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    const step = event.key === 'ArrowDown' ? 1 : -1;
    paletteIndex = (paletteIndex + step + paletteMatches.length) % paletteMatches.length;
    renderPalette();
  } else if (event.key === 'Enter') {
    event.preventDefault();
    const command = paletteMatches[paletteIndex];
    if (command) { closePalette(); guard(command.run)(); }
  } else if (event.key === 'Escape') {
    closePalette();
  }
};

$('palette').onclick = (event) => { if (event.target === $('palette')) closePalette(); };
onClick('palette-open', openPalette);

document.addEventListener('keydown', (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    $('palette').hidden ? openPalette() : closePalette();
    return;
  }
  if (event.key === 'Escape') {
    if (!$('palette').hidden) return closePalette();
    // Escape also closes the recipient drawer, which previously had no keyboard
    // exit at all.
    $('drawer')?.remove();
  }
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
    // `fresh` tints the line once and fades out. In a log where every row looks
    // identical, it is the only thing that says which one just arrived.
    log.prepend(el('div', { className: `${cls} fresh`.trim() },
      `${new Date().toLocaleTimeString()}  ${text}`));
    while (log.childElementCount > 200) log.lastChild.remove();
  };
  ['sent', 'failed', 'skipped', 'retry', 'preview', 'followup', 'campaign.finished']
    .forEach((name) => source.addEventListener(name, (event) => {
      const d = JSON.parse(event.data);
      const cls = name === 'failed' ? 'bad' : name === 'sent' ? 'ok' : '';
      append(`${name}: ${d.email || d.campaign_id || ''} ${d.reason || d.file || ''}`, cls);
      // The queue is the thing this most obviously changes: an address that has
      // just gone out is no longer "up next".
      if (d.email && ['sent', 'failed', 'skipped', 'followup'].includes(name)) {
        settleUpNext(d.email, name === 'followup' ? 'sent' : name);
      }
      if (name === 'campaign.finished') guard(loadUpNext)();
    }));

  /* A campaign that stops itself is the one thing here you would want to be
     interrupted for, and it was the only worker event never published. So a
     bounce spike could halt sending while this console sat open in another tab
     showing a healthy screen until someone reloaded.

     Three levels of insistence, all cheap: the log line, the screen it affects,
     and - only when the tab is not in front of you and only for a pause the
     campaign caused itself - a system notification. */
  source.addEventListener('campaign.paused', (event) => {
    const d = JSON.parse(event.data);
    append(`paused: #${d.campaign_id} ${d.reason || 'by you'}`, d.automatic ? 'bad' : 'warn');
    if (state.view === 'campaign') guard(loadCampaigns)();
    guard(loadDashboard)();
    if (!d.automatic) return;
    toast(`Campaign "${d.name}" paused itself: ${d.reason}`, 'bad', 14000);
    notifyOutsideTheTab(`Campaign paused: ${d.name}`, d.reason);
  });

  source.onerror = () => { source.close(); state.stream = null; setTimeout(connectStream, 5000); };
}

/* A system notification, for the case the console cannot cover: the tab is not
   the one you are looking at.

   Permission is never requested on load - that prompt, arriving before the page
   has done anything, is the one everybody dismisses reflexively. It is asked
   for the first time you approve or resume a campaign, which is the moment the
   answer to "should this thing be allowed to interrupt me?" is obviously yes.
   Declining costs nothing: everything above still happens. */
function notifyOutsideTheTab(title, body) {
  try {
    if (!('Notification' in window) || Notification.permission !== 'granted') return;
    if (document.visibilityState === 'visible') return;
    new Notification(title, { body, tag: 'mailer-pause' });
  } catch { /* unsupported, or blocked by policy */ }
}

async function askToInterrupt() {
  try {
    if (!('Notification' in window) || Notification.permission !== 'default') return;
    await Notification.requestPermission();
  } catch { /* the user said no, or the browser does not offer it */ }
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
  $('rec-total').textContent = `${data.total.toLocaleString()} matching`;
  $('rec-page').textContent = data.pages
    ? `page ${data.page} of ${data.pages}`
    : 'no results';
  // Disabled rather than silently doing nothing at the ends of the list.
  $('rec-prev').disabled = data.page <= 1;
  $('rec-next').disabled = data.page >= data.pages;

  if (!data.recipients.length) {
    const filtered = Object.values(filters).some(Boolean);
    $('rec-body').replaceChildren(el('tr', {}, el('td', { colSpan: 7 },
      emptyState('i-users',
        filtered ? 'Nothing matches these filters' : 'No addresses yet',
        filtered
          ? 'Widen the search, or clear a filter to see the whole list again.'
          : 'Read your source files from Settings to load addresses.',
        el('div', { className: 'row' },
          filtered
            ? el('button', { onclick: guard(clearFilters) }, 'Clear filters')
            : el('button', { onclick: () => show('settings') }, 'Go to Settings'))))));
    renderSelection();
    return;
  }

  $('rec-body').replaceChildren(...data.recipients.map((r) => {
    const box = el('input', { type: 'checkbox', checked: state.picks.has(r.email) });
    box.disabled = !r.selectable;
    box.onchange = () => {
      box.checked ? state.picks.add(r.email) : state.picks.delete(r.email);
      renderSelection();
    };
    const actions = el('td', {},
      r.status === 'blocked'
        ? el('button', { onclick: rowAction(() => bulkAction([r.email], 'unblock'), 'Unblocking…') },
            'Unblock')
        : el('button', { onclick: rowAction(() => bulkAction([r.email], 'block'), 'Blocking…') },
            'Block'),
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

/* The selection panel used to sit above the table as a permanent block of five
 * buttons, whether or not anything was selected, with the count as a sentence
 * far from the checkboxes producing it. It is now a bar that appears against
 * the table only when there is a selection to act on, and it says which
 * campaign the addresses are going into rather than leaving that on trust.
 */
function renderSelection() {
  const picked = state.picks.size;
  $('sel-bar').hidden = !picked && !state.campaignId;
  $('sel-count').textContent = picked
    ? `${picked.toLocaleString()} picked`
    : 'Nothing picked yet';

  // Adding to nothing is the mistake this prevents: the buttons used to be live
  // with no campaign chosen and failed with a toast after the click.
  for (const id of ['add-picks', 'add-filter', 'add-source']) {
    $(id).disabled = !state.campaignId;
  }
  $('add-picks').disabled = !state.campaignId || !picked;
  $('sel-clear').disabled = !picked;

  $('active-campaign-hint').replaceChildren(
    state.campaignId
      ? el('span', {}, 'Adding to campaign ',
          el('strong', {}, `#${state.campaignId}`), '.')
      : el('span', {}, 'No campaign selected. ',
          el('button', {
            className: 'ghost link', onclick: () => show('campaign'),
          }, 'Create one first'), '.'));
}

function clearFilters() {
  for (const id of ['f-source', 'f-quality', 'f-status', 'f-domain', 'f-local', 'f-q']) {
    $(id).value = '';
  }
  state.page = 1;
  return loadRecipients();
}

/* Filters apply as you type. The Apply button stayed - some people press it,
 * and a form with no submit is its own small confusion - but it is no longer
 * the only way to see a result. 250ms is long enough that typing ".tn" is one
 * request rather than three. */
let filterTimer = null;
function scheduleFilter() {
  clearTimeout(filterTimer);
  filterTimer = setTimeout(() => {
    state.page = 1;
    guard(loadRecipients)();
  }, 250);
}

for (const id of ['f-domain', 'f-local', 'f-q']) {
  $(id).oninput = scheduleFilter;
}
for (const id of ['f-source', 'f-quality', 'f-status']) {
  // Selects resolve immediately; there is nothing to finish typing.
  $(id).onchange = () => { state.page = 1; guard(loadRecipients)(); };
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
}, { busy: 'Adding…' });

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
}, { busy: 'Adding…' });

onClick('add-source', async () => {
  if (!requireCampaign()) return;
  const source = $('f-source').value;
  if (!source) return toast('Choose a source file first', 'warn');
  const result = await api(`/campaigns/${state.campaignId}/selection`, {
    method: 'POST', body: { mode: 'include_source', source },
  });
  toast(`Whole file added — selection is now ${result.selected} recipients`);
}, { busy: 'Adding…' });

/* --------------------------------------------------------------- campaign */

async function loadCampaigns() {
  const [campaigns, templates, defaults, stats] = await Promise.all(
    [api('/campaigns'), api('/templates'), api('/defaults'), api('/stats')]);

  // Kept on state so the rotation panel can show which messages will take a
  // turn, with the reply rate each is currently earning. Same numbers as Stats.
  state.campaigns = campaigns.campaigns;
  state.templates = templates.templates;
  // `stats.variants` was `undefined` until the payload grew the key - /stats
  // returned `by_template` - and the `|| []` turned that into a silent wrong
  // answer, so every row of the rotation panel showed `0 sent · 0 replies · —`
  // for ever instead of raising.
  state.variantRates = Object.fromEntries(
    (stats.variants || stats.by_template || []).map((v) => [`${v.template}|${v.variant}`, v]));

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

  // Pick up where the last visit left off. Checked against the list rather than
  // trusted, so a campaign deleted since is forgotten instead of producing a
  // screen wired to a 404.
  if (!state.campaignId) {
    const remembered = rememberedCampaign();
    if (remembered && campaigns.campaigns.some((c) => c.id === remembered)) {
      state.campaignId = remembered;
      const draft = campaigns.campaigns.find((c) => c.id === remembered);
      if (draft.state === 'draft' && !draft.queue_fresh) {
        toast(`Picked up where you left off: draft #${draft.id} '${draft.name}'.`,
              'ok', 8000);
      }
    } else if (remembered) {
      rememberCampaign(null);
    }
  }
  if (state.campaignId) select.value = String(state.campaignId);

  const templateSelect = $('c-template');
  templateSelect.replaceChildren();
  // Inactive initial messages are still listed: a campaign pinned to one
  // template does not require it to be active, and hiding them would make a
  // campaign's own saved template vanish from its own dropdown.
  templates.templates.filter((t) => t.step === 0).forEach((t) =>
    templateSelect.append(el('option', { value: t.id },
      `${t.name}${t.active ? '' : ' (off)'}`
      + (t.approval.usable ? '' : `  ·  ${APPROVAL_LABEL[t.approval.state]}`))));

  renderRotation('c-ab-panel', $('c-ab').checked);

  if (state.campaignId) {
    await loadCampaignDetail();
  } else {
    // With no campaign chosen, every step is locked on the same thing. Saying so
    // once beats four panels of controls that all fail the same way.
    gateSteps({
      state: 'draft', selections: [], queue_fresh: false, previewed: false,
      schedule: null, progress: { pending: 0 }, id: null,
    });
    for (let n = 1; n <= 4; n += 1) {
      $(`step-${n}-lock`).hidden = false;
      $(`step-${n}-lock`).textContent = campaigns.campaigns.length
        ? 'Pick a campaign above, or create a new one.'
        : 'Create a campaign above to begin.';
      $(`step-${n}`).querySelector('.step-body').inert = true;
      $(`step-${n}`).classList.remove('current', 'done');
      $(`step-${n}`).classList.add('locked');
    }
    $('c-steps').replaceChildren();
  }
}

/** One stored selection, as a sentence rather than as its JSON payload. */
function describeSelection(s) {
  const p = s.payload || {};
  if (s.mode === 'include_source') return `Everything in ${p.source}`;
  if (s.mode === 'include_one') return `Added by hand: ${p.email}`;
  if (s.mode === 'exclude_one') return `Excluded by hand: ${p.email}`;
  const bits = Object.entries(p).map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(', ') : v}`);
  return `Everything matching ${bits.join(' · ') || 'the current filter'}`;
}

/* The file picker. Whole files are how a campaign is normally built, and doing
   it meant leaving this screen entirely. Every count here is what the file would
   really contribute: `available` already has suspects, blocked addresses and
   anyone previously contacted subtracted, and those three sit beside it so a
   file offering 12 of 103 explains itself rather than looking broken. */
async function loadCampaignSources() {
  if (!state.campaignId) return;
  const node = $('c-sources');
  const data = await api(`/campaigns/${state.campaignId}/sources`);
  if (!data.sources.length) {
    node.replaceChildren(el('p', { className: 'note' },
      'No files have been read yet. Run an extraction from Settings.'));
    return;
  }
  node.replaceChildren(el('table', {},
    el('thead', {}, el('tr', {},
      ...['File', 'Will send', 'Suspect', 'Blocked', 'Contacted', ''].map((h) => el('th', {}, h)))),
    el('tbody', {}, ...data.sources.map((s) => el('tr', { className: s.selected ? 'picked' : '' },
      el('td', {}, el('span', { className: 'mono' }, s.filename)),
      el('td', {}, el('strong', {}, s.available.toLocaleString())),
      // Zeroes stay muted so the eye lands on the counts that are non-zero.
      // A non-zero suspect count is a question, not a statistic - it opens the
      // list so the addresses can be judged instead of merely counted.
      el('td', {}, s.suspect
        ? el('button', {
            className: 'small ghost warn',
            title: `Review the ${s.suspect} doubtful address(es) in this file`,
            onclick: guard(() => reviewSuspects(s.filename)),
          }, `${s.suspect} — review`)
        : el('span', { className: 'note' }, '0')),
      el('td', { className: s.blocked ? 'bad' : 'note' }, String(s.blocked)),
      el('td', { className: 'note' }, String(s.contacted)),
      el('td', {}, s.selected
        ? el('span', { className: 'tag clean' }, 'added')
        : el('button', {
            className: 'small',
            disabled: !s.available,
            title: s.available ? '' : 'nothing left to send from this file',
            onclick: rowAction(async () => {
              const result = await api(`/campaigns/${state.campaignId}/selection`, {
                method: 'POST', body: { mode: 'include_source', source: s.filename },
              });
              toast(`${s.filename}: ${result.selected.toLocaleString()} address(es) selected`
                    + summarySkips(result), 'ok', 12000);
              return loadCampaignDetail();
            }, 'Adding…'),
          }, 'Add file')))))));

  $('c-sources').append(el('p', { className: 'note mt-2' },
    `${data.totals.files} files · ${data.totals.available.toLocaleString()} addresses available`
    + ` · ${data.totals.suspect.toLocaleString()} in triage`
    + ` · ${data.totals.blocked.toLocaleString()} blocked`));
}

/* The doubtful addresses in one file, judged rather than counted.

   Leaving suspects out of "everything in this file" is right by default -
   nobody has looked at them. But the only ways to change your mind were a
   global setting or the whole Triage queue, and neither answers the question
   being asked here, which is "what are the 26 in *this* file, and are any worth
   having?". Ticked to start with, because you opened the list to take them;
   untick the ones you do not want, then confirm.

   They are added as individual picks, one address by name, which is what makes
   them send: a hand-picked address overrides the blanket suspect rule and
   nothing else - blocked and already-contacted still refuse. */
async function reviewSuspects(filename) {
  const slot = $('c-suspects');
  slot.hidden = false;
  slot.replaceChildren(skeleton(4));
  const data = await api(
    `/campaigns/${state.campaignId}/suspects?source=${encodeURIComponent(filename)}`);

  const usable = data.suspects.filter((s) => !s.blocked && !s.contacted);
  const boxes = new Map();

  slot.replaceChildren(
    el('div', { className: 'row' },
      el('h3', { style: 'margin:0;font-size:var(--t-body)' },
         `${data.suspects.length} doubtful address(es) in ${filename}`),
      el('div', { className: 'spacer' }),
      el('button', { className: 'small ghost', onclick: guard(() => { slot.hidden = true; }) },
         'Close')),
    el('p', { className: 'note mt-2' },
       'These were repaired or guessed by the extractor and nobody has confirmed '
       + 'them. The raw column is what was actually in the file. Untick anything '
       + 'you do not want, then add the rest.'),
    el('div', { className: 'row tight mt-2' },
      el('button', { className: 'small ghost',
        onclick: guard(() => boxes.forEach((b) => { b.checked = true; })) }, 'Tick all'),
      el('button', { className: 'small ghost',
        onclick: guard(() => boxes.forEach((b) => { b.checked = false; })) }, 'Untick all')),
    el('div', { className: 'scroll wide-scroll mt-2' }, el('table', {},
      el('thead', {}, el('tr', {},
        ...['', 'Address', 'What was in the file', 'Why doubtful', ''].map((h) => el('th', {}, h)))),
      el('tbody', {}, ...data.suspects.map((s) => {
        const unusable = s.blocked || s.contacted;
        const box = el('input', {
          type: 'checkbox',
          checked: !unusable,
          disabled: unusable,
          id: `sus-pick-${s.id}`,
        });
        if (!unusable) boxes.set(s.id, box);
        return el('tr', { className: unusable ? 'unselectable' : '' },
          el('td', {}, box),
          el('td', {}, el('label', { htmlFor: `sus-pick-${s.id}`, className: 'mono' }, s.email)),
          el('td', { className: 'note mono' }, s.raw || '—'),
          el('td', { className: 'note' }, s.reason || s.repair_rule || 'unclear'),
          // Why an address cannot be taken belongs next to it, not implied by a
          // greyed row.
          el('td', { className: 'note' },
             s.blocked ? el('span', { className: 'tag blocked' }, 'blacklisted')
             : s.contacted ? el('span', { className: 'tag sent' }, 'already contacted')
             : s.chosen ? el('span', { className: 'tag clean' }, 'already added') : ''));
      })))),
    el('div', { className: 'row mt-3' },
      el('div', { className: 'spacer' }),
      el('button', {
        className: 'primary',
        disabled: !usable.length,
        onclick: rowAction(async (event) => {
          const take = [...boxes.entries()].filter(([, b]) => b.checked)
            .map(([id]) => data.suspects.find((s) => s.id === id).email);
          if (!take.length) return toast('Nothing ticked', 'warn');
          for (const email of take) {
            await api(`/campaigns/${state.campaignId}/selection`, {
              method: 'POST', body: { mode: 'include_one', email },
            });
          }
          toast(`Added ${take.length} reviewed address(es) from ${filename}.`
                + (take.length < usable.length
                    ? ` ${usable.length - take.length} left out.` : ''),
                'ok', 10000);
          slot.hidden = true;
          return loadCampaignDetail();
        }, 'Adding…'),
      }, 'Add the ticked addresses')),
  );
}

/** The part of a selection summary worth saying out loud: what was subtracted,
    and why. Silence here is how "I approved 400 and 380 went" happens. */
function summarySkips(s) {
  const parts = [
    [s.already_contacted, 'already contacted'],
    [s.blacklisted, 'blocked'],
    [s.suspect_skipped, 'suspect'],
    [s.own_address, 'your own address'],
    [s.role_address, 'no-reply/role addresses'],
    [s.per_domain_trimmed, 'over the per-company cap'],
  ].filter(([n]) => n).map(([n, why]) => `${n} ${why}`);
  const kept = s.suspect_chosen
    ? ` — including ${s.suspect_chosen} suspect address(es) you reviewed` : '';
  return (parts.length ? ` — skipped ${parts.join(', ')}` : '') + kept;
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

  // The selection read as raw JSON - `include_source {"source":"x.pdf"}` -
  // which is the shape of the record, not a sentence anybody wants to read.
  $('c-selection').replaceChildren(
    c.selections.length
      ? el('div', {}, ...c.selections.map((s) => el('div', { className: 'mini' }, describeSelection(s))))
      : el('span', { className: 'note' }, 'Nothing chosen yet — add a file above.'),
    el('div', { className: 'note', style: 'margin-top:8px' },
       `Queue: ${c.progress.pending} pending · ${c.progress.sent} sent · ` +
       `${c.progress.failed} failed · ${c.progress.skipped} skipped`),
  );
  loadCampaignSources();

  gateSteps(c);

  if (c.template_id) $('c-template').value = String(c.template_id);
  $('c-ab-live').checked = c.ab_test;
  // `editable` comes from the server rather than being re-derived here, which
  // is how the two ended up disagreeing about paused campaigns in the first
  // place. A running campaign's settings are the ones its queue was built from,
  // so its controls go inert rather than failing with a 409 after the click.
  const editable = c.editable;
  const why = editable ? '' : `A ${c.state} campaign cannot be edited`;
  for (const id of ['c-ab-live', 'c-template', 'c-rename']) {
    $(id).disabled = !editable;
    $(id).title = why;
  }
  $('c-delete').disabled = c.state !== 'draft' || c.progress.sent > 0;
  $('c-delete').title = c.state !== 'draft'
    ? 'Only a draft can be deleted. Stop it instead - a campaign that has run is part of the record.'
    : (c.progress.sent > 0 ? 'This campaign has sent; deleting it would break the send log.' : '');
  renderRotation('c-ab-live-panel', c.ab_test);
  renderStatus(c);
  renderReport(c);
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

const STATE_WORD = {
  draft: 'Draft', queued: 'Waiting to start', running: 'Sending',
  paused: 'Paused', done: 'Finished', stopped: 'Stopped',
};

/* Where this campaign stands, and the one action that moves it.
 *
 * A campaign pauses *itself* on a bounce spike, an SMTP auth failure, a
 * template that will not render or a missing schedule. `service.pause` writes
 * that reason to `last_error` and it has always been in this payload - the
 * screen simply never rendered it, so a campaign that stopped itself at 3am
 * said "paused" and nothing more.
 *
 * The reason is also what distinguishes the two kinds of pause: the API pauses
 * with no reason, so empty means you did it and set means the system did.
 *
 * No entrance animation. This renders on every poll of an approved campaign,
 * and a panel that animates itself in several times a minute stops being
 * information and becomes an irritant.
 */
function renderStatus(c) {
  const node = $('c-status');
  if (!node) return;
  if (c.state === 'draft') { node.hidden = true; return; }
  node.hidden = false;

  const automatic = c.state === 'paused' && !!c.last_error;
  const p = c.progress;
  node.className = `mt-3 status-strip status-${c.state}${automatic ? ' status-attn' : ''}`;
  node.replaceChildren(
    el('div', { className: 'status-head' },
      el('span', { className: `tag ${c.state}` }, STATE_WORD[c.state] || c.state),
      el('span', {}, `${p.sent} sent · ${p.pending} to go`
        + (p.failed ? ` · ${p.failed} failed` : '')
        + (p.skipped ? ` · ${p.skipped} skipped` : '')),
      c.dry_run ? el('span', { className: 'tag' }, 'dry run') : ''),
    // The line that was missing entirely.
    c.state === 'paused'
      ? el('p', { className: automatic ? 'bad' : 'note' },
          automatic
            ? `Paused automatically: ${c.last_error}`
            : 'Paused by you. Nothing is being sent.')
      : '',
    c.state === 'paused'
      ? el('p', { className: 'note' },
          'You can change anything below while it is paused — recipients, message, '
          + 'schedule. Resume re-checks every message before sending starts again.')
      : '',
    c.last_error && c.state !== 'paused'
      ? el('p', { className: 'note' }, c.last_error) : '',
  );
}

/* What a finished campaign produced.
 *
 * A campaign was modelled as a thing that runs - it carries `approved_at` and
 * `finished_at` and had no notion of a result, so the screen could report queue
 * mechanics and nothing else. These are the numbers the results notification
 * quotes, read from the same endpoint so the two cannot drift.
 *
 * Only for a campaign that has ended: a report on one still sending is a
 * half-answer that invites a decision on incomplete information.
 */
async function renderReport(c) {
  const node = $('c-report');
  if (!node) return;
  if (!['done', 'stopped'].includes(c.state)) { node.hidden = true; return; }

  const r = await api(`/campaigns/${c.id}/report`);
  node.hidden = false;
  node.className = 'mt-3 panel-inset';

  const rows = (r.variants || []).filter((v) => v.sent);
  node.replaceChildren(
    el('h3', { style: 'margin:0 0 8px;font-size:var(--t-body)' },
       `Results — ${STATE_WORD[c.state] || c.state}`),
    el('div', { className: 'grid' },
      stat(r.sent.toLocaleString(), 'sent'),
      stat(r.replied.toLocaleString(), 'replies'),
      stat(`${(r.reply_rate * 100).toFixed(1)}%`, 'reply rate'),
      stat(r.bounced.toLocaleString(), 'bounced'),
      stat(r.days || '—', r.days === 1 ? 'day' : 'days'),
    ),
    // Replies keep arriving after a campaign ends, so a rate read the day it
    // finished is not the rate it earned. Saying so beats quoting it flatly.
    r.replied === 0 && r.sent
      ? el('p', { className: 'note mt-2' },
          'No replies yet. They usually take several days — the rate above is '
          + 'not final.')
      : '',
    r.followups.scheduled
      ? el('p', { className: 'note mt-2' },
          `${r.followups.scheduled} follow-up(s) still scheduled, `
          + `${r.followups.sent} sent, ${r.followups.cancelled} cancelled.`)
      : '',
    rows.length > 1
      ? el('div', { className: 'wide-scroll mt-3' }, el('table', {},
          el('thead', {}, el('tr', {},
            ...['Message', 'Variant', 'Sent', 'Replies', 'Rate'].map((h) => el('th', {}, h)))),
          el('tbody', {}, ...rows.map((v) => el('tr', {},
            el('td', {}, v.template),
            el('td', { className: 'note' }, v.variant),
            el('td', {}, v.sent),
            el('td', {}, v.replied),
            el('td', {}, `${(v.reply_rate * 100).toFixed(1)}%`))))))
      : '',
  );
}

/* The four build steps have a real dependency order that the backend already
 * enforces on approval. The UI used to render them as four always-enabled
 * panels, so the way to discover that order was to click Approve and read the
 * rejection. Each step now reports its own state and locks with the reason
 * until the step before it is satisfied.
 *
 * Derived entirely from the campaign payload the screen already fetches - this
 * is the same truth `check_approval` uses server-side, not a second copy of the
 * rules that could drift from it.
 */
function gateSteps(c) {
  const steps = [
    {
      n: 1,
      done: c.selections.length > 0 && c.queue_fresh,
      lock: '',
      state: c.selections.length === 0
        ? 'nothing chosen yet'
        : c.queue_fresh
          ? `${c.progress.pending} ready to send`
          : 'out of date - build the send list again',
    },
    {
      n: 2,
      done: c.previewed,
      lock: c.selections.length === 0
        ? 'Choose recipients first. A preview renders against real addresses from your selection.'
        : '',
      state: c.previewed ? 'preview generated' : 'not previewed',
    },
    {
      n: 3,
      done: !!c.schedule,
      lock: c.previewed ? '' : 'Generate a preview first, so the plan is for a message you have seen.',
      state: c.schedule
        ? `${c.schedule.daily_quota}/day, ${c.schedule.window_start} to ${c.schedule.window_end}`
        : 'no schedule set',
    },
    {
      n: 4,
      done: ['running', 'queued', 'done'].includes(c.state),
      lock: !c.schedule ? 'Set a schedule first.' : '',
      state: c.state === 'draft' ? 'not approved' : `campaign is ${c.state}`,
    },
  ];

  // A campaign that has run is locked wholesale, whatever its individual steps
  // say - except when paused, which is the state you enter *because* something
  // needs changing.
  const frozen = !c.editable
    ? `This campaign is ${c.state}. ${c.state === 'running' || c.state === 'queued'
        ? 'Pause it to change anything here.'
        : 'Clone it into a new draft to change anything here.'}`
    : '';

  for (const s of steps) {
    const panel = $(`step-${s.n}`);
    const lock = $(`step-${s.n}-lock`);
    if (!panel || !lock) continue;

    const locked = frozen || s.lock;
    panel.classList.toggle('done', s.done);
    panel.classList.toggle('locked', !!locked);
    // The first step that is neither done nor locked is where the work is.
    panel.classList.toggle('current', !s.done && !locked);

    lock.hidden = !locked;
    lock.textContent = locked;
    // inert removes the whole subtree from tab order and pointer events, so a
    // locked step cannot be reached by keyboard either. Visually dimming it
    // while leaving it operable is the failure this replaces - and un-locking a
    // paused campaign has to go back through the same mechanism, or the steps
    // become visually live and keyboard-unreachable.
    panel.querySelector('.step-body').inert = !!locked;

    $(`step-${s.n}-state`).textContent = s.state;
  }

  // Step 4 approves a draft and resumes a paused campaign: the same gates, a
  // different verb and a different endpoint.
  const paused = c.state === 'paused';
  $('a-approve').textContent = paused ? 'Resume sending' : 'Approve and start';
  $('a-confirm').closest('div').hidden = paused;

  lifecycleControls(c);
}

/* One boolean used to gate Pause, Resume and Stop together - a single membership
   test over running, queued and done.

   `paused` was not in it, so the moment a campaign paused, Resume went grey -
   in the one state where it is the only useful action - and Stop with it. And
   `done` *was* in it, so all three were live on a finished campaign, where all
   three either 409 or do nothing.

   Each control now answers for itself, and a disabled one says why on hover
   rather than being silently grey. */
function lifecycleControls(c) {
  const gates = {
    'c-pause': {
      on: ['running', 'queued'].includes(c.state),
      why: c.state === 'paused' ? 'Already paused' : `A ${c.state} campaign cannot be paused`,
    },
    'c-resume': {
      on: c.state === 'paused',
      why: `Only a paused campaign can be resumed - this one is ${c.state}`,
    },
    'c-stop': {
      on: !['done', 'stopped', 'draft'].includes(c.state),
      why: c.state === 'draft'
        ? 'Nothing to stop yet - this campaign has not been approved'
        : `Already ${c.state}`,
    },
    'c-clone': { on: true, why: '' },
  };
  for (const [id, gate] of Object.entries(gates)) {
    const node = $(id);
    if (!node) continue;
    node.disabled = !gate.on;
    node.title = gate.on ? '' : gate.why;
  }

  $('c-lifecycle-hint').textContent = {
    draft: 'These act on a campaign once it has been approved. '
         + 'Clone copies the setup into a fresh draft.',
    paused: 'Paused campaigns can be edited in full above. Resume re-checks every '
          + 'message before sending starts again.',
    running: 'Pause holds it and lets you edit it. Stop ends it and releases its addresses.',
    queued: 'Waiting its turn. Pause it to edit it before it starts.',
    done: 'This campaign has finished. Clone it to run the same setup again.',
    stopped: 'This campaign was stopped. Clone it to run the same setup again.',
  }[c.state] || '';
}

onClick('c-goto-recipients', () => show('recipients'));
onClick('c-goto-message', () => show('templates'));

$('c-select').onchange = guard(async (e) => {
  rememberCampaign(e.target.value ? Number(e.target.value) : null);
  renderSelection();
  return loadCampaignDetail();
});

$('c-form').onsubmit = guard(submitting($('c-create'), async (event) => {
  event.preventDefault();
  const name = $('c-name').value.trim();
  clearFieldError('c-name');
  if (!name) return fieldError('c-name', 'Give the campaign a name.');
  const campaign = await api('/campaigns', {
    method: 'POST',
    body: {
      name,
      template_id: Number($('c-template').value) || null,
      dry_run: $('c-dry').checked,
      ab_test: $('c-ab').checked,
    },
  });
  rememberCampaign(campaign.id);
  $('c-name').value = '';
  toast(`Created campaign #${campaign.id}`);
  loadCampaigns();
}, 'Creating…'));

onClick('c-rename', async () => {
  const current = state.campaigns?.find((c) => c.id === state.campaignId);
  if (!current) return toast('Pick a campaign first', 'warn');
  const name = prompt('Rename this campaign to:', current.name);
  if (name === null || !name.trim()) return;
  await api(`/campaigns/${current.id}`, { method: 'PATCH', body: { name: name.trim() } });
  toast('Renamed.');
  loadCampaigns();
}, { busy: 'Renaming…' });

onClick('c-clone-top', async () => {
  if (!requireCampaign()) return;
  const clone = await api(`/campaigns/${state.campaignId}/clone`, { method: 'POST', body: {} });
  rememberCampaign(clone.id);
  toast(`Copied into draft #${clone.id}. Selection and schedule came with it.`, 'ok', 9000);
  loadCampaigns();
}, { busy: 'Copying…' });

onClick('c-delete', async () => {
  const current = state.campaigns?.find((c) => c.id === state.campaignId);
  if (!current) return toast('Pick a campaign first', 'warn');
  if (!confirm(`Delete campaign #${current.id} '${current.name}'? This cannot be undone.`)) return;
  await api(`/campaigns/${current.id}`, { method: 'DELETE' });
  rememberCampaign(null);
  toast(`Campaign #${current.id} deleted.`);
  loadCampaigns();
}, { busy: 'Deleting…' });

/* The template and the rotation flag are now edited where they are shown, not
   smuggled into the preview request. Both reopen the preview and queue gates
   server-side, which the step rail then reflects on the reload. */
$('c-template').onchange = guard(submitting($('c-template'), async (event) => {
  if (!state.campaignId || !event.target.value) return;
  await api(`/campaigns/${state.campaignId}`, {
    method: 'PATCH', body: { template_id: Number(event.target.value) },
  });
  toast('Message changed. Generate a preview of the new wording.', 'warn', 8000);
  return loadCampaignDetail();
}, ''));

$('c-ab-live').onchange = guard(submitting($('c-ab-live'), async (event) => {
  if (!state.campaignId) return;
  await api(`/campaigns/${state.campaignId}`, {
    method: 'PATCH', body: { ab_test: event.target.checked },
  });
  return loadCampaignDetail();
}, ''));

$('c-ab').onchange = () => renderRotation('c-ab-panel', $('c-ab').checked);

/* What "rotate" actually means, listed. `_variants` rotates through every
   active initial message - not two - so the old "A/B test both variants" label
   was already an overstatement and became simply false the moment a third one
   could be created. Every number here is already computed for the Stats page. */
function renderRotation(slot, on) {
  const node = $(slot);
  if (!node) return;
  node.hidden = !on;
  if (!on) return;
  const initial = (state.templates || []).filter((t) => t.step === 0 && t.active);
  const rates = state.variantRates || {};
  if (!initial.length) {
    node.replaceChildren(el('p', { className: 'bad' },
      'No active initial message. Switch one on under Message, or this campaign '
      + 'has nothing to send.'));
    return;
  }
  node.replaceChildren(
    el('p', { className: 'note' },
      `Rotating through ${initial.length} initial message`
      + `${initial.length === 1 ? '' : 's'}, one after another down the send list.`),
    el('div', { className: 'wide-scroll mt-2' }, el('table', {},
      el('thead', {}, el('tr', {},
        ...['Message', 'Variant', 'Approval', 'Sent', 'Replies', 'Rate'].map((h) =>
          el('th', {}, h)))),
      el('tbody', {}, ...initial.map((t) => {
        const stat = rates[`${t.name}|${t.variant}`] || {};
        return el('tr', {},
          el('td', {}, t.name),
          el('td', { className: 'note' }, t.variant),
          el('td', {}, el('span', { className: `pill pill-${t.approval.state}` },
            APPROVAL_LABEL[t.approval.state])),
          el('td', { className: 'note' }, String(stat.sent ?? 0)),
          el('td', { className: 'note' }, String(stat.replied ?? 0)),
          el('td', { className: 'note' },
            stat.sent ? `${((stat.replied / stat.sent) * 100).toFixed(1)}%` : '—'));
      })))),
    initial.every((t) => t.approval.usable)
      ? el('p', { className: 'ok note mt-2' }, 'All approved — this campaign can be approved.')
      : el('p', { className: 'bad mt-2' },
          'Every message above must be approved before this campaign can start. '
          + 'Switch off the ones you do not want to send.'),
  );
}

onClick('c-clear-selection', async () => {
  if (!requireCampaign()) return;
  await api(`/campaigns/${state.campaignId}/selection`, { method: 'DELETE' });
  toast('Selection cleared');
  loadCampaignDetail();
}, { busy: 'Clearing…' });

onClick('c-build-queue', async () => {
  if (!requireCampaign()) return;
  const result = await api(`/campaigns/${state.campaignId}/queue`, { method: 'POST' });
  toast(`Send list built: ${result.queued.toLocaleString()} queued`
        + summarySkips(result)
        + (result.isp_exempt ? ` · ${result.isp_exempt} kept at shared providers` : ''),
        'ok', 14000);
  loadCampaignDetail();
}, { busy: 'Building…' });

onClick('c-preview', async () => {
  if (!requireCampaign()) return;
  try {
    const result = await api(`/campaigns/${state.campaignId}/preview`, {
      method: 'POST', body: {},
    });
    // Every message the campaign will send, not just the first. Follow-ups used
    // to go out having been seen by nobody, because the preview rendered step 0
    // and the schedule sent steps 1 and 2 weeks later.
    const messages = result.messages || [];
    $('c-preview-out').replaceChildren(
      result.attachment_warning
        ? el('p', { className: 'bad' }, result.attachment_warning)
        : el('p', { className: 'ok note' }, `CV attached: ${result.attachment}`),
      el('p', { className: 'note mt-2' },
         `${messages.length} message${messages.length === 1 ? '' : 's'} will go out to each `
         + 'recipient over the life of this campaign. All of them are below, rendered '
         + 'against real addresses from your selection and written to data/preview/.'),
      ...messages.map((m, i) => el('details', { className: 'msg', open: i === 0 },
        el('summary', {},
          el('strong', {}, m.name),
          el('span', { className: 'note' }, `  ${m.kind} · variant ${m.variant} · ${m.when}`),
          el('span', { className: `pill pill-${m.approval}` }, APPROVAL_LABEL[m.approval])),
        ...m.samples.map((s) => el('div', { className: 'mt-3' },
          el('p', { className: 'note mono' }, `To: ${s.to}   Subject: ${s.subject}`),
          el('pre', {}, s.body))))),
    );
    const unread = messages.filter((m) => !m.usable).map((m) => m.name);
    toast(unread.length
      ? `Preview written. ${unread.length} of these is not approved yet `
        + `(${unread.join(', ')}) — read it on the Message tab and approve it.`
      : 'Preview written to data/preview/. Every message is approved.',
      unread.length ? 'warn' : 'ok', 12000);
    loadCampaignDetail();
  } catch (error) { toast(error.message, 'bad', 9000); }
}, { busy: 'Rendering…' });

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
      // Offers, not complaints, so they are not styled as warnings and they
      // carry the button that acts on them - the weekday value is computed by
      // the backend, so accepting cannot disagree with what was promised.
      ...(plan.suggestions || []).map((s) => el('div', { className: 'suggestion' },
        el('span', {}, s.text),
        el('button', {
          className: 'small',
          onclick: () => { $('s-days').value = s.weekdays; $('s-apply').click(); },
        }, 'Add weekends'))),
    );
  } catch (error) {
    $('s-plan').replaceChildren(el('p', { className: 'bad' }, error.message));
  }
}, { busy: 'Applying…' });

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

/** Whether this campaign is a draft waiting to start or a paused one waiting to
    continue. The gates are the same either way - `check_resume` and
    `check_approval` share one list server-side - so only the endpoint and the
    words change. */
function pausedCampaign() {
  return state.campaigns?.find((c) => c.id === state.campaignId)?.state === 'paused';
}

function showReadiness(check, resuming) {
  $('a-out').replaceChildren(
    el('p', {}, check.ok
      ? el('span', { className: 'ok' },
          resuming
            ? `Ready to resume — ${check.total} still to send.`
            : `Ready — ${check.total} recipients. ${check.confirmation_hint || ''}`)
      : el('span', { className: 'bad' },
          resuming ? 'Cannot resume yet:' : 'Not ready:')),
    ...check.problems.map((p) => el('p', { className: 'bad' }, `x ${p}`)),
    ...check.warnings.map((w) => el('p', { className: 'warn' }, `! ${w}`)),
  );
}

onClick('a-check', async () => {
  if (!requireCampaign()) return;
  const resuming = pausedCampaign();
  const path = resuming
    ? `/campaigns/${state.campaignId}/resume-check`
    : `/campaigns/${state.campaignId}/approval`;
  showReadiness(await api(path), resuming);
}, { busy: 'Checking…' });

onClick('a-approve', async () => {
  if (!requireCampaign()) return;
  // Resuming a paused campaign is a second approval, not a state flip: it runs
  // the same gates, and a refusal is a list of reasons. Those belong at the
  // button, not in a toast that leaves after five seconds.
  const resuming = pausedCampaign();
  try {
    if (resuming) {
      const result = await api(`/campaigns/${state.campaignId}/resume`, { method: 'POST' });
      $('a-out').replaceChildren(
        el('p', { className: 'ok' }, `Resumed — ${result.total} still to send.`));
      toast(`Resumed — ${result.total} still to send`, 'ok', 8000);
    } else {
      const result = await api(`/campaigns/${state.campaignId}/approve`, {
        method: 'POST', body: { confirmation: $('a-confirm').value },
      });
      toast(`Approved — ${result.total} recipients queued`);
    }
    askToInterrupt();
    loadCampaigns();
  } catch (error) {
    showReadiness(
      { ok: false, total: 0, problems: String(error.message).split('; '), warnings: [] },
      resuming);
    toast(resuming ? 'Cannot resume yet — see the reasons above.' : error.message,
          'bad', 12000);
  }
}, { busy: 'Working…' });

onClick('c-clone', async () => {
  if (!requireCampaign()) return;
  const clone = await api(`/campaigns/${state.campaignId}/clone`, { method: 'POST', body: {} });
  rememberCampaign(clone.id);
  toast(`Cloned into draft #${clone.id} — edit and approve it as usual`);
  await loadCampaigns();
}, { busy: 'Copying…' });

/* Pause, then unlock the rail and put you at the top of it. The supported way
   to change a running campaign was documented and nowhere on the screen, so the
   discoverable answer to "this is sending at the wrong hours" was Stop. */
onClick('c-pause-edit', async () => {
  if (!requireCampaign()) return;
  await api(`/campaigns/${state.campaignId}/pause`, { method: 'POST' });
  await loadCampaigns();
  $('step-1')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  toast('Paused. Change anything you like, then Resume — it re-checks every '
        + 'message before sending starts again.', 'ok', 12000);
}, { busy: 'Pausing…' });

for (const [id, action] of [['c-pause', 'pause'], ['c-resume', 'resume'], ['c-stop', 'stop']]) {
  onClick(id, async () => {
    if (!requireCampaign()) return;
    const result = await api(`/campaigns/${state.campaignId}/${action}`, { method: 'POST' });
    toast(`Campaign is now ${result.state}`
          + (action === 'resume' ? ` — ${result.total} still to send` : ''));
    await loadCampaigns();
  }, { busy: '…' });
}

onClick('kill', async () => {
  if (!confirm('Stop every campaign immediately?')) return;
  const result = await api('/kill', { method: 'POST', body: { reason: 'stopped from the UI' } });
  toast(`Stopped ${result.stopped} campaign(s)`, 'warn');
  loadDashboard();
}, { busy: 'Stopping…' });

/* ----------------------------------------------------------------- triage */

let suspectPage = 1;

async function loadSuspects() {
  const reason = $('sus-reason').value;
  const params = new URLSearchParams({ page: suspectPage, per_page: '100' });
  if (reason === '__all__') params.set('include_unrecoverable', 'true');
  else if (reason.startsWith('decided:')) params.set('decided', reason.split(':')[1]);
  else if (reason) params.set('reason', reason);

  const data = await api(`/recipients/suspects?${params}`);
  state.triageView = data.decided || '';

  // Rebuilt on every load rather than once: the reviewed counts change as you
  // work, and an option reading "Dropped (0)" after you have dropped forty is
  // worse than no option at all.
  const keep = $('sus-reason').value;
  const reviewed = data.reviewed || { dropped: 0, kept: 0, fixed: 0, total: 0 };
  $('sus-reason').replaceChildren(
    el('optgroup', { label: 'Still to review' },
      el('option', { value: '' }, `Needs a decision (${data.actionable})`),
      ...data.breakdown.filter((b) => b.recoverable).map((b) =>
        el('option', { value: b.reason === 'repaired' ? '' : b.reason },
           `${b.reason} (${b.count})`)),
      el('option', { value: '__all__' },
         `Everything, including ${data.unrecoverable} unrecoverable`)),
    // Reviewed addresses were unreachable once decided: dropping one removed it
    // from the only screen that listed it, so a mis-drop could not be found
    // again. These views are how you get back to them.
    el('optgroup', { label: 'Already reviewed' },
      el('option', { value: 'decided:dropped' }, `Dropped (${reviewed.dropped})`),
      el('option', { value: 'decided:fixed' }, `Corrected (${reviewed.fixed})`),
      el('option', { value: 'decided:kept' }, `Kept (${reviewed.kept})`),
      el('option', { value: 'decided:any' }, `Everything reviewed (${reviewed.total})`)),
  );
  $('sus-reason').value = keep;
  if (!triageStart) triageStart = data.actionable;
  updateTriageProgress();
  $('sus-summary').replaceChildren(...(state.triageView
    ? [
        el('div', {}, `${data.total.toLocaleString()} already reviewed`),
        el('div', { className: 'note' },
          'Edit any address and press Enter to save it, or bring a row back into '
          + 'the undecided list.'),
      ]
    : [
        el('div', {}, `${data.actionable.toLocaleString()} worth reviewing`),
        el('div', { className: 'note' },
          `${data.unrecoverable.toLocaleString()} unrecoverable: the domain was truncated `
          + 'inside the source PDF, so nothing can fix these.'),
      ]));
  $('sus-page').textContent = data.total
    ? `page ${suspectPage} of ${data.pages} · ${data.total.toLocaleString()} shown`
    : 'nothing here';
  $('sus-prev').disabled = suspectPage <= 1;
  $('sus-next').disabled = suspectPage >= data.pages;
  $('sus-why').textContent = state.triageView ? 'Decision' : 'Why';

  if (!data.recipients.length) {
    $('sus-body').replaceChildren(el('tr', {}, el('td', { colSpan: 5 },
      emptyState('i-check',
        state.triageView ? 'Nothing reviewed in this category yet' : 'Triage is clear',
        state.triageView
          ? 'Decisions you make in the undecided list show up here, and can be undone.'
          : 'Every address the extractor was unsure about has been dealt with.'))));
    return;
  }

  $('sus-body').replaceChildren(...data.recipients.map((r) => suspectRow(r)));
  focusRow(0);
}

/* One row, built so the whole decision can be made from the keyboard.
 *
 * There are 3,245 of these. At three mouse movements and a full table reload
 * per decision, that is not a screen anyone finishes; it is why the pile is
 * still 3,245. The row keeps its own element so a decision can remove just that
 * row instead of re-fetching a hundred of them.
 */
function suspectRow(r) {
  const fixed = el('input', {
    value: r.email, className: 'mono', style: 'width:100%',
    'aria-label': `Address for ${r.raw || r.email}. Edit it and press Enter to save.`,
    title: 'Edit the address and press Enter, or use Save fix.',
  });
  const reviewed = !!r.triage_decision;

  // A reviewed row offers the way back rather than the same three choices it
  // has already been given. The address stays editable in every view: correcting
  // a typo in a correction was previously impossible.
  const actions = reviewed
    ? [
        el('button', {
          className: 'primary',
          onclick: rowAction(() => decide(row, r.id, 'restore'), '…'),
          title: 'Put this back into the list as undecided',
        }, r.triage_decision === 'dropped' ? 'Bring back' : 'Undo decision'),
        el('button', { onclick: rowAction(() => decide(row, r.id, 'fix', fixed.value), '…') },
          'Save fix'),
      ]
    : [
        el('button', { onclick: rowAction(() => decide(row, r.id, 'approve'), '…') }, 'Keep'),
        el('button', { onclick: rowAction(() => decide(row, r.id, 'fix', fixed.value), '…') },
          'Save fix'),
        el('button', {
          className: 'danger', onclick: rowAction(() => decide(row, r.id, 'reject'), '…'),
        }, 'Drop'),
      ];

  const row = el('tr', { tabIndex: -1 },
    el('td', { className: 'mono note' }, r.raw || '-'),
    el('td', {}, fixed),
    el('td', { className: 'note' },
      reviewed
        ? el('span', { className: `tag ${r.triage_decision === 'dropped' ? 'suspect' : 'clean'}` },
             r.triage_decision)
        : (r.suspect_reason || r.repair_rule || '-')),
    el('td', { className: 'note' }, r.source),
    el('td', { className: 'triage-actions' }, ...actions));

  // Enter in the field means "this is the right address", which is the same
  // decision as Save fix. Typing then reaching for the mouse is the slow path.
  fixed.onkeydown = (event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      guard(() => decide(row, r.id, 'fix', fixed.value))();
    }
  };
  row.dataset.id = r.id;
  row.dataset.reviewed = reviewed ? '1' : '';
  return row;
}

const TRIAGE_KEYS = { k: 'approve', d: 'reject', f: 'fix' };

/* Keyboard handling lives on the table, not the document, so the shortcuts
   exist only while Triage is the focused work and cannot fire while the user is
   typing into a filter somewhere else. */
$('sus-body').closest('table').onkeydown = (event) => {
  const row = event.target.closest('tr');
  if (!row) return;

  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    const rows = [...$('sus-body').children];
    const next = rows.indexOf(row) + (event.key === 'ArrowDown' ? 1 : -1);
    focusRow(Math.max(0, Math.min(rows.length - 1, next)));
    return;
  }
  // Letter shortcuts are ignored while typing a correction, or the first letter
  // of a fixed address would drop the row.
  if (event.target.tagName === 'INPUT') return;
  // A reviewed row has one shortcut, and it is not one that could destroy the
  // decision again: K and D do nothing here.
  const decision = row.dataset.reviewed
    ? (event.key.toLowerCase() === 'r' ? 'restore' : null)
    : TRIAGE_KEYS[event.key.toLowerCase()];
  if (!decision) return;
  event.preventDefault();
  const input = row.querySelector('input');
  guard(() => decide(row, Number(row.dataset.id), decision, input ? input.value : ''))();
};

function focusRow(index) {
  const rows = [...$('sus-body').children];
  rows.forEach((r, i) => r.classList.toggle('focused', i === index));
  rows[index]?.focus({ preventScroll: false });
}

/* Triage decisions are also driven by single keypresses - K, D, F, R - so
   locking the buttons is not enough: holding a key repeats it, and each repeat
   is another POST for a row whose decision has already been taken. The guard
   lives in the function every path goes through rather than on any one control. */
let deciding = false;

async function decide(row, id, decision, corrected = '') {
  if (deciding) return;
  deciding = true;
  try {
    return await decideOnce(row, id, decision, corrected);
  } finally {
    deciding = false;
  }
}

async function decideOnce(row, id, decision, corrected = '') {
  const rows = [...$('sus-body').children];
  const index = rows.indexOf(row);
  let result;
  try {
    result = await api(`/recipients/${id}/triage`, {
      method: 'POST', body: { decision, corrected_email: corrected },
    });
  } catch (error) {
    // Restoring can be refused for a good reason - the address opted out, or is
    // on the blacklist - and that reason has to be readable, not a flash.
    toast(error.message, 'bad', decision === 'restore' ? 14000 : 6000);
    return;
  }
  if (decision === 'restore') {
    toast(`${result.email} is back in the list, undecided.`, 'ok');
  } else if (decision === 'fix') {
    // Accepting a correction marks the address clean, which makes it mailable.
    // Pressing Save on an unedited row looks like confirming and is how a
    // broken domain gets promoted into the send list.
    if (result.warning) toast(result.warning, 'warn', 15000);
    else toast(`Saved as ${result.email}`, 'ok');
  }
  // The row leaves and the next one takes focus, so a run of decisions is a run
  // of keypresses. Reloading the page of a hundred rows after each one, which is
  // what this did, put a network round trip between every judgement.
  row.remove();
  triageDone += 1;
  updateTriageProgress();
  const remaining = [...$('sus-body').children];
  if (!remaining.length) {
    suspectPage = 1;
    await loadSuspects();
    return;
  }
  focusRow(Math.min(index, remaining.length - 1));
}

/* Progress within this sitting. The absolute backlog barely moves across a
   session of fifty decisions, so a bar against 3,245 would look motionless and
   report the work as pointless. */
let triageDone = 0;
let triageStart = 0;

function updateTriageProgress() {
  const node = $('sus-progress');
  if (!node) return;
  const keys = state.triageView
    ? 'Edit any address and press Enter to save it. R brings a row back.'
    : 'Keys: K keep, F save the fix, D drop, arrows to move. The address is editable in every row.';
  if (!triageDone) {
    node.replaceChildren(el('span', { className: 'note' }, keys));
    return;
  }
  const left = Math.max(0, triageStart - triageDone);
  node.replaceChildren(
    el('span', {}, `${triageDone} decided this session`),
    state.triageView
      ? el('span', { className: 'note' }, keys)
      : el('span', { className: 'note' }, `${left.toLocaleString()} still to review`));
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
  clearFieldError('t-name');
  clearFieldError('t-form');
  $('t-step-warn').hidden = true;
  if (!template) {
    // Every template deleted is a real state now that deleting exists, and an
    // editor bound to nothing would silently save into the void.
    $('t-form').hidden = true;
    $('t-approval').replaceChildren(el('p', { className: 'note' },
      'No messages yet. Press "+ New message" to write one.'));
    for (const id of ['t-duplicate', 't-delete', 't-render']) $(id).disabled = true;
    return;
  }
  $('t-form').hidden = false;
  for (const id of ['t-duplicate', 't-delete', 't-render']) $(id).disabled = false;
  $('t-select').value = String(template.id);
  $('t-name').value = template.name;
  $('t-step').value = String(template.step);
  $('t-variant').value = template.variant;
  $('t-active').checked = template.active;
  $('t-subject').value = template.subject;
  $('t-body').value = template.body;
  showApproval(template);
}

/* Field-level errors. `aria-invalid` and `aria-describedby` are what make the
   message reach a screen reader at the moment the field is focused, rather than
   flashing past in a corner of the page it never visits. */
function fieldError(id, message, kind = 'bad') {
  const input = $(id);
  const slot = $(`${id}-err`);
  if (slot) {
    slot.textContent = message;
    slot.hidden = !message;
    slot.classList.toggle('is-warn', kind === 'warn');
  }
  if (input && input.tagName !== 'P') {
    if (kind === 'warn' || !message) input.removeAttribute('aria-invalid');
    else input.setAttribute('aria-invalid', 'true');
    if (message && kind !== 'warn') input.focus();
  }
}

const clearFieldError = (id) => fieldError(id, '');

/* A starter that renders on the first save rather than a blank box: every
   variable in it is real, so "New" produces something you can send to yourself
   immediately and edit down. */
const STARTER_BODY = `Hello{% if company %} {{ company }} team{% endif %},

I'm {{ sender_name }}, looking for a {{ role }} role{% if company %} and I came \
across {{ company }}{% endif %}. My CV is attached.

Would you have twenty minutes for a call?

Best,
{{ sender_name }}
{{ reply_to }}
`;

/** A name nothing else is using, so New and Duplicate never collide with the
    unique constraint and hand you a 409 for a button press. */
function freeName(base) {
  const taken = new Set(state.templates.map((t) => t.name));
  if (!taken.has(base)) return base;
  for (let n = 2; n < 500; n += 1) if (!taken.has(`${base}_${n}`)) return `${base}_${n}`;
  return `${base}_${Date.now()}`;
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
      ...['Template', 'Kind', 'Variant', 'Active', 'State', 'Last tested'].map((h) =>
        el('th', {}, h)))),
    el('tbody', {}, ...state.templates.map((t) => el('tr', {},
      el('td', {}, t.name),
      el('td', { className: 'note' }, t.kind),
      el('td', { className: 'note' }, t.variant),
      // Visible per row rather than only on the one you have selected: which
      // messages are live is the thing that decides what a rotating campaign
      // must have approved.
      el('td', {}, t.active
        ? el('span', { className: 'tag clean' }, 'active')
        : el('span', { className: 'tag' }, 'off')),
      el('td', {}, el('span', { className: `pill pill-${t.approval.state}` },
        APPROVAL_LABEL[t.approval.state])),
      el('td', { className: 'note' },
        t.approval.test_sent_at ? ago(t.approval.test_sent_at) : 'never'))))));
}

$('t-select').onchange = showTemplate;

function currentTemplate() {
  return state.templates.find((t) => String(t.id) === $('t-select').value);
}

/** What the editor currently holds, as the API wants it. */
function templateBody() {
  return {
    name: $('t-name').value.trim(),
    subject: $('t-subject').value,
    body: $('t-body').value,
    variant: $('t-variant').value.trim() || 'a',
    step: Number($('t-step').value),
    active: $('t-active').checked,
  };
}

/** Route a 409/422 to the field that caused it. The API says which in words;
    matching on that is fragile, so only the two unambiguous cases are routed
    and everything else lands in the form-level slot next to the body. */
function showTemplateProblem(message) {
  if (/already exists/i.test(message)) fieldError('t-name', message);
  else fieldError('t-form', message);
}

onClick('t-new', async () => {
  const created = await api('/templates', {
    method: 'POST',
    body: {
      name: freeName('my_message'),
      subject: 'A quick note{% if company %} for {{ company }}{% endif %}',
      body: STARTER_BODY,
      variant: 'a',
      step: 0,
      active: false,
    },
  });
  await loadTemplates();
  $('t-select').value = String(created.id);
  showTemplate();
  $('t-name').select();
  toast('New message created, switched off. Write it, send it to yourself, '
        + 'approve it, then tick Active.', 'ok', 10000);
}, { busy: 'Creating…' });

onClick('t-duplicate', async () => {
  const template = currentTemplate();
  if (!template) return;
  const created = await api('/templates', {
    method: 'POST',
    body: {
      name: freeName(`${template.name}_copy`),
      subject: template.subject,
      body: template.body,
      variant: template.variant === 'a' ? 'b' : template.variant,
      step: template.step,
      active: false,
    },
  });
  await loadTemplates();
  $('t-select').value = String(created.id);
  showTemplate();
  $('t-name').select();
  toast(`Copied '${template.name}'. The copy is switched off and unapproved — `
        + 'it is a different message now.', 'ok', 10000);
}, { busy: 'Copying…' });

onClick('t-delete', async () => {
  const template = currentTemplate();
  if (!template) return;
  // Destructive, so it confirms; creation does not. The refusal reasons come
  // back from the API verbatim, because "it has sent 47 messages" is the useful
  // part and paraphrasing it here would let the two drift.
  if (!confirm(`Delete '${template.name}'? This cannot be undone.`)) return;
  try {
    await api(`/templates/${template.id}`, { method: 'DELETE' });
  } catch (error) {
    fieldError('t-form', error.message);
    throw error;
  }
  $('t-select').value = '';
  await loadTemplates();
  toast(`'${template.name}' deleted.`);
}, { busy: 'Deleting…' });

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
}, { busy: 'Sending…' });

onClick('t-approve', async () => {
  const template = currentTemplate();
  if (!template) return;
  await api(`/templates/${template.id}/approve`, { method: 'POST' });
  toast(`'${template.name}' approved — campaigns may use it.`, 'ok', 8000);
  await loadTemplates();
}, { busy: 'Approving…' });

onClick('t-revoke', async () => {
  const template = currentTemplate();
  if (!template) return;
  await api(`/templates/${template.id}/revoke`, { method: 'POST' });
  toast(`'${template.name}' withdrawn. Campaigns using it are blocked again.`, 'warn', 8000);
  await loadTemplates();
}, { busy: 'Withdrawing…' });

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
}, { busy: 'Rendering…' });

/* The whole editor is one form, so Enter in any field saves and the browser's
   own required-field handling is available. `novalidate` keeps the native
   bubble away - the messages below are better and stay on screen. */
$('t-form').onsubmit = guard(submitting($('t-save'), async (event) => {
  event.preventDefault();
  const template = currentTemplate();
  if (!template) return;
  const body = templateBody();

  clearFieldError('t-name');
  clearFieldError('t-form');
  if (!body.name) return fieldError('t-name', 'Give the message a name.');
  if (!body.subject.trim()) return fieldError('t-form', 'A message needs a subject.');
  if (!body.body.trim()) return fieldError('t-form', 'A message needs a body.');

  let saved;
  try {
    saved = await api(`/templates/${template.id}`, { method: 'PUT', body });
  } catch (error) {
    showTemplateProblem(error.message);
    throw error;
  }
  const changed = template.subject !== body.subject || template.body !== body.body;
  await loadTemplates();
  $('t-select').value = String(template.id);
  showTemplate();
  if (saved.warning) fieldError('t-step-warn', saved.warning, 'warn');
  toast(changed && template.approval.usable
    ? 'Saved. The wording changed, so approval was withdrawn — send it to '
      + 'yourself and approve it again.'
    : 'Saved. The next preview and every future send use this.',
    changed && template.approval.usable ? 'warn' : 'ok', 9000);
}, 'Saving…'));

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
        onclick: rowAction(async () => {
          const result = await api(`/blocklist/${encodeURIComponent(entry.pattern)}`,
            { method: 'DELETE' });
          toast(`Lifted — ${result.recipients_released} address(es) released`);
          await loadBlocklist();
        }, 'Lifting…'),
      }, 'Unblock')))));
}

$('b-form').onsubmit = guard(submitting($('b-add'), async (event) => {
  event.preventDefault();
  const pattern = $('b-pattern').value.trim();
  clearFieldError('b-pattern');
  if (!pattern) return fieldError('b-pattern', 'Enter an address or a domain.');
  let result;
  try {
    result = await api('/blocklist', {
      method: 'POST', body: { pattern, reason: $('b-reason').value.trim() },
    });
  } catch (error) {
    fieldError('b-pattern', error.message);
    throw error;
  }
  toast(`${result.pattern} blocked — ${result.recipients_blocked} address(es) removed from the list`);
  $('b-pattern').value = '';
  $('b-reason').value = '';
  await loadBlocklist();
}, 'Adding…'));

onClick('b-import', async () => {
  const result = await api('/blocklist/import', { method: 'POST' });
  toast(`Imported ${result.imported} new entries, blocking ${result.recipients_blocked}`);
  await loadBlocklist();
}, { busy: 'Importing…' });

/* ------------------------------------------------------------------ stats */

/** The Stats filters, as the query string the endpoint expects.

    `days=0` means all time and `step=-1` means any follow-up - with
    FOLLOWUP_DAYS=7,21 a follow-up is step 1 or 2, so it cannot be one number. */
function statsQuery() {
  const step = $('st-step').value;
  const params = new URLSearchParams({ days: $('st-period').value });
  if ($('st-campaign').value) params.set('campaign_id', $('st-campaign').value);
  if (step === '0') params.set('step', '0');
  if (step === 'followups') params.set('step', '-1');
  return params.toString();
}

/** What the numbers on screen actually cover, said out loud next to them, so a
    filtered screenshot cannot be mistaken for lifetime totals. */
function statsScope() {
  const campaign = $('st-campaign').selectedOptions[0]?.textContent || 'All campaigns';
  const period = $('st-period').selectedOptions[0]?.textContent || '';
  const step = $('st-step').value === '0' ? 'initial messages'
    : $('st-step').value === 'followups' ? 'follow-ups' : '';
  return `${campaign} · ${period}${step ? ` · ${step} only` : ''}`;
}

async function loadStats() {
  // One filtered payload for the whole screen. The two charts used to come from
  // /dashboard, which knows nothing about any filter - so narrowing the tables
  // would have left the charts above them showing everything, and the chart is
  // the more prominent of the two.
  const data = await api(`/stats?${statsQuery()}`);
  $('st-scope').textContent = statsScope();
  $('st-chart').replaceChildren(dailyChart(data.daily));
  $('st-variants').replaceChildren(variantChart(data.variants));
  $('st-funnel').replaceChildren(funnelChart(data));
  $('st-steps').replaceChildren(stepChart(data.by_step));
  $('st-source-chart').replaceChildren(sourceChart(data.by_source));
  $('st-cumulative').replaceChildren(
    cumulativeChart(data.daily, data.list_total));
  await showStatsCampaign();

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
    el('thead', {}, el('tr', {},
      el('th', {}, 'Source'), el('th', {}, 'Sent'),
      el('th', {}, 'Replies'), el('th', {}, 'Rate'))),
    el('tbody', {}, ...data.by_source.map((s) => el('tr', {},
      el('td', { className: 'note' }, s.source),
      el('td', {}, s.sent),
      el('td', {}, s.replied),
      el('td', {}, pct(s.reply_rate)))))));
}

/* The campaign's own status and controls, on the screen that reports on it.
   Rendered by the same two functions the campaign screen uses, so the two can
   never describe the same campaign differently. */
async function showStatsCampaign() {
  const id = Number($('st-campaign').value) || null;
  const status = $('st-status');
  const controls = $('st-controls');
  if (!id) {
    status.hidden = true;
    controls.hidden = true;
    return;
  }
  const campaign = await api(`/campaigns/${id}`);
  status.hidden = false;
  controls.hidden = false;

  // renderStatus writes into #c-status by id, so the markup is built here and
  // moved: one renderer, two places, no second copy of the rules.
  renderStatus(campaign);
  const built = $('c-status');
  status.className = built.className;
  status.replaceChildren(...built.cloneNode(true).childNodes);

  const gates = {
    'st-pause': ['running', 'queued'].includes(campaign.state),
    'st-resume': campaign.state === 'paused',
    'st-stop': !['done', 'stopped', 'draft'].includes(campaign.state),
  };
  for (const [control, on] of Object.entries(gates)) {
    $(control).disabled = !on;
    $(control).title = on ? '' : `A ${campaign.state} campaign cannot be ${
      control.split('-')[1]}d`;
  }
  $('st-lifecycle-hint').textContent = campaign.state === 'paused'
    ? 'Resume re-checks every message before sending starts again.'
    : `Campaign #${campaign.id} is ${campaign.state}.`;
}

for (const [id, action] of [['st-pause', 'pause'], ['st-resume', 'resume'], ['st-stop', 'stop']]) {
  onClick(id, async () => {
    const campaign = Number($('st-campaign').value) || null;
    if (!campaign) return;
    const result = await api(`/campaigns/${campaign}/${action}`, { method: 'POST' });
    toast(`Campaign is now ${result.state}`);
    return loadStats();
  }, { busy: '…' });
}

/* Filled from the campaign list rather than a second endpoint, and only once -
   re-running it on every Apply would reset the selection you just made. */
async function fillStatsCampaigns() {
  const select = $('st-campaign');
  if (select.options.length) return;
  const { campaigns } = await api('/campaigns');
  select.replaceChildren(
    el('option', { value: '' }, 'All campaigns'),
    ...campaigns.map((c) => el('option', { value: c.id },
      `#${c.id} ${c.name} (${c.state})`)));
}

$('st-form').onsubmit = guard(submitting($('st-apply'), async (event) => {
  event.preventDefault();
  return loadStats();
}, 'Loading…'));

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
  await loadSourceTable();
}

/* What extraction actually read. GET /sources has always carried this - the
   per-file counts, the errors, the SHA-256 duplicate detection - and the only
   place it surfaced was one line of text inside a dropdown. A file that failed
   to parse was invisible. */
async function loadSourceTable() {
  const data = await api('/sources');
  const node = $('set-sources');
  if (!node) return;
  if (!data.sources.length) {
    node.replaceChildren(emptyState('i-file', 'No files read yet',
      'Put your files in the inputs folder, then press Re-scan source files.'));
    return;
  }
  // A file that could not be parsed produces no rows, so it has no entry in
  // `sources` and used to be invisible. Listed first, because an unread file is
  // the most actionable thing on this screen.
  const unreadable = (data.unreadable || []).map((u) => el('tr', {},
    el('td', { className: 'mono' }, u.filename),
    el('td', {}, el('span', { className: 'tag suspect' }, 'unread')),
    el('td', { className: 'note' }, '-'),
    el('td', { className: 'note' }, '-'),
    el('td', { className: 'note' }, '-'),
    el('td', { className: 'bad note' }, u.error)));

  node.replaceChildren(el('table', {},
    el('thead', {}, el('tr', {},
      el('th', {}, 'File'), el('th', {}, 'Kind'), el('th', {}, 'Available'),
      el('th', {}, 'Suspect'), el('th', {}, 'Last read'), el('th', {}, 'Note'))),
    el('tbody', {}, ...unreadable, ...data.sources.map((s) => el('tr', {},
      el('td', { className: 'mono' }, s.filename),
      el('td', {}, el('span', { className: 'tag' }, s.kind || '?')),
      el('td', {}, (s.available ?? 0).toLocaleString()),
      el('td', { className: s.suspect ? 'warn' : 'note' }, (s.suspect ?? 0).toLocaleString()),
      // Recorded on every extraction since the first migration and shown
      // nowhere until now, so "is this file stale?" had no answer.
      el('td', { className: 'note' }, s.extracted_at ? ago(s.extracted_at) : '-'),
      el('td', { className: 'note' },
        s.error ? el('span', { className: 'bad' }, s.error)
          : s.duplicate_of ? `identical to ${s.duplicate_of}` : ''))))));
}

onClick('set-smtp', async () => {
  const result = await api('/smtp/verify', { method: 'POST' });
  toast(result.ok ? 'Gmail login works' : result.detail, result.ok ? 'ok' : 'bad', 12000);
}, { busy: 'Testing…' });

onClick('set-notify', async () => {
  const result = await api('/notify/test', { method: 'POST' });
  // Name the channels: with both email and WhatsApp configured, "sent" alone
  // does not say which one you should go and look at.
  const where = (result.configured || []).join(' + ') || 'nothing';
  toast(result.delivered ? `Sent via ${where} — go and look` : result.hint,
        result.delivered ? 'ok' : 'bad', 12000);
  await loadSettings();
}, { busy: 'Sending…' });

onClick('set-extract', async () => {
  await api('/sources/extract', { method: 'POST' });
  toast('Reading the source files.', 'warn', 4000);
  await watchExtraction();
}, { busy: 'Starting…' });

/* Poll until it finishes. The button used to be fire-and-forget with a toast
   guessing at the duration: no way to tell running from finished from crashed,
   and a file that failed to parse never surfaced anywhere. */
async function watchExtraction() {
  const button = $('set-extract');
  // innerHTML, not textContent: the button contains an icon, and swapping the
  // text alone would delete it and never bring it back.
  const label = button.innerHTML;
  button.disabled = true;
  button.textContent = 'Reading files...';
  try {
    for (let tick = 0; tick < 300; tick += 1) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      const status = await api('/sources/status');
      if (status.running) continue;
      if (status.error) {
        toast(`Extraction failed: ${status.error}`, 'bad', 20000);
      } else {
        const s = status.stats || {};
        toast(`Read ${s.sources ?? 0} files. ${(s.unique_sendable ?? 0).toLocaleString()} `
              + `usable addresses, ${s.suspect ?? 0} need triage.`, 'ok', 12000);
      }
      const bad = Object.keys(status.errors || {}).length;
      if (bad) toast(`${bad} file(s) could not be read. See Source files below.`, 'warn', 15000);
      await loadSettings();
      return;
    }
    toast('Extraction is taking unusually long. Check the container log.', 'warn', 15000);
  } finally {
    button.disabled = false;
    button.innerHTML = label;
  }
}

onClick('set-save-suppression', async () => {
  const result = await api('/suppression', {
    method: 'PUT', body: { content: $('set-suppression').value },
  });
  toast(`Saved ${result.entries} entries`);
}, { busy: 'Saving…' });

/* ------------------------------------------------------------------- boot */

/* The header indicator reports the sender, not the web server. "healthy" while
   the worker is stopped was true and useless: the page was up, the thing that
   sends email was not. */
function setHealth(cls, label, title) {
  const node = $('health');
  node.className = `livedot ${cls}`;
  node.title = title;
  node.replaceChildren(el('i', {}), el('span', {}, label));
}

async function pollHealth() {
  try {
    const health = await api('/health');
    const worker = health.worker.running;
    const ready = health.send_readiness.ready;
    if (!worker) {
      setHealth('down', 'worker stopped', 'The send worker is not running.');
    } else if (!health.database.ok) {
      setHealth('down', 'database', health.database.error || 'Database unreachable.');
    } else if (!ready) {
      setHealth('', 'not ready', health.send_readiness.problems.join('; '));
    } else {
      setHealth('up', 'sending', 'Worker running, credentials verified.');
    }
  } catch {
    setHealth('down', 'unreachable', 'The API did not respond.');
  }
}

/* Polling pauses while the tab is hidden. This runs for weeks in a background
   tab; four requests a minute for nobody is waste, and it made the container
   log unreadable. */
let pollTimer = null;
function startPolling() {
  stopPolling();
  pollHealth();
  pollTimer = setInterval(() => {
    pollHealth();
    if (state.view === 'dashboard') guard(loadDashboard)();
  }, 15000);
}
function stopPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = null;
}
document.addEventListener('visibilitychange', () => {
  document.hidden ? stopPolling() : startPolling();
});

startPolling();

// A refresh returns to the view you were on, and a link can point at one.
const initial = location.hash.slice(1);
show(VIEWS[initial] ? initial : 'dashboard');
window.addEventListener('hashchange', () => {
  const view = location.hash.slice(1);
  if (VIEWS[view] && view !== state.view) show(view);
});
