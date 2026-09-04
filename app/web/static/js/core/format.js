import { $, el, icon } from './dom.js';

export function emptyState(iconName, title, body, action) {
  return el('div', { className: 'empty' },
    icon(iconName, 26),
    el('h3', {}, title),
    el('p', {}, body),
    action || '');
}

export const pct = (rate) => `${((rate || 0) * 100).toFixed(1)}%`;

export function bar(percent) {
  const filled = Math.max(0, Math.min(100, Math.round(percent || 0)));
  return el('div', { className: 'bar' }, el('span', { style: `width:${filled}%` }));
}

export function line(label, value, ok) {
  return el('div', { className: 'kv' },
    el('span', { className: 'note' }, label),
    el('span', { className: ok ? 'ok' : 'warn' }, value));
}

export function ago(iso) {
  if (!iso) return '';
  const seconds = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (seconds < 90) return 'just now';
  if (seconds < 5400) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 172800) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}

export function countdown(iso) {
  if (!iso) return 'idle';
  const seconds = Math.round((new Date(iso).getTime() - Date.now()) / 1000);
  if (seconds <= 0) return 'now';
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  return `${Math.round(seconds / 3600)}h`;
}

export function stat(value, key, hint = '') {
  return el('div', { className: 'stat' },
    el('div', { className: 'n' }, value),
    el('div', { className: 'k' }, key),
    hint ? el('div', { className: 'note' }, hint) : '');
}

