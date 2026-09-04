import { guard, onClick, submitting } from '../core/actions.js';
import { api } from '../core/api.js';
import { $, el, toast } from '../core/dom.js';
import { pct, stat } from '../core/format.js';
import { cumulativeChart, dailyChart, funnelChart, sourceChart, stepChart, variantChart } from '../lib/charts.js';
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
      ? el('table', { 'aria-label': 'Sends per day' },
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

  $('st-sources').replaceChildren(el('table', { 'aria-label': 'Results by source file' },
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

