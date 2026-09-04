import { guard, onClick, rowAction, submitting } from '../core/actions.js';
import { api } from '../core/api.js';
import { $, el, toast } from '../core/dom.js';
import { clearFieldError, fieldError } from '../core/forms.js';

/* -------------------------------------------------------------- blacklist */

export async function loadBlocklist() {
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

