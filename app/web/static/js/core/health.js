import { api } from './api.js';
import { $, el } from './dom.js';
import { reload } from './router.js';
import { state } from './state.js';

/* ------------------------------------------------------------------- boot */

/* The header indicator reports the sender, not the web server. "healthy" while
   the worker is stopped was true and useless: the page was up, the thing that
   sends email was not. */
function setHealth(cls, label, title) {
  const node = $('health');
  node.className = `livedot ${cls}`;
  node.title = title;
  node.replaceChildren(el('i', {}), el('span', {}, label));
}

async function pollHealth() {
  try {
    const health = await api('/health');
    const worker = health.worker.running;
    const ready = health.send_readiness.ready;
    if (!worker) {
      setHealth('down', 'worker stopped', 'The send worker is not running.');
    } else if (!health.database.ok) {
      setHealth('down', 'database', health.database.error || 'Database unreachable.');
    } else if (!ready) {
      setHealth('', 'not ready', health.send_readiness.problems.join('; '));
    } else {
      setHealth('up', 'sending', 'Worker running, credentials verified.');
    }
  } catch {
    setHealth('down', 'unreachable', 'The API did not respond.');
  }
}

/* Polling pauses while the tab is hidden. This runs for weeks in a background
   tab; four requests a minute for nobody is waste, and it made the container
   log unreadable. */
let pollTimer = null;
export function startPolling() {
  stopPolling();
  pollHealth();
  pollTimer = setInterval(() => {
    pollHealth();
    if (state.view === 'dashboard') reload('dashboard');
  }, 15000);
}
function stopPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = null;
}
document.addEventListener('visibilitychange', () => {
  document.hidden ? stopPolling() : startPolling();
});

