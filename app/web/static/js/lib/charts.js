import { $, el } from '../core/dom.js';
import { ago, pct } from '../core/format.js';

/* ----------------------------------------------------------------- charts */
/* Hand-drawn SVG rather than a charting library: the page has no build step
   and loads nothing from a CDN, and these four shapes are less code than the
   glue any library would need. Colours come from CSS custom properties so the
   charts follow the theme instead of hardcoding it. */

const SVG_NS = 'http://www.w3.org/2000/svg';

function svg(tag, attrs = {}, ...kids) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  kids.flat().filter(Boolean).forEach((k) => node.append(k));
  return node;
}

function svgText(x, y, text, cls = 'c-label', anchor = 'middle') {
  const node = svg('text', { x, y, class: cls, 'text-anchor': anchor });
  node.textContent = String(text);
  return node;
}

function empty(message) {
  return el('div', { className: 'note' }, message);
}

/** Stacked daily bars: sent (of which replied, highlighted) plus bounced. */
export function dailyChart(days) {
  if (!days || !days.length) return empty('No sends yet.');
  const W = 720, H = 200, PAD_L = 34, PAD_B = 26, PAD_T = 10;
  const peak = Math.max(1, ...days.map((d) => d.sent + d.bounced + d.failed));
  const plotH = H - PAD_B - PAD_T;
  const slot = (W - PAD_L) / days.length;
  const barW = Math.max(2, slot * 0.68);

  const node = svg('svg', {
    viewBox: `0 0 ${W} ${H}`, class: 'chart', role: 'img',
    'aria-label': `Daily sending over ${days.length} days`,
  });

  // Gridlines with real values - a bar chart with no scale is a decoration.
  for (let i = 0; i <= 2; i += 1) {
    const value = Math.round((peak / 2) * i);
    const y = PAD_T + plotH - (value / peak) * plotH;
    node.append(svg('line', { x1: PAD_L, y1: y, x2: W, y2: y, class: 'c-grid' }));
    node.append(svgText(PAD_L - 6, y + 4, value, 'c-label', 'end'));
  }

  days.forEach((day, i) => {
    const x = PAD_L + i * slot + (slot - barW) / 2;
    let y = PAD_T + plotH;
    const scale = (n) => (n / peak) * plotH;

    for (const [count, cls] of [
      [day.sent - day.replied, 'c-sent'],
      [day.replied, 'c-replied'],
      [day.bounced + day.failed, 'c-bounced'],
    ]) {
      if (count <= 0) continue;
      const h = scale(count);
      y -= h;
      node.append(svg('rect', { x, y, width: barW, height: h, class: cls, rx: 1 },
        svg('title', {}, titleText(`${day.day}: ${count} ${cls.slice(2)}`))));
    }
    // Weekly ticks only; 30 labels on a 720px axis is an unreadable smear.
    if (i % 7 === 0 || i === days.length - 1) {
      node.append(svgText(x + barW / 2, H - 8, day.day.slice(5), 'c-label'));
    }
  });

  const totals = days.reduce((a, d) => ({
    sent: a.sent + d.sent, replied: a.replied + d.replied,
    bounced: a.bounced + d.bounced + d.failed,
  }), { sent: 0, replied: 0, bounced: 0 });

  return el('div', {},
    node,
    el('div', { className: 'legend' },
      swatch('c-sent', `${totals.sent - totals.replied} awaiting reply`),
      swatch('c-replied', `${totals.replied} replied`),
      swatch('c-bounced', `${totals.bounced} bounced or failed`)));
}

function titleText(text) {
  return document.createTextNode(text);
}

function swatch(cls, label) {
  return el('span', { className: 'legend-item' },
    el('span', { className: `swatch ${cls}` }), label);
}

/** One horizontal bar split by status - the whole list in a single picture. */
export function statusChart(rows) {
  if (!rows || !rows.length) return empty('Nothing extracted yet.');
  const total = rows.reduce((sum, r) => sum + r.count, 0);
  if (!total) return empty('Nothing extracted yet.');

  const W = 720, H = 34;
  const node = svg('svg', {
    viewBox: `0 0 ${W} ${H}`, class: 'chart chart-thin', role: 'img',
    'aria-label': 'Recipients by status',
  });
  let x = 0;
  rows.forEach((row) => {
    const width = (row.count / total) * W;
    node.append(svg('rect', {
      x, y: 0, width, height: H, class: `c-status c-${row.status}`,
    }, svg('title', {}, titleText(`${row.status}: ${row.count} (${pct(row.share)})`))));
    x += width;
  });

  return el('div', {},
    node,
    el('div', { className: 'legend' },
      ...rows.map((r) => swatch(`c-${r.status}`, `${r.status} ${r.count.toLocaleString()}`))));
}

/** What the replies were actually made of.

    A campaign's reply count is one number and covers several different events:
    someone asking for a call, someone declining, someone's mail server saying
    they are on holiday. They were counted together where they were counted at
    all, and the automatic ones were counted nowhere - so eight companies had
    answered campaign #9 and every number in the product said five.

    The automatic segment is deliberately the quietest colour on the bar. Its
    width is the answer to "how much of this is a person", which is the only
    reason the total is worth showing next to the rate. */
const REPLY_KINDS = [
  ['interest', 'wants to talk'],
  ['unknown', 'needs reading'],
  ['on_file', 'kept on file'],
  ['refusal', 'declined'],
  ['opt_out', 'asked to stop'],
  ['auto', 'automatic'],
];

export function replyMixChart(byKind) {
  // Counts, not a list of replies: the list is capped at fifty, so counting it
  // would chart fifty of sixty and call that the total.
  const counts = byKind || {};
  const total = Object.values(counts).reduce((sum, n) => sum + n, 0);
  if (!total) {
    return empty('No replies yet. They usually take several days.');
  }
  // An unrecognised kind is still counted, under its own name: a reply missing
  // from the picture is the failure this chart exists to fix.
  const known = new Set(REPLY_KINDS.map(([kind]) => kind));
  const present = [
    ...REPLY_KINDS.filter(([kind]) => counts[kind] > 0),
    ...Object.keys(counts).filter((kind) => !known.has(kind) && counts[kind] > 0)
      .map((kind) => [kind, kind]),
  ];

  const W = 720, H = 34;
  const node = svg('svg', {
    viewBox: `0 0 ${W} ${H}`, class: 'chart chart-thin', role: 'img',
    'aria-label': `${total} replies by kind`,
  });
  let x = 0;
  present.forEach(([kind, label]) => {
    const count = counts[kind];
    const width = (count / total) * W;
    node.append(svg('rect', { x, y: 0, width, height: H, class: `c-status c-${kind}` },
      svg('title', {}, titleText(`${label}: ${count} of ${total}`))));
    x += width;
  });

  const human = total - (counts.auto || 0);
  return el('div', {},
    node,
    el('div', { className: 'legend' },
      ...present.map(([kind, label]) => swatch(`c-${kind}`, `${label} ${counts[kind]}`))),
    el('p', { className: 'note' },
      `${total} repl${total === 1 ? 'y' : 'ies'} in total — `
      + `${human} from a person, ${total - human} automatic.`));
}

/** Which addresses answered.

    A count says something happened and not who with, and the address is the
    whole point: it is what you open Gmail and search for. Tagged by kind so an
    out-of-office is distinguishable from a question at a glance rather than by
    opening each one.

    `withCampaign` names the campaign on each row, for the Stats screen with no
    campaign filter set - where the context is otherwise something you would have
    to go and look up. */
const KIND_WORD = {
  interest: 'wants to talk',
  refusal: 'declined',
  on_file: 'kept on file',
  opt_out: 'asked to stop',
  auto: 'automatic',
};

export function replierList(repliers, { withCampaign = false, limit = 50 } = {}) {
  const rows = repliers || [];
  if (!rows.length) return empty('Nobody has answered yet.');
  return el('div', {},
    el('div', { className: 'mini' }, ...rows.map((reply) =>
      el('div', { title: reply.subject || '' },
        // The id first: it is the handle that still means something after a
        // re-extraction, and short enough not to crowd the address.
        reply.id ? el('span', { className: 'note mono' }, `${reply.id}  `) : '',
        el('span', { className: 'mono' }, reply.email),
        el('span', { className: 'note' }, `  ${ago(reply.received_at)}`),
        withCampaign && reply.campaign
          ? el('span', { className: 'note' }, `  · ${reply.campaign}`)
          : '',
        KIND_WORD[reply.kind]
          ? el('span', { className: `tag ${reply.automatic ? '' : 'clean'}` },
               KIND_WORD[reply.kind])
          : '',
        // Only when it is a guess. Marking the exact ones would be noise on
        // every row; marking the inferred ones is the information.
        reply.matched_by === 'recent'
          ? el('span', { className: 'note', title:
              'Attributed to the most recent message sent to them, not to one this '
              + 'reply names. Right more often than not, and still a guess.' },
              '  ~')
          : ''))),
    rows.length >= limit
      ? el('p', { className: 'note mt-2' }, `Showing the ${limit} most recent.`)
      : '');
}

/** Reply rate per variant, with the sample size beside it.
    A rate on nine sends is noise, and showing it without the count invites
    acting on it. */
/** Which message earns replies — and whether that question can be answered yet.
 *
 * Two changes of substance sit behind this. The replies counted are now replies
 * to *this message*, matched by Message-ID, rather than "this person has replied
 * to something" — which used to credit an initial and both follow-ups with the
 * same single answer. And every row now carries how far a verdict is, because
 * the honest answer is usually "not from here": at fifty sends a day, a small
 * copy change is not a testable question, and a bare "20.0%" over five sends was
 * the same acting-on-noise failure the kind table was taught out of. */
export function variantChart(rows) {
  const withSends = (rows || []).filter((r) => r.sent > 0);
  if (!withSends.length) return empty('Nothing sent yet — no variants to compare.');
  const best = Math.max(...withSends.map((r) => r.reply_rate), 0.0001);

  const distance = (row) => {
    if (row.decided) return 'enough sent to compare this fairly';
    if (!row.sample_needed) return '';
    const days = row.days_remaining;
    const wait = days > 60 ? 'more than two months' : `about ${days} sending days`;
    return `${row.sends_remaining.toLocaleString()} more would be the earliest a `
      + `doubling could be called — ${wait} away, and that is the optimistic end`;
  };

  return el('div', { className: 'vbars' }, ...withSends.map((row) => el('div', {},
    el('div', { className: 'kv' },
      el('span', {}, `${row.template} (${row.variant})`),
      el('span', { className: 'note' },
        `${row.replied}/${row.sent} · ${pct(row.reply_rate)}`)),
    el('div', { className: 'bar' },
      el('span', { style: `width:${Math.round((row.reply_rate / best) * 100)}%` })),
    // The interval, always. A rate without one invites reading five sends as a
    // finding, which is exactly what this panel used to do.
    row.low !== undefined
      ? el('div', { className: 'note' },
          `plausibly ${pct(row.low)}–${pct(row.high)} — ${distance(row)}`)
      : (row.sent < 30
          ? el('div', { className: 'note' }, `only ${row.sent} sent — too few to trust yet`)
          : ''))));
}

/* Four charts, each answering a question the screen could not answer before.
   None is here because it looks good.

   No entrance animation on any of them: Stats renders on every visit to the
   tab, and a chart that animates itself in several times a day stops being
   information. The funnel is the one exception and it earns it - its shape is
   the message, so the bars grow once on first paint and never again. */

/** Where the list leaks: sent -> delivered -> replied.
    Three numbers that were on the page separately and never in a line, so it
    was impossible to see which step lost people. */
export function funnelChart(stats) {
  const sent = stats.sent_total || 0;
  if (!sent) return empty('Nothing sent yet — no funnel to draw.');
  const delivered = Math.max(0, sent - (stats.bounced || 0));
  const replied = stats.replied || 0;

  const stages = [
    { label: 'Sent', value: sent, cls: 'c-sent' },
    { label: 'Delivered', value: delivered, cls: 'c-status c-sent' },
    { label: 'Replied', value: replied, cls: 'c-replied' },
  ];

  return el('div', { className: 'funnel' }, ...stages.map((stage, i) => {
    const share = stage.value / sent;
    const previous = i === 0 ? stage.value : stages[i - 1].value;
    const lost = previous - stage.value;
    return el('div', { className: 'funnel-row' },
      el('div', { className: 'kv' },
        el('span', {}, stage.label),
        el('span', { className: 'note' },
          `${stage.value.toLocaleString()} · ${pct(share)}`
          + (i && lost ? `  (−${lost.toLocaleString()})` : ''))),
      el('div', { className: 'bar funnel-bar' },
        // scaleX rather than width: see the note in app.css. A hair of scale is
        // kept at zero so an empty stage is still visibly a bar.
        el('span', {
          className: stage.cls,
          style: `--share:${Math.max(share, 0.006)}`,
        })));
  }));
}

/** Am I on pace? Cumulative contacted against the size of the list.
    The daily bars answer "what happened each day" and never answered this. */
export function cumulativeChart(days, total) {
  if (!days || !days.length) return empty('No sends yet.');
  const W = 720, H = 180, PAD_L = 44, PAD_B = 24, PAD_T = 10;
  const plotH = H - PAD_B - PAD_T;

  let running = 0;
  const points = days.map((d, i) => {
    running += d.sent;
    return { x: PAD_L + (i / Math.max(1, days.length - 1)) * (W - PAD_L), y: running, day: d.day };
  });
  // Scaled against the list, not against the highest bar: the question is how
  // much of the list is done, and a curve rescaled to its own maximum always
  // looks finished.
  const peak = Math.max(total || 0, running, 1);

  const node = svg('svg', {
    viewBox: `0 0 ${W} ${H}`, class: 'chart', role: 'img',
    'aria-label': `Cumulative contacted, ${running} of ${peak}`,
  });
  for (let i = 0; i <= 2; i += 1) {
    const value = Math.round((peak / 2) * i);
    const y = PAD_T + plotH - (value / peak) * plotH;
    node.append(svg('line', { x1: PAD_L, y1: y, x2: W, y2: y, class: 'c-grid' }));
    node.append(svgText(PAD_L - 6, y + 4, value.toLocaleString(), 'c-label', 'end'));
  }

  const at = (p) => `${p.x},${PAD_T + plotH - (p.y / peak) * plotH}`;
  node.append(svg('polyline', {
    points: points.map(at).join(' '), class: 'c-line', fill: 'none',
  }));
  node.append(svg('polygon', {
    points: `${PAD_L},${PAD_T + plotH} ${points.map(at).join(' ')} ${W},${PAD_T + plotH}`,
    class: 'c-area',
  }));

  const done = total ? running / total : 0;
  return el('div', {},
    node,
    el('p', { className: 'note' },
      `${running.toLocaleString()} contacted`
      + (total ? ` of ${total.toLocaleString()} in the list — ${pct(done)}` : '')));
}

/** Which of the 36 files is worth re-scraping.
    The table under it showed sends only: how many you chose to write, not how
    many answered. */
export function sourceChart(rows) {
  const withSends = (rows || []).filter((r) => r.sent > 0);
  if (!withSends.length) return empty('Nothing sent yet — no files to compare.');
  const best = Math.max(...withSends.map((r) => r.reply_rate), 0.0001);

  return el('div', { className: 'vbars' }, ...withSends.slice(0, 12).map((row) =>
    el('div', {},
      el('div', { className: 'kv' },
        el('span', { className: 'mono' }, row.source),
        el('span', { className: 'note' },
          `${row.replied}/${row.sent} · ${pct(row.reply_rate)}`)),
      el('div', { className: 'bar' },
        el('span', { style: `width:${Math.round((row.reply_rate / best) * 100)}%` })),
      // The same honesty the variant chart already applies: a rate on nine
      // sends is noise, and showing it bare invites acting on it.
      row.sent < 30
        ? el('div', { className: 'note' }, `only ${row.sent} sent — too few to trust yet`)
        : '')));
}

/** Are the follow-ups earning their keep?
    Send.step carried this all along and nothing read it. */
/** Initial messages against follow-ups.
 *
 * The replies here are replies to *that step*, matched by Message-ID. This
 * counted "has this person replied to anything" until now, so one answer scored
 * a reply for the initial row and the follow-ups row alike and the comparison
 * the panel exists to make was between two inflated numbers.
 *
 * Bounces beside them, which it never had: a follow-up cannot bounce for a
 * reason the initial did not, so a gap there is the list decaying between the
 * two rather than anything about the message. */
export function stepChart(rows) {
  const withSends = (rows || []).filter((r) => r.sent > 0);
  if (!withSends.length) return empty('Nothing sent yet.');
  if (withSends.length === 1) {
    const only = withSends[0];
    return el('p', { className: 'note' },
      `Only ${only.group} sent so far — ${only.sent} message(s), `
      + `${only.replied} repl${only.replied === 1 ? 'y' : 'ies'}. `
      + 'The comparison appears once follow-ups start going out.');
  }
  const best = Math.max(...withSends.map((r) => r.reply_rate), 0.0001);
  const worst = Math.max(...withSends.map((r) => r.bounce_rate || 0), 0.0001);
  return el('div', { className: 'vbars' }, ...withSends.map((row) =>
    el('div', {},
      el('div', { className: 'kv' },
        el('span', {}, row.group === 'initial' ? 'Initial message' : 'Follow-ups'),
        el('span', { className: 'note' },
          `${row.replied}/${row.sent} · ${pct(row.reply_rate)}`)),
      el('div', { className: 'bar' },
        el('span', { className: 'c-replied',
          style: `width:${Math.round((row.reply_rate / best) * 100)}%` })),
      row.bounce_rate !== undefined
        ? el('div', { className: 'bar' },
            el('span', { className: 'c-bounced',
              style: `width:${Math.round((row.bounce_rate / worst) * 100)}%` }))
        : '',
      row.bounce_rate !== undefined
        ? el('div', { className: 'note' },
            `${pct(row.reply_rate)} reply · ${pct(row.bounce_rate)} bounce`)
        : '')));
}

/** Why addresses bounce — the one bounce breakdown that changes what you do.
 *
 * The rate is charted three ways already: daily, per source file, per address
 * kind. All three answer "how much" and none answered "what kind of problem",
 * because the reason was parsed out of every DSN and thrown away. A rate made
 * of no-such-mailbox says clean the list; the same rate made of blocked says
 * stop sending and wait. */
export function bounceReasonChart(rows) {
  const found = (rows || []).filter((r) => r.count > 0);
  if (!found.length) return empty('No bounces in this view — nothing to explain.');
  const worst = Math.max(...found.map((r) => r.count), 1);
  // Reputation is the one that means something categorically different, so it
  // is the one that reads differently.
  const tone = (r) => (r.reason === 'blocked' ? 'bad'
    : r.reason === 'mailbox_full' ? 'note' : 'warn');

  return el('div', { className: 'vbars' }, ...found.map((row) => el('div', {},
    el('div', { className: 'kv' },
      el('span', { className: tone(row) }, row.label),
      el('span', { className: 'note' }, `${row.count} · ${pct(row.share)}`)),
    el('div', { className: 'bar' },
      el('span', { className: row.reason === 'blocked' ? 'c-bounced' : '',
        style: `width:${Math.round((row.count / worst) * 100)}%` })),
    el('div', { className: 'note' }, row.means))));
}

/** Whether the MX sweep is earning its keep.
 *
 * It runs every three hours and nothing has ever measured what it prevents.
 * "Live domain" is the honest measure of how much of the bounce rate is guessed
 * addresses — no DNS check could have caught those. "No MX record" means the
 * sweep knew and the message went anyway, which is a bug rather than a
 * statistic. */
export function bounceMxChart(rows) {
  const found = (rows || []).filter((r) => r.count > 0);
  if (!found.length) return empty('No bounces in this view.');
  const worst = Math.max(...found.map((r) => r.count), 1);
  return el('div', { className: 'vbars' }, ...found.map((row) => el('div', {},
    el('div', { className: 'kv' },
      el('span', { className: row.state === 'dead' ? 'bad' : '' }, row.label),
      el('span', { className: 'note' }, `${row.count} · ${pct(row.share)}`)),
    el('div', { className: 'bar' },
      el('span', { style: `width:${Math.round((row.count / worst) * 100)}%` })),
    el('div', { className: 'note' }, row.means))));
}

/** How much of the reply attribution is known and how much is inferred.
 *
 * `In-Reply-To` and `References` are the reply naming the message it answers;
 * recency is the fallback guess. Every reply stored before sends recorded their
 * Message-ID is the third kind, and a figure built partly on inference should
 * say so where it is read rather than only in a docstring. */
export function attributionNote(counts) {
  const exact = (counts?.in_reply_to || 0) + (counts?.references || 0);
  const guessed = counts?.recent || 0;
  if (!exact && !guessed) return '';
  if (!guessed) {
    return el('p', { className: 'note' },
      `All ${exact} named the message they answer.`);
  }
  return el('p', { className: 'note' },
    `${exact} of ${exact + guessed} name the message they answer; `
    + `${guessed} ${guessed === 1 ? 'is' : 'are'} attributed to the most recent `
    + 'message instead — which is a guess, and right more often than not. '
    + 'Replies to messages sent before the Message-ID was recorded can only ever '
    + 'be the second kind.');
}


/** Which scraped file is poisoning the list.

    `sourceChart` above answers "which file earns replies". This is the same
    question with the other sign, and it was unanswerable: a file full of dead
    addresses is the most likely way this account gets suspended, and nothing
    counted bounces per file. On this corpus every bounce so far came from one
    of the three files in play.

    Scaled against the pause threshold rather than against the worst row, so a
    file at 2% looks like 2% instead of filling the bar for being the worst of a
    healthy set. */
export function bounceSourceChart(rows, threshold = 0.05) {
  const withSends = (rows || []).filter((r) => r.contacted > 0);
  if (!withSends.length) return empty('Nothing sent yet — no files to compare.');

  const ranked = [...withSends].sort((a, b) => b.bounce_rate - a.bounce_rate).slice(0, 12);
  const ceiling = Math.max(threshold * 2, ...ranked.map((r) => r.bounce_rate), 0.0001);

  return el('div', { className: 'vbars' }, ...ranked.map((row) => {
    const over = row.bounce_rate >= threshold;
    return el('div', {},
      el('div', { className: 'kv' },
        el('span', { className: 'mono' }, row.source),
        el('span', { className: over ? 'warn' : 'note' },
          `${row.bounced}/${row.contacted} · ${pct(row.bounce_rate)}`)),
      el('div', { className: 'bar' },
        el('span', {
          className: over ? 'c-bounced' : '',
          style: `width:${Math.round((row.bounce_rate / ceiling) * 100)}%`,
        })),
      // The same restraint the reply chart uses. A 50% bounce rate on two
      // addresses is one bad address, not a bad file.
      row.contacted < 30
        ? el('div', { className: 'note' }, `only ${row.contacted} contacted — too few to trust yet`)
        : '');
  }));
}

/** The number that can get the account suspended, before it fires.

    A bounce rate crossing the threshold pauses every campaign automatically.
    Until now the first anyone heard of it was that pause; the trend was
    nowhere, so there was no way to watch it climbing. The threshold is drawn as
    a line for the same reason: a percentage means nothing without the number it
    is being measured against. */
/** What kind of address is worth writing to.

    Bounce rate and reply rate together, because either alone gives the wrong
    answer: a kind that bounces is only worth dropping if it is not also the one
    answering, and `contact@` addresses were being judged on their bounce rate
    while nobody had checked what they earned.

    The sample sits beside every rate. Four bounces out of twenty-five reads as
    16% and means almost nothing, and a chart that shows the 16% without the 25
    is an invitation to act on noise - the same honesty `sourceChart` and
    `variantChart` already apply. */
export function kindChart(rows, { minSample = 30 } = {}) {
  const kinds = (rows || []).filter((r) => r.contacted > 0);
  if (!kinds.length) return empty('Nothing sent yet — no kinds to compare.');
  const worst = Math.max(...kinds.map((r) => r.bounce_rate), 0.0001);
  const best = Math.max(...kinds.map((r) => r.reply_rate), 0.0001);

  return el('div', { className: 'vbars' }, ...kinds.map((row) => el('div', {},
    el('div', { className: 'kv' },
      el('span', {}, row.label),
      el('span', { className: 'note' },
        `${row.replied}/${row.contacted} replied · ${row.bounced} bounced`)),
    el('div', { className: 'bar' },
      el('span', { className: 'c-replied',
        style: `width:${Math.round((row.reply_rate / best) * 100)}%` })),
    el('div', { className: 'bar' },
      el('span', { className: 'c-bounced',
        style: `width:${Math.round((row.bounce_rate / worst) * 100)}%` })),
    el('div', { className: 'note' },
      `${pct(row.reply_rate)} reply · ${pct(row.bounce_rate)} bounce`
      + (row.contacted < minSample
        ? ` — only ${row.contacted} sent, too few to trust yet`
        : ` — at least ${pct(row.bounce_floor)} bounce allowing for the sample`)))));
}

/** When the bounce guard stops blocking, and the arithmetic behind it.
 *
 * Shows its working on purpose. These are projected numbers that decide whether
 * sending restarts by itself, and a date with nothing under it is something you
 * either take on faith or ignore - so every row carries the fraction it divided,
 * the plausible range for that sample, and what left the window since the row
 * above it. A reader can check the table against itself.
 *
 * Three states, not two. A row that stops blocking because the rate fell is a
 * different fact from one that stops because the sample fell under the floor,
 * and the second is not good news - it is the guard abstaining. They are never
 * given the same colour. */
export function forecastChart(forecast, threshold = 0.05) {
  if (!forecast || !forecast.days?.length) return empty('Nothing sent yet.');
  const rows = forecast.days;

  const when = (iso) => {
    const at = new Date(iso);
    return at.toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' })
      + ` at ${String(at.getHours()).padStart(2, '0')}:${String(at.getMinutes()).padStart(2, '0')}`;
  };
  const tone = { blocks: 'bad', clear: 'ok', no_sample: 'note' };
  const word = {
    blocks: 'over the line',
    clear: 'under the line',
    no_sample: 'not enough evidence',
  };

  const head = forecast.blocking_now
    ? (forecast.clears_at
        ? el('div', {},
            el('div', { className: 'big' }, when(forecast.clears_at)),
            el('div', { className: 'k' }, 'the bounce rate comes back under the line'),
            forecast.clear_until
              ? el('p', { className: 'note' },
                  `Briefly — on these numbers it goes back over at ${when(forecast.clear_until)}. `
                  + 'Sending is what keeps it under: every clean message widens the gap, '
                  + 'and this projection assumes none are sent.')
              : '')
        : el('div', {},
            el('div', { className: 'big bad' }, 'Not within ' + rows.length + ' days'),
            el('div', { className: 'k' }, 'the rate does not come back under the line on its own')))
    : el('div', {},
        el('div', { className: 'big ok' }, 'Nothing is blocked'),
        el('div', { className: 'k' },
           `${pct(forecast.rate)} over the last ${forecast.window_days} days`));

  // The sum, written out. A percentage on its own is a number to believe; a
  // fraction beside it is one to check.
  const sum = el('p', { className: 'note' },
    `Right now: ${forecast.bounced} bounced ÷ ${forecast.contacted} contacted = `,
    el('strong', {}, pct(forecast.rate)),
    `, and the line is ${pct(threshold)}.`);

  const margin = forecast.margin
    ? el('p', { className: 'warn' },
        `When it clears there is ${pct(forecast.margin.points_under)} of room: `
        + `${forecast.margin.bounced}/${forecast.margin.contacted}. `
        + (forecast.margin.one_more_bounce_repauses
            ? `One more bounce takes it to ${pct(forecast.margin.rate_after_one_more_bounce)} `
              + `and it stops again — expected, not a fault. It takes about `
              + `${forecast.margin.clean_sends_for_headroom} clean sends before that `
              + 'stops being true.'
            : 'One more bounce would not put it back over.'))
    : '';

  const table = el('table', { 'aria-label': 'Projected bounce rate by day' },
    el('thead', {}, el('tr', {},
      el('th', {}, 'Day'), el('th', {}, 'Bounced ÷ contacted'), el('th', {}, 'Rate'),
      el('th', {}, 'Plausibly'), el('th', {}, 'Leaves the window'), el('th', {}, ''))),
    el('tbody', {}, ...rows.map((row) => el('tr', {},
      el('td', { className: 'mono' }, row.day),
      el('td', { className: 'mono' }, `${row.bounced} ÷ ${row.contacted}`),
      el('td', { className: tone[row.state] === 'bad' ? 'warn' : '' }, pct(row.rate)),
      el('td', { className: 'note' }, `${pct(row.low)}–${pct(row.high)}`),
      el('td', { className: 'note' },
         row.ages_out
           ? `${row.ages_out.people} people, ${row.ages_out.bounced} bounced`
           : '—'),
      el('td', { className: tone[row.state] }, word[row.state])))));

  return el('div', {}, head, sum, margin, el('div', { className: 'wide-scroll mt-3' }, table));
}

export function deliverabilityChart(days, threshold = 0.05) {
  const active = (days || []).filter((d) => d.sent > 0 || d.bounced > 0);
  if (!active.length) return empty('Nothing sent yet — no deliverability to plot.');

  const W = 720, H = 150, PAD_L = 44, PAD_B = 22, PAD_T = 10;
  const plotH = H - PAD_B - PAD_T;
  const rate = (d) => (d.sent + d.bounced ? d.bounced / (d.sent + d.bounced) : 0);
  // Never below the threshold, so the line stays on the chart even on a clean
  // run - a plot rescaled to its own maximum makes 0.4% look alarming.
  const peak = Math.max(threshold * 1.4, ...active.map(rate), 0.0001);
  const y = (v) => PAD_T + plotH - (v / peak) * plotH;

  const node = svg('svg', {
    viewBox: `0 0 ${W} ${H}`, class: 'chart', role: 'img',
    'aria-label': `Bounce rate per day against a ${pct(threshold)} threshold`,
  });
  for (let i = 0; i <= 2; i += 1) {
    const value = (peak / 2) * i;
    node.append(svg('line', { x1: PAD_L, y1: y(value), x2: W, y2: y(value), class: 'c-grid' }));
    node.append(svgText(PAD_L - 6, y(value) + 4, pct(value), 'c-label', 'end'));
  }
  node.append(svg('line', {
    x1: PAD_L, y1: y(threshold), x2: W, y2: y(threshold), class: 'c-threshold',
  }));
  node.append(svgText(W - 4, y(threshold) - 5, `pauses at ${pct(threshold)}`, 'c-label', 'end'));

  const step = (W - PAD_L) / Math.max(1, active.length - 1);
  const points = active.map((d, i) => `${PAD_L + i * step},${y(rate(d))}`).join(' ');
  node.append(svg('polyline', { points, class: 'c-line', fill: 'none' }));

  const worst = active.reduce((a, b) => (rate(b) > rate(a) ? b : a));
  return el('div', {},
    node,
    el('p', { className: 'note' },
      `Worst day ${worst.day} at ${pct(rate(worst))}.`
      + ` Sending pauses above ${pct(threshold)} sustained over a week.`
      + ' A separate check watches the last hour and stops a sudden spike,'
      + ' which a daily average like this one cannot show.'));
}
