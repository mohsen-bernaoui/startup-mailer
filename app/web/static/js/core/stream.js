import { guard } from './actions.js';
import { $, el, toast } from './dom.js';
import { reload } from './router.js';
import { state } from './state.js';

/* The one part of the stream that is not a whole-view refresh: a single row is
   settled in place. Registered by the entry rather than imported, for the same
   reason as the loaders. */
const onUpNext = { settle: () => {}, reload: () => {} };

export function registerStreamHandlers(map) {
  Object.assign(onUpNext, map);
}

export function connectStream() {
  if (state.stream) return;
  // Campaign 0 means "every campaign".  The server used to compare this against
  // each event's real campaign id, so the live log matched nothing at all.
  const source = new EventSource('/api/campaigns/0/stream');
  state.stream = source;
  const log = $('live-log');
  const append = (text, cls = '') => {
    if (log.firstChild?.classList?.contains('note')) log.replaceChildren();
    // `fresh` tints the line once and fades out. In a log where every row looks
    // identical, it is the only thing that says which one just arrived.
    log.prepend(el('div', { className: `${cls} fresh`.trim() },
      `${new Date().toLocaleTimeString()}  ${text}`));
    while (log.childElementCount > 200) log.lastChild.remove();
  };
  ['sent', 'failed', 'skipped', 'retry', 'preview', 'followup', 'campaign.finished']
    .forEach((name) => source.addEventListener(name, (event) => {
      const d = JSON.parse(event.data);
      const cls = name === 'failed' ? 'bad' : name === 'sent' ? 'ok' : '';
      append(`${name}: ${d.email || d.campaign_id || ''} ${d.reason || d.file || ''}`, cls);
      // The queue is the thing this most obviously changes: an address that has
      // just gone out is no longer "up next".
      if (d.email && ['sent', 'failed', 'skipped', 'followup'].includes(name)) {
        onUpNext.settle(d.email, name === 'followup' ? 'sent' : name);
      }
      if (name === 'campaign.finished') guard(onUpNext.reload)();
    }));

  /* A campaign that stops itself is the one thing here you would want to be
     interrupted for, and it was the only worker event never published. So a
     bounce spike could halt sending while this console sat open in another tab
     showing a healthy screen until someone reloaded.

     Three levels of insistence, all cheap: the log line, the screen it affects,
     and - only when the tab is not in front of you and only for a pause the
     campaign caused itself - a system notification. */
  source.addEventListener('campaign.paused', (event) => {
    const d = JSON.parse(event.data);
    append(`paused: #${d.campaign_id} ${d.reason || 'by you'}`, d.automatic ? 'bad' : 'warn');
    if (state.view === 'campaign') reload('campaign');
    reload('dashboard');
    if (!d.automatic) return;
    toast(`Campaign "${d.name}" paused itself: ${d.reason}`, 'bad', 14000);
    notifyOutsideTheTab(`Campaign paused: ${d.name}`, d.reason);
  });

  source.onerror = () => { source.close(); state.stream = null; setTimeout(connectStream, 5000); };
}

/* A system notification, for the case the console cannot cover: the tab is not
   the one you are looking at.

   Permission is never requested on load - that prompt, arriving before the page
   has done anything, is the one everybody dismisses reflexively. It is asked
   for the first time you approve or resume a campaign, which is the moment the
   answer to "should this thing be allowed to interrupt me?" is obviously yes.
   Declining costs nothing: everything above still happens. */
function notifyOutsideTheTab(title, body) {
  try {
    if (!('Notification' in window) || Notification.permission !== 'granted') return;
    if (document.visibilityState === 'visible') return;
    new Notification(title, { body, tag: 'mailer-pause' });
  } catch { /* unsupported, or blocked by policy */ }
}

export async function askToInterrupt() {
  try {
    if (!('Notification' in window) || Notification.permission !== 'default') return;
    await Notification.requestPermission();
  } catch { /* the user said no, or the browser does not offer it */ }
}

