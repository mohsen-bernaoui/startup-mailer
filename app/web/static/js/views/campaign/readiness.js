import { onClick } from '../../core/actions.js';
import { api } from '../../core/api.js';
import { $, el, toast } from '../../core/dom.js';
import { rememberCampaign, requireCampaign, state } from '../../core/state.js';
import { askToInterrupt } from '../../core/stream.js';
import { loadCampaigns } from './index.js';
import { loadDashboard } from '../dashboard.js';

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

