import { guard, rowAction } from '../core/actions.js';
import { api } from '../core/api.js';
import { $, el, toast } from '../core/dom.js';
import { emptyState } from '../core/format.js';
import { state } from '../core/state.js';

/* ----------------------------------------------------------------- up next */

/* What is about to be sent, in the order the worker will take it, with a
 * projected time for each and - when nothing is moving - why, and when it
 * resumes. The queue was always ordered and never visible outside a static
 * per-campaign list, so at nine at night with a 09:00-17:00 window the screen
 * could say "idle" and nothing else.
 *
 * Kept live two ways: the SSE stream settles rows the moment they are sent, and
 * the dashboard's own refresh re-projects the times.
 */

export async function loadUpNext() {
  const data = await api('/queue/upcoming?limit=25');
  state.upNext = data;

  const cls = data.sending ? 'ok' : data.blocking ? 'bad' : 'warn';
  $('upnext-state').replaceChildren(
    el('div', { className: 'sendstate' },
      el('span', { className: `tag ${data.sending ? 'sent' : data.blocking ? 'bounced' : 'queued'}` },
         data.sending ? 'sending' : 'paused'),
      el('span', { className: cls }, data.reason),
      data.resumes_at
        // The single most useful fact when the window is shut, and the reason
        // this panel exists.
        ? el('span', { className: 'note' },
            `Resumes ${whenText(data.resumes_at)} (${untilText(data.resumes_at)})`)
        : ''),
    data.campaign
      ? el('div', { className: 'note mt-2' },
          `Campaign #${data.campaign.id} ${data.campaign.name} (${data.campaign.state})`)
      : '');

  $('upnext-count').textContent = data.pending_total
    ? `${data.pending_total.toLocaleString()} still queued`
    : '';

  if (!data.items.length) {
    $('upnext-list').replaceChildren(emptyState('i-send', 'Nothing queued',
      data.campaign
        ? 'This campaign has sent everything in its list.'
        : 'Approve a campaign and the next addresses appear here.'));
    $('upnext-foot').textContent = '';
    return;
  }

  $('upnext-list').replaceChildren(el('table', { 'aria-label': 'Messages going out next' },
    el('thead', {}, el('tr', {},
      el('th', { style: 'width:120px' }, 'Expected'),
      el('th', {}, 'Address'),
      el('th', {}, 'Message'),
      el('th', { style: 'width:90px' }, ''))),
    el('tbody', { id: 'upnext-body' }, ...data.items.map((item) => upNextRow(item)))));

  const foot = [];
  if (data.followups_due) foot.push(`${data.followups_due} follow-up(s) due first`);
  if (data.finishes_at) foot.push(`the whole queue finishes around ${whenText(data.finishes_at)}`);
  foot.push('times are projections: the delay carries jitter and an address can be skipped');
  $('upnext-foot').textContent = foot.join(' · ');
}

function upNextRow(item) {
  const row = el('tr', {},
    el('td', { className: 'note mono' }, whenText(item.projected_at)),
    el('td', { className: 'mono' }, item.email),
    el('td', { className: 'note' },
      item.kind === 'followup'
        ? el('span', { className: 'tag queued' }, `follow-up ${item.step}`)
        : `${item.template || 'default'}${item.variant ? ` (${item.variant})` : ''}`),
    el('td', {},
      // Skipping one address needed a blacklist entry before this - permanent
      // and global, for "I already applied there".
      item.entry_id
        ? el('button', {
            className: 'ghost',
            title: 'Take this one out of the queue without blacklisting it',
            onclick: rowAction(async () => {
              await api(`/queue/${item.entry_id}/skip`, { method: 'POST', body: {} });
              toast(`${item.email} skipped for this campaign`, 'warn');
              await loadUpNext();
            }, 'Skipping…'),
          }, 'Skip')
        : ''));
  row.dataset.email = item.email;
  return row;
}

/* Marks a row as it happens, rather than waiting for the next poll. The row
   stays visible for a moment showing what became of it, which is what makes
   this readable as a live queue rather than a list that mysteriously shortens. */
export function settleUpNext(email, outcome) {
  const body = $('upnext-body');
  if (!body) return;
  const row = [...body.children].find((r) => r.dataset.email === email);
  if (!row) return;
  row.classList.add('settled', outcome);
  const cell = row.firstChild;
  cell.textContent = outcome === 'sent' ? 'sent just now' : outcome;
  setTimeout(() => {
    row.remove();
    if (!body.childElementCount) guard(loadUpNext)();
  }, 4000);
}

function whenText(iso) {
  if (!iso) return '';
  const when = new Date(iso);
  const today = new Date();
  const sameDay = when.toDateString() === today.toDateString();
  const time = when.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  if (sameDay) return time;
  const tomorrow = new Date(today.getTime() + 86400000);
  if (when.toDateString() === tomorrow.toDateString()) return `tomorrow ${time}`;
  return `${when.toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' })} ${time}`;
}

function untilText(iso) {
  const seconds = Math.round((new Date(iso).getTime() - Date.now()) / 1000);
  if (seconds <= 0) return 'now';
  if (seconds < 3600) return `in ${Math.round(seconds / 60)}m`;
  if (seconds < 86400) return `in ${Math.floor(seconds / 3600)}h ${Math.round((seconds % 3600) / 60)}m`;
  return `in ${Math.round(seconds / 86400)}d`;
}

