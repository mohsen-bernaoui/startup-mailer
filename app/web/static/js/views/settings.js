import { onClick } from '../core/actions.js';
import { api } from '../core/api.js';
import { $, el, toast } from '../core/dom.js';
import { ago, emptyState } from '../core/format.js';

/* --------------------------------------------------------------- settings */

export async function loadSettings() {
  const [health, suppression] = await Promise.all([api('/health'), api('/suppression')]);
  const ready = health.send_readiness;
  $('set-ready').replaceChildren(
    ready.ready
      ? el('p', { className: 'ok' }, 'Ready to send.')
      : el('p', { className: 'bad' }, 'Cannot send yet:'),
    ...ready.problems.map((p) => el('p', { className: 'bad' }, `x ${p}`)),
    // Warnings never gate approval, so they read as advice rather than failure.
    ...(ready.warnings || []).map((w) => el('p', { className: 'warn' }, `! ${w}`)),
    el('p', { className: 'note' },
       `Alerts: ${health.notifications.active || 'none'} · timezone ${health.timezone}`),
  );
  $('set-suppression').value = suppression.content;
  await loadSourceTable();
}

/* What extraction actually read. GET /sources has always carried this - the
   per-file counts, the errors, the SHA-256 duplicate detection - and the only
   place it surfaced was one line of text inside a dropdown. A file that failed
   to parse was invisible. */
async function loadSourceTable() {
  const data = await api('/sources');
  const node = $('set-sources');
  if (!node) return;
  if (!data.sources.length) {
    node.replaceChildren(emptyState('i-file', 'No files read yet',
      'Put your files in the inputs folder, then press Re-scan source files.'));
    return;
  }
  // A file that could not be parsed produces no rows, so it has no entry in
  // `sources` and used to be invisible. Listed first, because an unread file is
  // the most actionable thing on this screen.
  const unreadable = (data.unreadable || []).map((u) => el('tr', {},
    el('td', { className: 'mono' }, u.filename),
    el('td', {}, el('span', { className: 'tag suspect' }, 'unread')),
    el('td', { className: 'note' }, '-'),
    el('td', { className: 'note' }, '-'),
    el('td', { className: 'note' }, '-'),
    el('td', { className: 'bad note' }, u.error)));

  node.replaceChildren(el('table', { 'aria-label': 'Source files and extraction status' },
    el('thead', {}, el('tr', {},
      el('th', {}, 'File'), el('th', {}, 'Kind'), el('th', {}, 'Available'),
      el('th', {}, 'Suspect'), el('th', {}, 'Last read'), el('th', {}, 'Note'))),
    el('tbody', {}, ...unreadable, ...data.sources.map((s) => el('tr', {},
      el('td', { className: 'mono' }, s.filename),
      el('td', {}, el('span', { className: 'tag' }, s.kind || '?')),
      el('td', {}, (s.available ?? 0).toLocaleString()),
      el('td', { className: s.suspect ? 'warn' : 'note' }, (s.suspect ?? 0).toLocaleString()),
      // Recorded on every extraction since the first migration and shown
      // nowhere until now, so "is this file stale?" had no answer.
      el('td', { className: 'note' }, s.extracted_at ? ago(s.extracted_at) : '-'),
      el('td', { className: 'note' },
        s.error ? el('span', { className: 'bad' }, s.error)
          : s.duplicate_of ? `identical to ${s.duplicate_of}` : ''))))));
}

onClick('set-smtp', async () => {
  const result = await api('/smtp/verify', { method: 'POST' });
  toast(result.ok ? 'Gmail login works' : result.detail, result.ok ? 'ok' : 'bad', 12000);
}, { busy: 'Testing…' });

onClick('set-notify', async () => {
  const result = await api('/notify/test', { method: 'POST' });
  // Name the channels: with both email and WhatsApp configured, "sent" alone
  // does not say which one you should go and look at.
  const where = (result.configured || []).join(' + ') || 'nothing';
  toast(result.delivered ? `Sent via ${where} — go and look` : result.hint,
        result.delivered ? 'ok' : 'bad', 12000);
  await loadSettings();
}, { busy: 'Sending…' });

onClick('set-extract', async () => {
  await api('/sources/extract', { method: 'POST' });
  toast('Reading the source files.', 'warn', 4000);
  await watchExtraction();
}, { busy: 'Starting…' });

/* Poll until it finishes. The button used to be fire-and-forget with a toast
   guessing at the duration: no way to tell running from finished from crashed,
   and a file that failed to parse never surfaced anywhere. */
async function watchExtraction() {
  const button = $('set-extract');
  // innerHTML, not textContent: the button contains an icon, and swapping the
  // text alone would delete it and never bring it back.
  const label = button.innerHTML;
  button.disabled = true;
  button.textContent = 'Reading files...';
  try {
    for (let tick = 0; tick < 300; tick += 1) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      const status = await api('/sources/status');
      if (status.running) continue;
      if (status.error) {
        toast(`Extraction failed: ${status.error}`, 'bad', 20000);
      } else {
        const s = status.stats || {};
        toast(`Read ${s.sources ?? 0} files. ${(s.unique_sendable ?? 0).toLocaleString()} `
              + `usable addresses, ${s.suspect ?? 0} need triage.`, 'ok', 12000);
      }
      const bad = Object.keys(status.errors || {}).length;
      if (bad) toast(`${bad} file(s) could not be read. See Source files below.`, 'warn', 15000);
      await loadSettings();
      return;
    }
    toast('Extraction is taking unusually long. Check the container log.', 'warn', 15000);
  } finally {
    button.disabled = false;
    button.innerHTML = label;
  }
}

onClick('set-save-suppression', async () => {
  const result = await api('/suppression', {
    method: 'PUT', body: { content: $('set-suppression').value },
  });
  toast(`Saved ${result.entries} entries`);
}, { busy: 'Saving…' });

