export const $ = (id) => document.getElementById(id);
export const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(document.createElement(tag), props);
  kids.flat().forEach((k) => node.append(k?.nodeType ? k : document.createTextNode(String(k))));
  return node;
};

export function toast(message, kind = 'ok', ms = 5000) {
  const node = el('div', { className: kind }, message);
  $('toast').append(node);
  // Animated out rather than deleted mid-frame: an element vanishing with no
  // transition reads as a glitch, and the exit direction matches the entrance
  // so it is obvious the message left rather than was replaced.
  setTimeout(() => {
    node.classList.add('leaving');
    setTimeout(() => node.remove(), 160);
  }, ms);
}

/* Placeholders shaped like the content that replaces them, so the panel does
   not resize when real data lands. */
export function skeleton(rows = 3, tall = false) {
  return el('div', {},
    ...Array.from({ length: rows }, (_, i) =>
      el('div', { className: `skel ${tall && i === 0 ? 'tall' : i % 2 ? 'half' : 'wide'}` })));
}

export function showSkeletons(...ids) {
  ids.forEach((id) => $(id)?.replaceChildren(skeleton(id.startsWith('dash-') ? 3 : 4, true)));
}

export const icon = (name, size = 15) => {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('width', size);
  svg.setAttribute('height', size);
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  use.setAttribute('href', `#${name}`);
  svg.append(use);
  return svg;
};

