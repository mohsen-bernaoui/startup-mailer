/* Startup Mailer UI.
 *
 * Vanilla JS on purpose: this is a handful of forms, a table and an SSE stream,
 * and a framework would mean a Node build stage inside an otherwise pure-Python
 * image for no benefit.
 *
 * State lives in `state` below. Individual picks are kept in a Set so a
 * selection survives paging and filter changes - which is the whole point of
 * being able to hand-pick specific addresses.
 */

/* Which campaign you are working on survives a reload.

   A campaign is a draft on the server the moment it is created, so the work was
   never actually lost - but `state.campaignId` lived only in memory, so a
   refresh dropped you back to "pick a campaign" with a half-built draft sitting
   there unnamed in a dropdown. Building one is not a single sitting: you choose
   files, go and look at Triage, come back.

   localStorage rather than the URL, because the campaign you are working on is
   not part of what the address bar means here - `#campaign` is the screen, and
   a link to it should open on whatever you had open. */
startPolling();

import { startPolling } from './js/core/health.js';
import { VIEWS, registerLoaders, show } from './js/core/router.js';
import { state } from './js/core/state.js';
import { registerStreamHandlers } from './js/core/stream.js';
import { loadBlocklist } from './js/views/blacklist.js';
import { loadCampaignDetail, loadCampaigns } from './js/views/campaign/index.js';
import { setCampaignRefresh } from './js/views/campaign/refresh.js';
import { loadDashboard } from './js/views/dashboard.js';
import { loadRecipients } from './js/views/recipients.js';
import { loadSettings } from './js/views/settings.js';
import { fillStatsCampaigns, loadStats } from './js/views/stats.js';
import { loadTemplates } from './js/views/templates.js';
import { loadSuspects } from './js/views/triage.js';
import { loadUpNext, settleUpNext } from './js/views/upnext.js';
import './js/views/campaign/readiness.js';
import './js/views/palette.js';


/* ------------------------------------------------------------- wiring up */

/* The one module that knows every view. `core/` is imported by the views and
   imports none of them, which is only possible because the three things core
   needs from a view arrive here instead: the view loaders, the two up-next
   handlers the event stream calls, and the campaign screen's own refresh. */

registerLoaders({
  dashboard: () => loadDashboard(),
  recipients: () => loadRecipients(),
  campaign: () => loadCampaigns(),
  templates: () => loadTemplates(),
  suspects: () => loadSuspects(),
  blocklist: () => loadBlocklist(),
  stats: async () => { await fillStatsCampaigns(); return loadStats(); },
  settings: () => loadSettings(),
});

registerStreamHandlers({ settle: settleUpNext, reload: loadUpNext });

setCampaignRefresh(loadCampaignDetail);

// A refresh returns to the view you were on, and a link can point at one. This has to come
// after the loaders are registered, or the screen opens empty.
const initial = location.hash.slice(1);
show(VIEWS[initial] ? initial : 'dashboard');
window.addEventListener('hashchange', () => {
  const view = location.hash.slice(1);
  if (VIEWS[view] && view !== state.view) show(view);
});
