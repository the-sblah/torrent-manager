// The per-torrent drawer: what the table cannot show without becoming
// unreadable. Deep inspection (peers, pieces) stays a click through to the
// instance's own Web UI.

import { $, el, fill, on } from './dom.js';
import { api } from './api.js';
import * as fmt from './format.js';
import { toast, reportError } from './actions.js';

let currentKey = null;

/** Open the drawer for a torrent key. */
export async function open(key) {
  const [instance, hash] = splitKey(key);
  currentKey = key;
  $('#drawer').hidden = false;
  $('#drawer-title').textContent = 'Loading…';
  fill($('#drawer-body'), el('p', { class: 'hint' }, 'Fetching detail…'));

  try {
    const [detail, history] = await Promise.all([
      api.get(`torrents/${instance}/${hash}`),
      api.get(`torrents/${instance}/${hash}/history`, { range: '7d' }).catch(() => ({ samples: [] })),
    ]);
    if (currentKey !== key) return; // the user moved on while we fetched
    render(detail, history.samples || []);
  } catch (err) {
    reportError(err, 'Could not load torrent');
    close();
  }
}

export function close() {
  currentKey = null;
  $('#drawer').hidden = true;
}

export function isOpen() { return currentKey !== null; }
export function openKey() { return currentKey; }

function render(t, samples) {
  $('#drawer-title').textContent = t.name;

  const trackerLine = t.tracker
    ? `${t.tracker.name || t.tracker.slug}${t.tracker.message ? ` — ${t.tracker.message}` : ''}`
    : 'unattributed';

  const note = el('textarea', { rows: '3', placeholder: 'Notes are local to this tool' });
  note.value = t.note || '';

  fill($('#drawer-body'),
    t.risk && t.risk !== 'none'
      ? el('div', { class: `obligations` },
        el('b', {}, `${fmt.riskLabel(t.risk)}: `), t.risk_reason || '')
      : null,

    el('dl', { class: 'kv' },
      row('Instance', t.instance_name),
      row('Tracker', trackerLine),
      row('State', fmt.stateLabel(t.state)),
      row('Size', fmt.bytes(t.size)),
      row('Progress', fmt.percent(t.progress)),
      row('Ratio', fmt.ratio(t.ratio)),
      row('Uploaded', fmt.bytes(t.uploaded)),
      row('Downloaded', fmt.bytes(t.downloaded)),
      row('Up / down', `${fmt.speed(t.up_speed)} / ${fmt.speed(t.dl_speed)}`),
      row('ETA', fmt.eta(t.eta)),
      row('Seeded for', fmt.duration(t.seeding_time)),
      row('Added', fmt.datetime(t.added_on)),
      row('Completed', t.completion_on ? fmt.datetime(t.completion_on) : '—'),
      row('Category', t.category || '—'),
      row('Tags', (t.tags || []).length ? t.tags.join(', ') : '—'),
      row('Save path', t.save_path || '—'),
      row('Infohash', el('span', { class: 'mono' }, t.hash)),
      t.also_on && t.also_on.length > 1
        ? row('Cross-seeded', `on ${fmt.plural(t.also_on.length, 'instance')}`)
        : null,
      t.content_key
        ? row('Same content', el('a', {
            href: `?view=content&q=${encodeURIComponent(t.name)}`,
            title: t.content_key,
          }, 'see every copy and which trackers are missing it'))
        : null),

    samples.length > 1 ? el('div', {},
      el('h3', {}, 'Upload, last 7 days'),
      sparkline(samples)) : null,

    el('h3', {}, 'Trackers'),
    el('div', { class: 'table-scroll' },
      el('table', { class: 'grid' },
        el('thead', {}, el('tr', {},
          el('th', {}, 'Host'), el('th', {}, 'Status'), el('th', {}, 'Message'))),
        el('tbody', {}, (t.trackers || []).map((tr) => el('tr', {},
          el('td', {}, tr.host || '—'),
          el('td', {}, trackerStatus(tr.status)),
          el('td', {}, tr.message || '—')))))),
    el('p', { class: 'hint' },
      'Announce URLs are shown host-only: the full URL contains your passkey.'),

    el('h3', {}, 'Note'),
    note,
    el('div', { class: 'card-actions' },
      el('button', {
        class: 'small primary',
        onClick: async () => {
          try {
            await api.put(`torrents/${t.instance}/${t.hash}/note`, { body: note.value });
            toast('ok', 'Note saved');
          } catch (err) { reportError(err, 'Could not save note'); }
        },
      }, 'Save note')));
}

function row(label, value) {
  return [el('dt', {}, label), el('dd', {}, value)];
}

// qBittorrent's tracker status enum.
function trackerStatus(status) {
  return ({
    0: 'disabled', 1: 'not contacted', 2: 'working', 3: 'updating', 4: 'not working',
    5: 'tracker error', 6: 'unreachable',
  })[status] || String(status);
}

/** A minimal inline sparkline. Drawn as SVG rather than pulled from a
    charting library: it is twenty lines and has no CDN to reach. */
function sparkline(samples) {
  const width = 460;
  const height = 56;
  const values = samples.map((s) => s.uploaded);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const step = width / Math.max(1, samples.length - 1);

  const points = values.map((v, i) => {
    const x = i * step;
    const y = height - ((v - min) / span) * (height - 6) - 3;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });

  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('class', 'sparkline');
  svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
  svg.setAttribute('preserveAspectRatio', 'none');
  svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label',
    `Upload grew by ${fmt.bytes(max - min)} over the window`);

  const area = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  area.setAttribute('class', 'area');
  area.setAttribute('d', `M0,${height} L${points.join(' L')} L${width},${height} Z`);

  const line = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  line.setAttribute('d', `M${points.join(' L')}`);

  svg.append(area, line);
  return el('div', {}, svg,
    el('p', { class: 'hint' }, `+${fmt.bytes(max - min)} uploaded in this window`));
}

function splitKey(key) {
  const i = key.indexOf(':');
  return [key.slice(0, i), key.slice(i + 1)];
}

/** Wire the close affordances once.
 *
 *  The caller supplies onClose so closing can update the URL: the drawer
 *  is part of the address, and closing it has to leave the address in a
 *  state that does not reopen it. */
export function bind(handlers = {}) {
  on($('#drawer-close'), 'click', handlers.onClose || close);
}
