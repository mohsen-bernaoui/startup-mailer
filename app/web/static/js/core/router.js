import { guard } from './actions.js';
import { $ } from './dom.js';
import { state } from './state.js';

/* ---------------------------------------------------------------- routing */

/* Each view names itself once, here. The sidebar, the title bar, the command
   palette and the deep links all read from this, so a view cannot be called one
   thing in the nav and another at the top of the screen. */
export const VIEWS = {
  dashboard: { title: 'Overview', sub: 'Everything at a glance', icon: 'i-gauge' },
  recipients: { title: 'Recipients', sub: 'Every address, and what happened to it', icon: 'i-users' },
  suspects: { title: 'Triage', sub: 'Addresses that need a human decision', icon: 'i-triage' },
  blocklist: { title: 'Blacklist', sub: 'Never contact these', icon: 'i-ban' },
  templates: { title: 'Message', sub: 'Write it, test it, approve it', icon: 'i-mail' },
  campaign: { title: 'Campaigns', sub: 'Build, schedule and approve a send', icon: 'i-send' },
  stats: { title: 'Stats', sub: 'What the sending produced', icon: 'i-chart' },
  settings: { title: 'Settings', sub: 'Credentials, sources and readiness', icon: 'i-settings' },
};

/* Filled by the entry point, not imported here.
   Every view needs `guard`, `onClick` and `show`, so a router that also named
   the eight loaders would import the views that import it. Registering inverts
   that: core is imported by views and imports none of them. */
const LOADERS = {};

export function registerLoaders(map) {
  Object.assign(LOADERS, map);
}

/* Re-run a view's loader without knowing which module owns it. Used by the
   live event stream and the health poll, which refresh whatever is on screen. */
export function reload(view) {
  return guard(LOADERS[view])();
}

/* The nav items are real links with real hrefs, so focus, Enter, middle-click
   and browser back all work without any of this. The handler exists only to
   skip the hashchange round trip; preventDefault keeps the URL update in one
   place (`show`). */
document.querySelectorAll('.side a[data-view]').forEach((link) => {
  link.onclick = (event) => {
    event.preventDefault();
    show(link.dataset.view);
  };
});

export function show(view) {
  if (!VIEWS[view]) return;
  state.view = view;
  document.querySelectorAll('.side a[data-view]').forEach((a) => {
    const here = a.dataset.view === view;
    a.classList.toggle('active', here);
    // Announced by screen readers as the current location, which the class
    // alone does not convey.
    here ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current');
  });
  document.querySelectorAll('main section').forEach((s) =>
    s.classList.toggle('active', s.id === view));

  $('crumb').textContent = VIEWS[view].title;
  $('crumb-sub').textContent = VIEWS[view].sub;
  // The hash makes a view linkable and survives a refresh, which matters for a
  // tool you leave open for weeks and come back to.
  if (location.hash.slice(1) !== view) history.replaceState(null, '', `#${view}`);
  document.querySelector('.main').scrollTo?.({ top: 0 });

  guard(LOADERS[view])();
}

/* Jump to a view and do something once it is there - used by the setup
   checklist and by the readiness report, which both name work that lives on a
   different screen. Without this they could only describe the destination. */
export async function goto(view, after) {
  show(view);
  if (!after) return;
  // Let the view's own loader settle first, or the thing being focused does not
  // exist yet.
  await new Promise((resolve) => setTimeout(resolve, 60));
  await guard(after)();
}

/* Every handler goes through this. Most of them used to call the API bare, so a
 * failure became an unhandled promise rejection: the button appeared to do
 * nothing at all and no error was ever shown. */
