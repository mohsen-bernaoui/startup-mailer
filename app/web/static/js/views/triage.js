import { guard, onClick, rowAction } from '../core/actions.js';
import { api } from '../core/api.js';
import { $, el, toast } from '../core/dom.js';
import { emptyState } from '../core/format.js';
import { state } from '../core/state.js';

/* ----------------------------------------------------------------- triage */

let suspectPage = 1;

export async function loadSuspects() {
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

