import { api } from '../core/api.js';
import { $, el, icon } from '../core/dom.js';
import { show } from '../core/router.js';
import { step } from './campaign/index.js';

/* -------------------------------------------------------- setup checklist */

/* This product can be completely built, loaded with 9,222 real addresses, and
 * still have sent nothing - which is exactly the state it was found in. Every
 * screen reported healthy, because every screen answered a narrower question
 * than "what is left to do before the first message goes out?".
 *
 * Nothing here is new capability. It reads the same endpoints the rest of the
 * page already reads and puts the answer in one ordered list, where the order
 * is the real dependency order enforced by the backend.
 */

async function setupSteps(dashboard) {
  const [sources, templates, campaigns] = await Promise.all([
    api('/sources'), api('/templates'), api('/campaigns'),
  ]);

  const extracted = sources.sources.reduce((sum, s) => sum + (s.available || 0), 0);
  const unapproved = templates.templates.filter((t) => !t.approval.usable);
  const triage = dashboard.progress.awaiting_triage;
  const drafts = campaigns.campaigns.filter((c) => c.state === 'draft');
  const live = campaigns.campaigns.filter((c) => c.state !== 'draft');
  const health = dashboard.health;

  return [
    {
      done: extracted > 0,
      title: extracted > 0
        ? `${extracted.toLocaleString()} addresses loaded from ${sources.sources.length} files`
        : 'Read the source files',
      why: 'Extraction reads every file in your inputs folder and collects the addresses.',
      go: 'Settings', view: 'settings',
    },
    {
      done: !health.problems.length,
      title: health.problems.length
        ? health.problems[0]
        : 'Gmail credentials and CV are ready',
      why: 'A live campaign cannot be approved until Gmail accepts the App Password and the CV is readable.',
      go: 'Fix in Settings', view: 'settings',
    },
    {
      // Not a blocker, so it never reports as incomplete once you have made a
      // dent in it. Reporting 3,245 unread rows as a failure forever would train
      // you to ignore the whole list.
      done: triage < 500,
      optional: true,
      title: triage
        ? `${triage.toLocaleString()} addresses need a decision`
        : 'Triage is clear',
      why: 'Suspect addresses are excluded from campaigns by default. Resolving them is how the list grows.',
      go: 'Triage', view: 'suspects',
    },
    {
      done: unapproved.length === 0,
      title: unapproved.length
        ? `${unapproved.length} of ${templates.templates.length} messages still need your approval`
        : 'Every message has been read and approved',
      why: 'Each template, follow-ups included, is mailed to you first. Nothing goes to a stranger unread.',
      go: 'Message', view: 'templates',
    },
    {
      done: campaigns.campaigns.length > 0,
      title: campaigns.campaigns.length
        ? `${campaigns.campaigns.length} campaign${campaigns.campaigns.length > 1 ? 's' : ''} created`
        : 'Create your first campaign',
      why: 'A campaign is a chosen slice of the list plus a schedule. Start with a dry run.',
      go: 'Campaigns', view: 'campaign',
    },
    {
      done: live.length > 0,
      title: live.length ? 'A campaign has been approved' : 'Approve a campaign to start sending',
      why: 'Nothing is ever sent until you approve a list of exactly who gets mailed.',
      go: drafts.length ? 'Review the draft' : 'Campaigns', view: 'campaign',
    },
  ];
}

export async function renderSetup(dashboard) {
  const steps = await setupSteps(dashboard);
  const required = steps.filter((s) => !s.optional);
  const doneCount = required.filter((s) => s.done).length;

  // Retired once the thing it exists to produce has happened. A permanent
  // checklist on a working product is nagging, not guidance.
  const finished = doneCount === required.length;
  $('setup-panel').hidden = finished;
  if (finished) return;

  $('setup-progress').textContent = `${doneCount} of ${required.length} done`;

  // The first unfinished required step is "now" - the one thing to do next.
  const nowIndex = steps.findIndex((s) => !s.done && !s.optional);

  $('setup-check').replaceChildren(...steps.map((step, index) => {
    const isNow = index === nowIndex;
    const node = el('button', {
      className: `check-item${step.done ? ' done' : ''}${isNow ? ' now' : ''}`,
      type: 'button',
    },
      el('span', { className: 'check-mark' }, icon('i-check', 10)),
      el('span', {},
        el('div', { className: 'check-title' }, step.title),
        el('div', { className: 'check-why' }, step.why)),
      step.done ? '' : el('span', { className: 'check-go' }, step.go));
    node.onclick = () => show(step.view);
    return node;
  }));
}

