import { guard, onClick, submitting } from '../core/actions.js';
import { api } from '../core/api.js';
import { $, el, toast } from '../core/dom.js';
import { ago } from '../core/format.js';
import { clearFieldError, fieldError } from '../core/forms.js';
import { state } from '../core/state.js';

/* -------------------------------------------------------------- templates */

export async function loadTemplates() {
  const data = await api('/templates');
  state.templates = data.templates;
  const select = $('t-select');
  // The state is in the option text so an unapproved follow-up is visible
  // without selecting it one at a time.
  select.replaceChildren(...data.templates.map((t) =>
    el('option', { value: t.id },
       `${t.name} — ${t.kind} (variant ${t.variant})`
       + (t.approval.usable ? '' : `  ·  ${APPROVAL_LABEL[t.approval.state]}`))));
  showTemplate();
  showTemplateStatus();
}

function showTemplate() {
  const template = state.templates.find((t) => String(t.id) === $('t-select').value)
    || state.templates[0];
  clearFieldError('t-name');
  clearFieldError('t-form');
  $('t-step-warn').hidden = true;
  if (!template) {
    // Every template deleted is a real state now that deleting exists, and an
    // editor bound to nothing would silently save into the void.
    $('t-form').hidden = true;
    $('t-approval').replaceChildren(el('p', { className: 'note' },
      'No messages yet. Press "+ New message" to write one.'));
    for (const id of ['t-duplicate', 't-delete', 't-render']) $(id).disabled = true;
    return;
  }
  $('t-form').hidden = false;
  for (const id of ['t-duplicate', 't-delete', 't-render']) $(id).disabled = false;
  $('t-select').value = String(template.id);
  $('t-name').value = template.name;
  $('t-step').value = String(template.step);
  $('t-variant').value = template.variant;
  $('t-active').checked = template.active;
  $('t-subject').value = template.subject;
  $('t-body').value = template.body;
  showApproval(template);
}


/* A starter that renders on the first save rather than a blank box: every
   variable in it is real, so "New" produces something you can send to yourself
   immediately and edit down. */
const STARTER_BODY = `Hello{% if company %} {{ company }} team{% endif %},

I'm {{ sender_name }}, looking for a {{ role }} role{% if company %} and I came \
across {{ company }}{% endif %}. My CV is attached.

Would you have twenty minutes for a call?

Best,
{{ sender_name }}
{{ reply_to }}
`;

/** A name nothing else is using, so New and Duplicate never collide with the
    unique constraint and hand you a 409 for a button press. */
function freeName(base) {
  const taken = new Set(state.templates.map((t) => t.name));
  if (!taken.has(base)) return base;
  for (let n = 2; n < 500; n += 1) if (!taken.has(`${base}_${n}`)) return `${base}_${n}`;
  return `${base}_${Date.now()}`;
}

export const APPROVAL_LABEL = {
  approved: 'Approved', stale: 'Needs re-approval',
  tested: 'Awaiting your approval', untested: 'Never tested',
};

function showApproval(template) {
  const a = template.approval;
  $('t-approval').replaceChildren(
    el('div', { className: 'approval' },
      el('span', { className: `pill pill-${a.state}` }, APPROVAL_LABEL[a.state]),
      el('span', { className: 'note' }, a.hint)),
    a.test_sent_at
      ? el('p', { className: 'note', style: 'margin-top:8px' },
          `Last sent to ${a.test_sent_to} ${ago(a.test_sent_at)}`
          + (a.approved_at ? ` · approved ${ago(a.approved_at)}` : ''))
      : '',
  );
  // Approving something you have not read is the failure this whole check
  // exists to prevent, so the button is not available until a test has gone.
  $('t-approve').disabled = !a.test_sent_at || a.state === 'approved';
  $('t-revoke').disabled = a.state !== 'approved' && a.state !== 'stale';
}

/** Every template with its state — the campaign gate reads this same set, so
    the blocked list on the Review step can never be a surprise. */
function showTemplateStatus() {
  $('t-status').replaceChildren(el('table', { 'aria-label': 'Message approval status' },
    el('thead', {}, el('tr', {},
      ...['Template', 'Kind', 'Variant', 'Active', 'State', 'Last tested'].map((h) =>
        el('th', {}, h)))),
    el('tbody', {}, ...state.templates.map((t) => el('tr', {},
      el('td', {}, t.name),
      el('td', { className: 'note' }, t.kind),
      el('td', { className: 'note' }, t.variant),
      // Visible per row rather than only on the one you have selected: which
      // messages are live is the thing that decides what a rotating campaign
      // must have approved.
      el('td', {}, t.active
        ? el('span', { className: 'tag clean' }, 'active')
        : el('span', { className: 'tag' }, 'off')),
      el('td', {}, el('span', { className: `pill pill-${t.approval.state}` },
        APPROVAL_LABEL[t.approval.state])),
      el('td', { className: 'note' },
        t.approval.test_sent_at ? ago(t.approval.test_sent_at) : 'never'))))));
}

$('t-select').onchange = showTemplate;

function currentTemplate() {
  return state.templates.find((t) => String(t.id) === $('t-select').value);
}

/** What the editor currently holds, as the API wants it. */
function templateBody() {
  return {
    name: $('t-name').value.trim(),
    subject: $('t-subject').value,
    body: $('t-body').value,
    variant: $('t-variant').value.trim() || 'a',
    step: Number($('t-step').value),
    active: $('t-active').checked,
  };
}

/** Route a 409/422 to the field that caused it. The API says which in words;
    matching on that is fragile, so only the two unambiguous cases are routed
    and everything else lands in the form-level slot next to the body. */
function showTemplateProblem(message) {
  if (/already exists/i.test(message)) fieldError('t-name', message);
  else fieldError('t-form', message);
}

onClick('t-new', async () => {
  const created = await api('/templates', {
    method: 'POST',
    body: {
      name: freeName('my_message'),
      subject: 'A quick note{% if company %} for {{ company }}{% endif %}',
      body: STARTER_BODY,
      variant: 'a',
      step: 0,
      active: false,
    },
  });
  await loadTemplates();
  $('t-select').value = String(created.id);
  showTemplate();
  $('t-name').select();
  toast('New message created, switched off. Write it, send it to yourself, '
        + 'approve it, then tick Active.', 'ok', 10000);
}, { busy: 'Creating…' });

onClick('t-duplicate', async () => {
  const template = currentTemplate();
  if (!template) return;
  const created = await api('/templates', {
    method: 'POST',
    body: {
      name: freeName(`${template.name}_copy`),
      subject: template.subject,
      body: template.body,
      variant: template.variant === 'a' ? 'b' : template.variant,
      step: template.step,
      active: false,
    },
  });
  await loadTemplates();
  $('t-select').value = String(created.id);
  showTemplate();
  $('t-name').select();
  toast(`Copied '${template.name}'. The copy is switched off and unapproved — `
        + 'it is a different message now.', 'ok', 10000);
}, { busy: 'Copying…' });

onClick('t-delete', async () => {
  const template = currentTemplate();
  if (!template) return;
  // Destructive, so it confirms; creation does not. The refusal reasons come
  // back from the API verbatim, because "it has sent 47 messages" is the useful
  // part and paraphrasing it here would let the two drift.
  if (!confirm(`Delete '${template.name}'? This cannot be undone.`)) return;
  try {
    await api(`/templates/${template.id}`, { method: 'DELETE' });
  } catch (error) {
    fieldError('t-form', error.message);
    throw error;
  }
  $('t-select').value = '';
  await loadTemplates();
  toast(`'${template.name}' deleted.`);
}, { busy: 'Deleting…' });

onClick('t-test', async () => {
  const template = currentTemplate();
  if (!template) return;
  toast('Sending it to you…', 'warn', 4000);
  const result = await api(`/templates/${template.id}/test`, { method: 'POST' });
  toast(`Sent to ${result.sent_to}`
        + (result.attached ? ' with the CV attached' : ' — WARNING: no CV attached')
        + '. Read it, then approve.',
        result.attached ? 'ok' : 'warn', 14000);
  await loadTemplates();
}, { busy: 'Sending…' });

onClick('t-approve', async () => {
  const template = currentTemplate();
  if (!template) return;
  await api(`/templates/${template.id}/approve`, { method: 'POST' });
  toast(`'${template.name}' approved — campaigns may use it.`, 'ok', 8000);
  await loadTemplates();
}, { busy: 'Approving…' });

onClick('t-revoke', async () => {
  const template = currentTemplate();
  if (!template) return;
  await api(`/templates/${template.id}/revoke`, { method: 'POST' });
  toast(`'${template.name}' withdrawn. Campaigns using it are blocked again.`, 'warn', 8000);
  await loadTemplates();
}, { busy: 'Withdrawing…' });

onClick('t-render', async () => {
  const id = $('t-select').value;
  const email = $('t-sample').value.trim() || 'rh@example.tn';
  const result = await api(`/templates/${id}/render?email=${encodeURIComponent(email)}`,
    { method: 'POST' });
  $('t-preview').replaceChildren(
    el('p', { className: 'note mono' },
       `To: ${result.to}` + (result.company ? `   Company: ${result.company}`
                                            : '   (no company name for this domain)')),
    el('p', { className: 'note mono' }, `Subject: ${result.subject}`),
    el('pre', {}, result.body),
  );
  $('t-score').replaceChildren(scoreCard(result.score));
}, { busy: 'Rendering…' });

/* How this message reads, against what gets cold outreach answered.
 *
 * Everything else on this screen measures the sending. This is the only thing
 * that measures the message, which is the one input entirely under your control
 * - and the findings are consistently counter-intuitive, so each one carries the
 * figure it comes from rather than asserting a rule.
 *
 * It scores and does not rewrite, and nothing acts on the result. A low score
 * has never stopped a send. */
function scoreCard(score) {
  if (!score) return el('p', { className: 'note' }, 'Press Preview to score this message.');
  const tone = score.score >= 0.8 ? 'ok' : score.score >= 0.5 ? 'warn' : 'bad';
  return el('div', {},
    el('div', { className: 'kv' },
      el('span', {}, el('strong', { className: tone }, `${score.passed} of ${score.total}`)),
      el('span', { className: 'note' },
        `${score.words} words · subject ${score.subject_words} · `
        + `grade ${score.grade || '—'} · ${score.you} you / ${score.me} I`)),
    el('div', { className: 'mini mt-2' },
      ...score.notes.map((note) => el('div', { className: note.ok ? 'note' : 'warn' },
        el('strong', {}, note.ok ? '✓ ' : '! '),
        el('span', {}, `${note.check} — ${note.detail}`)))));
}

/* The whole editor is one form, so Enter in any field saves and the browser's
   own required-field handling is available. `novalidate` keeps the native
   bubble away - the messages below are better and stay on screen. */
$('t-form').onsubmit = guard(submitting($('t-save'), async (event) => {
  event.preventDefault();
  const template = currentTemplate();
  if (!template) return;
  const body = templateBody();

  clearFieldError('t-name');
  clearFieldError('t-form');
  if (!body.name) return fieldError('t-name', 'Give the message a name.');
  if (!body.subject.trim()) return fieldError('t-form', 'A message needs a subject.');
  if (!body.body.trim()) return fieldError('t-form', 'A message needs a body.');

  let saved;
  try {
    saved = await api(`/templates/${template.id}`, { method: 'PUT', body });
  } catch (error) {
    showTemplateProblem(error.message);
    throw error;
  }
  const changed = template.subject !== body.subject || template.body !== body.body;
  await loadTemplates();
  $('t-select').value = String(template.id);
  showTemplate();
  if (saved.warning) fieldError('t-step-warn', saved.warning, 'warn');
  toast(changed && template.approval.usable
    ? 'Saved. The wording changed, so approval was withdrawn — send it to '
      + 'yourself and approve it again.'
    : 'Saved. The next preview and every future send use this.',
    changed && template.approval.usable ? 'warn' : 'ok', 9000);
}, 'Saving…'));

