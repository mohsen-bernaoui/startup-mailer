import { guard, onClick } from '../core/actions.js';
import { api } from '../core/api.js';
import { $, el, showSkeletons, toast } from '../core/dom.js';
import { ago, bar, countdown, emptyState, line, pct, stat } from '../core/format.js';
import { connectStream } from '../core/stream.js';
import { dailyChart, statusChart } from '../lib/charts.js';
import { renderSetup } from './setup.js';
import { loadUpNext } from './upnext.js';

/* -------------------------------------------------------------- dashboard */

let dashboardPainted = false;

export async function loadDashboard() {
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
    // Every reply that arrived, not only the ones that moved a recipient to
    // `replied`. The headline above still counts people, so an out-of-office
    // cannot inflate the one number that says whether this is working - but it
    // appears here, because it did arrive and you asked to be told.
    //
    // Dated when they wrote. This used to show when *we* last wrote to them,
    // which is a different fact and the wrong one on a list of replies.
    replies.recent.length
      ? el('div', { className: 'mini' }, ...replies.recent.map((r) =>
          el('div', { title: r.subject || '' },
             el('span', { className: 'mono' }, r.email),
             el('span', { className: 'note' }, `  ${ago(r.received_at)}`))))
      : el('p', { className: 'note' }, 'None yet. They arrive as the inbox is scanned.'),
  );

  // The recent rate, not the lifetime one, decides the colour and the warning.
  // Lifetime is an average that includes the bad start: this list halved its
  // bounce rate in four days as the MX sweep landed and the headline still read
  // 6.2%, so the screen said "clean the list" about a problem already fixed.
  // It is also the number the guard reads, so the two now agree.
  const recent = bounces.recent_rate ?? bounces.rate;
  const pauses = bounces.pauses_at ?? 0.05;
  $('dash-bounces').replaceChildren(
    el('div', { className: `big ${recent > pauses ? 'bad' : ''}` }, bounces.total),
    el('div', { className: 'k' },
      `bounced · ${pct(recent)} over ${bounces.recent_days ?? 7} days`),
    el('div', { className: 'mini note' },
      el('div', {}, `${pct(bounces.rate)} lifetime`),
      el('div', {}, `${progress.blocked} blacklisted`),
      el('div', {}, `${progress.awaiting_triage} awaiting triage`),
      recent > pauses
        ? el('div', { className: 'bad' },
            `Above ${pct(pauses)} — sending pauses at this rate.`)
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
  // Follow-ups are not campaign work, and this panel could not say so. A paused
  // campaign leaves `active_campaign` null, which rendered as "Nothing running"
  // while the worker sent fifty follow-ups underneath it — they run before the
  // campaign check in `_tick` and are gated on the recipient, not on campaign
  // state. Two independent facts, now shown as two.
  // Named for what it is, not `followups` — that name is already taken above by
  // `followup_counts` (due today, scheduled, sent, cancelled), which the stat
  // block further down reads. Declaring it twice in one scope is a SyntaxError,
  // the module never parsed, and since app.js imports this one the whole console
  // went blank: every asset fetched, not one endpoint called.
  const followupSending = data.followups_sending || {};
  const alsoSending = followupSending.sent_today
    ? el('div', { className: 'mini' },
        el('div', { className: 'ok' },
          `Follow-ups: ${followupSending.sent_today} sent today`),
        el('div', { className: 'note' }, followupSending.note || ''))
    : '';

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
          // Dated, because it is a snapshot and was being read as a live
          // measurement. Campaign 9 sat for five days showing "bounce rate 6.3%
          // (10/159)" while the same check read 6/89 and would not have fired —
          // a paused campaign never reaches the guard again, so the sentence
          // stays frozen at the moment it was written.
          campaign.last_error
            ? el('p', { className: 'bad' }, `Paused: ${campaign.last_error}`,
                el('span', { className: 'note' },
                  '  — what it read when it paused, not what it reads now'))
            : '',
          campaign.variants.length > 1
            ? el('div', { className: 'mini note' }, ...campaign.variants.map((v) =>
                el('div', {}, `variant ${v.variant}: ${v.sent} sent, ` +
                              `${v.replied} replies (${pct(v.reply_rate)})`)))
            : '')
      : el('span', { className: 'note' },
          followupSending.sent_today
            ? 'No campaign running — follow-ups only.'
            : 'Nothing running.'),
    alsoSending,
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
    // The count, not just the channel name. A backend that is configured and
    // silently failing reads as "email · ok" otherwise, which is the most
    // misleading line the health block could show: a broken alert channel looks
    // exactly like a quiet week.
    line('Alerts',
      health.undelivered_alerts
        ? `${health.notify_backend} — ${health.undelivered_alerts} undelivered`
        : (health.notify_backend || 'none'),
      health.notify_backend !== 'none' && !health.undelivered_alerts),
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

