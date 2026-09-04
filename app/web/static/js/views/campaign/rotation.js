import { onClick } from '../../core/actions.js';
import { api } from '../../core/api.js';
import { $, el, toast } from '../../core/dom.js';
import { requireCampaign, state } from '../../core/state.js';
import { refreshCampaign } from './refresh.js';
import { summarySkips } from './sources.js';
import { APPROVAL_LABEL } from '../templates.js';

export function renderRotation(slot, on) {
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
    el('div', { className: 'wide-scroll mt-2' }, el('table', { 'aria-label': 'Messages in rotation' },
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
  refreshCampaign();
}, { busy: 'Clearing…' });

onClick('c-build-queue', async () => {
  if (!requireCampaign()) return;
  const result = await api(`/campaigns/${state.campaignId}/queue`, { method: 'POST' });
  toast(`Send list built: ${result.queued.toLocaleString()} queued`
        + summarySkips(result)
        + (result.isp_exempt ? ` · ${result.isp_exempt} kept at shared providers` : ''),
        'ok', 14000);
  refreshCampaign();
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
    refreshCampaign();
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
  box.replaceChildren(el('table', { 'aria-label': 'Reply rate by message' },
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
