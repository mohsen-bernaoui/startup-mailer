import { $ } from './dom.js';

export async function api(path, options = {}) {
  // A file upload is the one body that must not be serialised or labelled here.
  // Multipart carries its own Content-Type with a boundary the browser
  // generates, so setting the header ourselves makes the request unparseable at
  // the other end, and JSON.stringify on a FormData yields "{}".
  const multipart = options.body instanceof FormData;
  const response = await fetch(`/api${path}`, {
    headers: multipart ? {} : { 'Content-Type': 'application/json' },
    ...options,
    body: multipart ? options.body
      : options.body ? JSON.stringify(options.body) : undefined,
  });
  const text = await response.text();
  const data = text ? JSON.parse(text) : {};
  if (!response.ok) throw new Error(data.detail || `${response.status} ${response.statusText}`);
  return data;
}

