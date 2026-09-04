import { $ } from './dom.js';

/* Field-level errors. `aria-invalid` and `aria-describedby` are what make the
   message reach a screen reader at the moment the field is focused, rather than
   flashing past in a corner of the page it never visits. */
export function fieldError(id, message, kind = 'bad') {
  const input = $(id);
  const slot = $(`${id}-err`);
  if (slot) {
    slot.textContent = message;
    slot.hidden = !message;
    slot.classList.toggle('is-warn', kind === 'warn');
  }
  if (input && input.tagName !== 'P') {
    if (kind === 'warn' || !message) input.removeAttribute('aria-invalid');
    else input.setAttribute('aria-invalid', 'true');
    if (message && kind !== 'warn') input.focus();
  }
}

export const clearFieldError = (id) => fieldError(id, '');
