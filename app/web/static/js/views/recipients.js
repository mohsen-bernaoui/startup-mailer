import { guard, onClick, rowAction } from '../core/actions.js';
import { api } from '../core/api.js';
import { $, el, toast } from '../core/dom.js';
import { emptyState } from '../core/format.js';
import { show } from '../core/router.js';
import { requireCampaign, state } from '../core/state.js';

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

export async function loadRecipients() {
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
    // Named per row: the column header is empty, so without this the control
    // announces as an unlabelled checkbox and a screen reader user cannot tell
    // which address they are picking.
    const box = el('input', {
      type: 'checkbox',
      checked: state.picks.has(r.email),
      'aria-label': `Select ${r.email}`,
    });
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
      // A name for this address that outlives the database. `r.id` is a
      // sequence number and a re-extraction reassigns it, so anything written
      // down against one points at a different company afterwards.
      el('td', { className: 'mono note', title: 'Derived from the address — it does '
        + 'not change if the corpus is re-extracted' }, r.public_id || ''),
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
export function renderSelection() {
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

