import { guard, onClick } from '../core/actions.js';
import { $, el, icon } from '../core/dom.js';
import { VIEWS, goto, show } from '../core/router.js';

/* ------------------------------------------------------------ command palette */

/* Eight destinations and roughly forty actions. Pointing at all of them works,
 * but this is a console someone operates daily for weeks, and the fastest route
 * to "pause the campaign" should not be three clicks through a sidebar.
 *
 * Every entry here maps to a control that already exists on a screen; the
 * palette clicks it rather than duplicating its logic, so a command can never
 * drift away from the button it stands for.
 */

const COMMANDS = [
  ...Object.entries(VIEWS).map(([view, meta]) => ({
    label: `Go to ${meta.title}`, hint: meta.sub, icon: meta.icon, run: () => show(view),
  })),
  { label: 'Scan inbox for replies', where: 'Dashboard', icon: 'i-inbox',
    run: () => goto('dashboard', () => $('dash-scan').click()) },
  { label: 'Re-scan source files', where: 'Settings', icon: 'i-refresh',
    run: () => goto('settings', () => $('set-extract').click()) },
  { label: 'Verify Gmail login', where: 'Settings', icon: 'i-shield',
    run: () => goto('settings', () => $('set-smtp').click()) },
  { label: 'Send a test alert', where: 'Settings', icon: 'i-mail',
    run: () => goto('settings', () => $('set-notify').click()) },
  { label: 'Export everything contacted as CSV', where: 'Settings', icon: 'i-download',
    run: () => { window.location.href = '/api/export.csv'; } },
  { label: 'Send the current message to myself', where: 'Message', icon: 'i-mail',
    run: () => goto('templates', () => $('t-test').click()) },
  { label: 'Approve the current message', where: 'Message', icon: 'i-check',
    run: () => goto('templates', () => $('t-approve').click()) },
  { label: 'Check campaign readiness', where: 'Campaigns', icon: 'i-check',
    run: () => goto('campaign', () => $('a-check').click()) },
  { label: 'Build the send list', where: 'Campaigns', icon: 'i-send',
    run: () => goto('campaign', () => $('c-build-queue').click()) },
  { label: 'Generate a preview', where: 'Campaigns', icon: 'i-file',
    run: () => goto('campaign', () => $('c-preview').click()) },
  { label: 'Show the send list', where: 'Campaigns', icon: 'i-file',
    run: () => goto('campaign', () => $('q-show').click()) },
  { label: 'Pause the campaign', where: 'Campaigns', icon: 'i-stop',
    run: () => goto('campaign', () => $('c-pause').click()) },
  { label: 'Resume the campaign', where: 'Campaigns', icon: 'i-play',
    run: () => goto('campaign', () => $('c-resume').click()) },
  { label: 'Stop everything now', where: 'Emergency', icon: 'i-stop',
    run: () => $('kill').click() },
];

let paletteMatches = [];
let paletteIndex = 0;

function openPalette() {
  $('palette').hidden = false;
  $('palette-input').value = '';
  $('palette-input').focus();
  filterPalette('');
}

function closePalette() {
  $('palette').hidden = true;
  $('palette-input').blur();
}

function filterPalette(query) {
  const q = query.trim().toLowerCase();
  paletteMatches = q
    ? COMMANDS.filter((c) => `${c.label} ${c.where || ''} ${c.hint || ''}`.toLowerCase().includes(q))
    : COMMANDS;
  paletteIndex = 0;
  renderPalette();
}

function renderPalette() {
  const list = $('palette-list');
  if (!paletteMatches.length) {
    list.replaceChildren(el('div', { className: 'palette-empty' }, 'No matching command.'));
    return;
  }
  list.replaceChildren(...paletteMatches.map((command, index) => {
    const node = el('button', {
      className: 'palette-item', type: 'button', role: 'option',
    },
      icon(command.icon || 'i-arrow'),
      el('span', {}, command.label),
      command.where || command.hint
        ? el('span', { className: 'where' }, command.where || command.hint)
        : '');
    node.setAttribute('aria-selected', String(index === paletteIndex));
    node.onclick = () => { closePalette(); guard(command.run)(); };
    return node;
  }));
  list.children[paletteIndex]?.scrollIntoView({ block: 'nearest' });
}

$('palette-input').oninput = (event) => filterPalette(event.target.value);

$('palette-input').onkeydown = (event) => {
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    const step = event.key === 'ArrowDown' ? 1 : -1;
    paletteIndex = (paletteIndex + step + paletteMatches.length) % paletteMatches.length;
    renderPalette();
  } else if (event.key === 'Enter') {
    event.preventDefault();
    const command = paletteMatches[paletteIndex];
    if (command) { closePalette(); guard(command.run)(); }
  } else if (event.key === 'Escape') {
    closePalette();
  }
};

$('palette').onclick = (event) => { if (event.target === $('palette')) closePalette(); };
onClick('palette-open', openPalette);

document.addEventListener('keydown', (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    $('palette').hidden ? openPalette() : closePalette();
    return;
  }
  if (event.key === 'Escape') {
    if (!$('palette').hidden) return closePalette();
    // Escape also closes the recipient drawer, which previously had no keyboard
    // exit at all.
    $('drawer')?.remove();
  }
});

