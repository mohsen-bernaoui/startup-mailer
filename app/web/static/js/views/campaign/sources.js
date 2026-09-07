import { guard, rowAction } from '../../core/actions.js';
import { api } from '../../core/api.js';
import { $, el, setGate, skeleton, toast } from '../../core/dom.js';
import { state } from '../../core/state.js';
import { refreshCampaign } from './refresh.js';

export async function loadCampaignSources(campaign) {
  if (!state.campaignId) return;
  gateAddPanel(campaign);
  const node = $('c-sources');
  const data = await api(`/campaigns/${state.campaignId}/sources`);
  if (!data.sources.length) {
    node.replaceChildren(el('p', { className: 'note' },
      'No files have been read yet. Run an extraction from Settings.'));
    return;
  }
  node.replaceChildren(el('table', { 'aria-label': 'Source files' },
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
              return refreshCampaign();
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
    el('div', { className: 'scroll wide-scroll mt-2' }, el('table', { 'aria-label': 'Addresses in this file' },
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
          return refreshCampaign();
        }, 'Adding…'),
      }, 'Add the ticked addresses')),
  );
}

/* Addresses that are in no file.

   The button names the whole consequence before it is pressed. Adding to a
   running campaign has to pause it - selections are only editable on a draft or
   a paused campaign - and a button that silently stops your sending and then
   restarts it is the kind of thing you find out about from the dashboard an
   hour later. "Pause, add and resume" is longer and says what happens. */
function gateAddPanel(campaign) {
  const button = $('c-add-addresses');
  if (!campaign) return;
  const sending = campaign.state === 'running' || campaign.state === 'queued';
  button.textContent = sending ? 'Pause, add and resume' : 'Add addresses';
  setGate(
    button,
    campaign.editable || sending,
    `A ${campaign.state} campaign cannot take new addresses — clone it instead`,
  );
}

$('c-add-addresses').onclick = rowAction(async () => {
  if (!state.campaignId) return toast('Choose a campaign first', 'warn');
  const picker = $('c-add-file');
  const file = picker.files[0];
  const text = $('c-add-text').value.trim();
  if (!file && !text) return toast('Type an address, or choose a file', 'warn');

  let result;
  if (file) {
    const form = new FormData();
    form.append('file', file);
    result = await api(`/campaigns/${state.campaignId}/addresses/file`,
                       { method: 'POST', body: form });
  } else {
    result = await api(`/campaigns/${state.campaignId}/addresses`,
                       { method: 'POST', body: { text } });
  }

  // Cleared only on success, so a request that failed leaves what you typed
  // where you can correct it rather than making you type it again.
  $('c-add-text').value = '';
  picker.value = '';
  renderAddResult(result);
  return refreshCampaign();
}, 'Adding…');

/* What actually happened, per address.

   Totals are not enough here: this is the one moment a typo is cheap to fix,
   and "1 not added" is a puzzle while the same line next to the text that
   produced it is a correction. The campaign's own state is reported for the
   same reason - if the resume was refused, sending has stopped, and that must
   not be something you discover later. */
function renderAddResult(r) {
  const slot = $('c-add-result');
  slot.hidden = false;

  const rows = [];
  if (r.created) rows.push([`${r.created} new address(es)`, 'clean']);
  if (r.protected) {
    rows.push([`${r.protected} already contacted or judged — left as they are`, 'sent']);
  }
  if (r.blocked) rows.push([`${r.blocked} blacklisted — still refused`, 'blocked']);
  if (r.unchanged) rows.push([`${r.unchanged} already on the list`, '']);

  slot.replaceChildren(
    el('div', { className: 'row tight' },
      el('strong', {}, `${r.found} address(es) found`),
      ...rows.map(([label, tag]) => el('span', { className: `tag ${tag}` }, label))),

    r.rejected.length
      ? el('div', { className: 'mt-2' },
          el('p', { className: 'note' },
            'Not added — these are not valid addresses, and sending to one is a '
            + 'certain bounce. Fix and add them again:'),
          el('div', { className: 'mini' }, ...r.rejected.map((x) =>
            el('div', {},
               el('span', { className: 'mono' }, x.raw),
               el('span', { className: 'note' }, `  ${x.reason}`)))))
      : '',

    r.queued
      ? el('p', { className: 'note mt-2' },
          `Send list rebuilt: ${r.queued.toLocaleString()} pending`
          + summarySkips(r.selection || {}))
      : '',

    // Loudest line in the panel when it applies. A campaign left paused looks
    // exactly like a campaign that is fine, and sending has stopped.
    r.paused && !r.resumed
      ? el('p', { className: 'bad mt-2' },
          `The campaign is PAUSED and did not start again: ${
            (r.blocked_by || []).join('; ') || 'unknown reason'}. `
          + 'Fix that and press Resume.')
      : r.resumed
        ? el('p', { className: 'note mt-2' }, 'Campaign paused for the edit and resumed.')
        : '',
  );
}

/** The part of a selection summary worth saying out loud: what was subtracted,
    and why. Silence here is how "I approved 400 and 380 went" happens. */
export function summarySkips(s) {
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

