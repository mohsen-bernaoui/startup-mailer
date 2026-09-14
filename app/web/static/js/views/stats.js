import { guard, onClick, submitting } from '../core/actions.js';
import { api } from '../core/api.js';
import { $, el, setGate, toast } from '../core/dom.js';
import { pct, stat } from '../core/format.js';
import {
  attributionNote,
  beliefBar,
  bounceMxChart,
  bounceReasonChart,
  bounceSourceChart,
  cohortTable,
  controlChart,
  cumulativeChart,
  dailyChart,
  deliverabilityChart,
  driftChart,
  forecastChart,
  funnelChart,
  kindChart,
  lockedList,
  owedNote,
  replierList,
  replyCurveChart,
  replyMixChart,
  sourceChart,
  stepChart,
  variantChart,
} from '../lib/charts.js';
import { renderStatus } from './campaign/index.js';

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

export async function loadStats() {
  // One filtered payload for the whole screen. The two charts used to come from
  // /dashboard, which knows nothing about any filter - so narrowing the tables
  // would have left the charts above them showing everything, and the chart is
  // the more prominent of the two.
  const data = await api(`/stats?${statsQuery()}`);
  // The rate that pauses every campaign, from the server rather than a
  // number typed twice: a threshold the chart disagrees with is worse
  // than no threshold drawn at all.
  // The *sustained* line, not the hourly one. The chart plots a daily rate, and
  // labelling it with the hourly spike limit meant it drew a line at 20% that
  // nothing measured against a daily average would ever reach - so every day
  // looked safe while the number that actually stops a campaign went unplotted.
  const threshold = data.sustained_threshold ?? 0.05;
  $('st-scope').textContent = statsScope();
  $('st-chart').replaceChildren(dailyChart(data.daily));
  $('st-variants').replaceChildren(variantChart(data.variants));
  $('st-funnel').replaceChildren(funnelChart(data));
  // The campaign name is worth a column only when the filter is not already a
  // campaign - otherwise it repeats the same word down every row.
  const oneCampaign = Boolean(Number($('st-campaign').value));
  $('st-kinds').replaceChildren(kindChart(data.by_kind));
  $('st-reply-mix').replaceChildren(replyMixChart(data.by_reply_kind));
  $('st-attribution').replaceChildren(attributionNote(data.reply_attribution));
  $('st-repliers').replaceChildren(
    replierList(data.repliers, { withCampaign: !oneCampaign }));
  $('st-steps').replaceChildren(stepChart(data.by_step));
  // What kind of bounce problem this is, which the rate alone cannot say.
  $('st-bounce-reason').replaceChildren(bounceReasonChart(data.by_bounce_reason));
  $('st-bounce-mx').replaceChildren(bounceMxChart(data.by_bounce_mx));

  // The models. Computed server-side under the same three filters as every
  // count above, so the curve, the chart and the posterior describe exactly the
  // slice the tables do rather than quietly describing everything.
  const models = data.models || {};
  $('st-reply-curve').replaceChildren(replyCurveChart(models.reply_curve));
  $('st-owed').replaceChildren(owedNote(models.still_owed));
  $('st-belief').replaceChildren(beliefBar(models.reply_rate));
  $('st-control').replaceChildren(controlChart(models.bounce_control));
  $('st-drift').replaceChildren(driftChart(models.bounce_control));
  $('st-cohorts').replaceChildren(cohortTable(models.cohorts));
  $('st-locked').replaceChildren(lockedList(models.locked));
  $('st-source-chart').replaceChildren(sourceChart(data.by_source));
  $('st-bounce-source').replaceChildren(
    bounceSourceChart(data.by_source, threshold));
  $('st-deliverability').replaceChildren(
    deliverabilityChart(data.daily, threshold));
  // Only when there is something to answer. A panel explaining when a block
  // lifts, on a screen where nothing is blocked, is a worry the product invented
  // for itself.
  const forecast = data.forecast;
  $('st-forecast-panel').hidden = !forecast?.blocking_now;
  if (forecast?.blocking_now) {
    $('st-forecast').replaceChildren(forecastChart(forecast, threshold));
  }
  $('st-cumulative').replaceChildren(
    cumulativeChart(data.daily, data.list_total));
  await showStatsCampaign(forecast);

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
      ? el('table', { 'aria-label': 'Reply rate by template variant' },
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

  // The numbers, not a second drawing of them. This was a row of block
  // characters scaled to the busiest day, sitting directly under a real chart
  // of the same series - so the one thing the panel could add, the actual
  // figures, was the one thing it did not show. `capped` marks the days that
  // stopped because the allowance ran out rather than because the queue did,
  // which is the difference between a short day and a finished one.
  $('st-days').replaceChildren(el('table', { 'aria-label': 'Sending by day' },
    el('thead', {}, el('tr', {},
      el('th', {}, 'Day'), el('th', {}, 'Sent'), el('th', {}, 'Bounced'),
      el('th', {}, 'Replies'), el('th', {}, ''))),
    el('tbody', {}, ...(data.daily || [])
      .filter((d) => d.sent || d.bounced || d.replied)
      .reverse()
      .map((d) => el('tr', {},
        el('td', { className: 'mono' }, d.day),
        el('td', {}, d.sent),
        el('td', { className: d.bounced ? 'warn' : '' }, d.bounced || '-'),
        el('td', {}, d.replied || '-'),
        el('td', { className: 'note' }, d.capped ? 'daily cap reached' : ''))))));

  $('st-sources').replaceChildren(el('table', { 'aria-label': 'Results by source file' },
    el('thead', {}, el('tr', {},
      el('th', {}, 'Source'), el('th', {}, 'Sent'), el('th', {}, 'Replies'),
      el('th', {}, 'Reply rate'), el('th', {}, 'Bounced'), el('th', {}, 'Bounce rate'))),
    el('tbody', {}, ...data.by_source.map((row) => el('tr', {},
      el('td', { className: 'note' }, row.source),
      el('td', {}, row.sent),
      el('td', {}, row.replied),
      el('td', {}, pct(row.reply_rate)),
      el('td', { className: row.bounced ? 'warn' : '' }, row.bounced || '-'),
      el('td', { className: row.bounce_rate >= threshold ? 'warn' : '' },
         pct(row.bounce_rate)))))));
}

/* The campaign's own status and controls, on the screen that reports on it.
   Rendered by the same two functions the campaign screen uses, so the two can
   never describe the same campaign differently. */
async function showStatsCampaign(forecast) {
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
  // `setGate`, not `disabled` plus a `title`. A disabled element is out of the
  // tab order and `title` never appears on touch, so the reason was unreachable
  // for exactly the people who most need it. The campaign screen was corrected
  // and this copy was missed, which left the same three controls explaining
  // themselves on one screen and silent on the other.
  for (const [control, on] of Object.entries(gates)) {
    setGate($(control), on, `A ${campaign.state} campaign cannot be ${
      control.split('-')[1]}d`);
  }
  $('st-lifecycle-hint').textContent = lifecycleHint(campaign, forecast);
}

/* What pressing Resume will actually do, at the moment you are looking at it.
   Static text here said only that resume re-checks the message - true, and not
   the thing that decides it. While the guard is blocking, resuming costs a
   delivery attempt and stops again immediately, because the guard is re-checked
   after every attempt rather than after every send. */
function lifecycleHint(campaign, forecast) {
  if (campaign.state !== 'paused') return `Campaign #${campaign.id} is ${campaign.state}.`;
  if (!forecast?.blocking_now) {
    return 'Resume re-checks every message before sending starts again.';
  }
  if (!forecast.clears_at) {
    return 'The bounce rate is above the line, so resuming now stops again at the '
      + 'first delivery attempt. Clean the list — it does not come back under on its own.';
  }
  const at = new Date(forecast.clears_at);
  const day = at.toLocaleDateString(undefined, { weekday: 'long', day: 'numeric', month: 'short' });
  const time = `${String(at.getHours()).padStart(2, '0')}:${String(at.getMinutes()).padStart(2, '0')}`;
  return `The bounce rate is above the line until ${day} at ${time}. Resuming before `
    + 'then costs a delivery attempt and stops again straight away.';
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
export async function fillStatsCampaigns() {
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

