import { $, toast } from './dom.js';

export function guard(fn) {
  return async (...args) => {
    if (!fn) return undefined;
    try {
      return await fn(...args);
    } catch (error) {
      toast(error.message || String(error), 'bad', 10000);
      return undefined;
    }
  };
}

/* A submit is a state change, so it has to report one. Exactly one control in
 * this app used to lock while its request was in flight - the extraction
 * watcher - and every other one was double-clickable. Two of them mattered:
 * "Send this to me" puts a real message in your inbox, and Create makes a
 * campaign. Double-click either and you got two.
 *
 * Applied through onClick rather than at thirty call sites, so a handler added
 * later cannot quietly skip it. Restores on settle, success or failure, and
 * keeps the button's width so the row does not reflow under the cursor. */
export function submitting(node, fn, busy) {
  return async (...args) => {
    if (node.disabled) return undefined;
    const label = node.textContent;
    const width = node.getBoundingClientRect().width;
    node.disabled = true;
    node.dataset.busy = '1';
    if (busy) {
      node.style.minWidth = `${Math.round(width)}px`;
      node.textContent = busy;
    }
    try {
      return await fn(...args);
    } finally {
      // `data-managed` marks a control whose enabled state belongs to a render
      // function - c-template and c-ab-live go inert once a campaign is running.
      // Blindly re-enabling here would hand them back after the very request
      // that made them illegal.
      if (!node.dataset.managed) node.disabled = false;
      delete node.dataset.busy;
      if (busy) { node.textContent = label; node.style.minWidth = ''; }
    }
  };
}

/** The same lock, for a button built inside a generated table row.

    `onClick` binds by id and a row's buttons have none, so every row action in
    the app was double-clickable: Skip, Block, Unblock, Re-contact and all four
    triage decisions. Re-contact is the worst of them - its own handler is
    documented as "the one action here that can result in someone being mailed
    twice". */
export function rowAction(fn, busy = '…') {
  return guard((event) => submitting(event.currentTarget, () => fn(event), busy)());
}

export function onClick(id, fn, { busy = '' } = {}) {
  const node = $(id);
  if (!node) return;
  // Navigation and other pure-local handlers pass no busy label and are not
  // worth locking - there is no request to be in flight.
  const run = busy ? guard(submitting(node, fn, busy)) : guard(fn);
  node.onclick = (event) => {
    // `aria-disabled` rather than `disabled`, so the control keeps its place in
    // the tab order and can answer for itself. Every gated button in the product
    // funnels through here, so the refusal is written once.
    if (node.getAttribute('aria-disabled') === 'true') {
      event.preventDefault();
      if (node.dataset.why) toast(node.dataset.why, 'warn', 7000);
      return undefined;
    }
    return run(event);
  };
}

