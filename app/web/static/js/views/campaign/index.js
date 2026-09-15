import { guard, onClick, submitting } from '../../core/actions.js';
import { api } from '../../core/api.js';
import { $, el, setGate, toast } from '../../core/dom.js';
import { ago, pct, stat } from '../../core/format.js';
import { clearFieldError, fieldError } from '../../core/forms.js';
import { funnelChart, replierList, replyMixChart } from '../../lib/charts.js';
import { show } from '../../core/router.js';
import { rememberCampaign, rememberedCampaign, requireCampaign, state } from '../../core/state.js';
import { renderRotation } from './rotation.js';
import { loadCampaignSources } from './sources.js';
import { renderSelection } from '../recipients.js';
import { APPROVAL_LABEL } from '../templates.js';

/* --------------------------------------------------------------- campaign */

export async function loadCampaigns() {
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
  // A hand-added batch is stored as a source too, so it would otherwise read
  // "Everything in added:typed 2026-09-07 19:12" - the shape of the record
  // rather than what you did.
  if (s.mode === 'include_source' && p.picked) {
    return `Added by hand: ${String(p.source).replace(/^added:/, '')}`;
  }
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
export async function loadCampaignDetail() {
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
  // Passed the campaign rather than re-fetching it: the add panel's button says
  // whether it will pause the campaign, and that depends on the state this call
  // just read.
  loadCampaignSources(c);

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
    setGate($(id), editable, why);
  }
  setGate(
    $('c-delete'),
    c.state === 'draft' && c.progress.sent === 0,
    c.state !== 'draft'
      ? 'Only a draft can be deleted. Stop it instead - a campaign that has run is part of the record.'
      : 'This campaign has sent; deleting it would break the send log.',
  );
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

/* Done and not-done differed by green versus grey alone, which WCAG 1.4.1
   forbids and which anyone with a red-green deficiency reads as one colour. The
   mark carries the state for the eye; the `sr-only` half carries it for a
   screen reader, since a tick glyph alone announces as punctuation. */
export const step = (label, done) => el('span', { className: done ? 'done' : '' },
  el('span', { className: 'step-mark', 'aria-hidden': 'true' }, done ? '✓ ' : '· '),
  label,
  el('span', { className: 'sr-only' }, done ? ' - done' : ' - not yet'));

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
/* When the pause reason was written, as " on 9 Sep at 09:11 (6d ago)".
 *
 * Both halves, deliberately. The absolute moment is what makes the sentence
 * after it read as a record rather than a reading; the relative one is what
 * makes five days obvious without arithmetic. Empty when the pause predates
 * event recording, so the sentence degrades to the wording it had before. */
function pausedWhen(c) {
  if (!c.paused_at) return '';
  const at = new Date(c.paused_at);
  const day = at.toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
  const time = `${String(at.getHours()).padStart(2, '0')}:${
    String(at.getMinutes()).padStart(2, '0')}`;
  return ` on ${day} at ${time} (${ago(c.paused_at)})`;
}

export function renderStatus(c) {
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
            ? `Paused automatically${pausedWhen(c)}: ${c.last_error}`
            : 'Paused by you. Nothing is being sent.')
      : '',
    // What that same measurement reads *now*. The reason above is a snapshot
    // taken when the guard fired and never recomputed, because a paused
    // campaign never reaches the guard again - so campaign 9 sat for five days
    // saying 6.3% while the check behind it read 2.5%, with the Stats page
    // beside it showing the lower number and no way to tell which was true.
    automatic && c.bounce_now
      ? el('p', { className: 'note' },
          `That window reads ${pct(c.bounce_now.rate)} now `
          + `(${c.bounce_now.bounced}/${c.bounce_now.contacted} `
          + `over the last ${c.bounce_now.window_days} days).`)
      : '',
    // Whether the campaign will ever start itself again. The job has computed
    // this sentence every ten minutes all along and dropped it at `log.debug`,
    // so "paused" looked the same whether resume was hours away or impossible.
    automatic && c.resume_refusal
      ? el('p', { className: 'note' },
          `It will not resume on its own: ${c.resume_refusal}. `
          + 'Use Resume when you want it sending again.')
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

/* What a campaign has produced - while it is producing it.
 *
 * A campaign was modelled as a thing that runs: it carries `approved_at` and
 * `finished_at` and had no notion of a result, so the screen could report queue
 * mechanics and nothing else. These are the numbers the results notification
 * quotes, read from the same endpoint so the two cannot drift.
 *
 * This used to render only for a campaign that had ended, on the grounds that a
 * report on one still sending is a half-answer. That is true of the *rate* and
 * was applied to the whole panel - so `c-report`, the only thing on this screen
 * that mentions replies at all, stayed hidden for the entire life of a campaign.
 * JAGOS ran for five days, collected eight replies, and the screen for it said
 * "403 pending · 154 sent" and nothing else. The caveat now sits on the rate,
 * where it belongs, and the numbers are shown.
 */
async function renderReport(c) {
  const node = $('c-report');
  if (!node) return;
  const r = await api(`/campaigns/${c.id}/report`);
  // Nothing sent means nothing to report; every number below would divide by
  // zero or state the obvious.
  if (!r.sent) { node.hidden = true; return; }

  node.hidden = false;
  node.className = 'mt-3 panel-inset';
  // Not `running`: that name belongs to the lifecycle gate this screen used to
  // have, and `test_the_single_running_boolean_is_gone` guards against its
  // return. Different question, different word.
  const stillSending = !['done', 'stopped'].includes(c.state);
  const rows = (r.variants || []).filter((v) => v.sent);
  const automatic = r.replies_auto || 0;

  node.replaceChildren(
    el('h3', { style: 'margin:0 0 8px;font-size:var(--t-body)' },
       stillSending ? 'Results so far' : `Results — ${STATE_WORD[c.state] || c.state}`),

    // A panel of five numbers that does not say what it counts is a panel people
    // learn to skip. This says which of them is a floor and which is a fact, and
    // why the two reply numbers differ.
    el('p', { className: 'note' },
      'Replies keep arriving for days after a message goes out, so the rate below '
      + 'is a floor and not final. Automatic replies — out-of-office, "we have '
      + 'received your application" — are listed but left out of the rate: a robot '
      + 'answering is not a company answering.'),

    el('div', { className: 'grid mt-3' },
      stat(r.sent.toLocaleString(), 'sent'),
      stat(r.replied.toLocaleString(), 'replies', 'from a person'),
      stat(`${(r.reply_rate * 100).toFixed(1)}%`, 'reply rate'),
      // Shown even at zero once anything has replied, because its absence is
      // what made eight replies read as five.
      r.replies_total
        ? stat(automatic.toLocaleString(), 'automatic', 'not in the rate')
        : '',
      stat(r.bounced.toLocaleString(), 'bounced'),
      stat(r.days || '—', r.days === 1 ? 'day' : 'days'),
    ),

    r.replied === 0 && r.sent && !r.replies_total
      ? el('p', { className: 'note mt-2' },
          'No replies yet. They usually take several days.')
      : '',
    r.followups.scheduled
      ? el('p', { className: 'note mt-2' },
          `${r.followups.scheduled} follow-up(s) still scheduled, `
          + `${r.followups.sent} sent, ${r.followups.cancelled} cancelled.`)
      : '',

    // Two pictures, two questions. What came back, and where the list leaks.
    el('h4', { className: 'mt-4' }, 'What came back'),
    replyMixChart(r.by_reply_kind),
    el('h4', { className: 'mt-4' }, 'Where it leaks'),
    funnelChart({ sent_total: r.sent, bounced: r.bounced, replied: r.replied }),

    r.replies_total
      ? el('div', { className: 'mt-4' },
          el('h4', {}, 'Who replied'),
          // No campaign name: there is only one campaign on this screen.
          replierList(r.repliers))
      : '',

    rows.length > 1
      ? el('div', { className: 'wide-scroll mt-4' }, el('table', { 'aria-label': 'Reply rate by message variant' },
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

   Each control now answers for itself, and an unavailable one says why when you
   press it rather than being silently grey - `aria-disabled` rather than
   `disabled`, so the answer is reachable by keyboard and on touch. */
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
    setGate(node, gate.on, gate.why);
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
