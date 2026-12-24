// The Trackers page: what you hold on each tracker, and how it stands
// against its policy. Read-only — a tracker, its policy, its upload rules
// and the library subcategories it takes are edited in Settings → Trackers,
// which each name here links to.

import { $, el, fill } from './dom.js';
import * as router from './router.js';
import { api } from './api.js';
import * as fmt from './format.js';
import * as actions from './actions.js';
import { svg, sparkline } from './viz.js';

// Which trackers are expanded, kept across re-renders so a refresh does
// not collapse the panel the operator is reading.
const expanded = new Set();

export function render(list) {
  const tbody = $('#tracker-table tbody');
  if (!list.length) {
    fill(tbody, el('tr', {}, el('td', { colspan: '11', class: 'empty' },
      'No trackers yet. They appear as torrents are attributed, or after a Prowlarr sync.')));
    return;
  }

  const rows = [];
  for (const k of list) {
    const isOpen = expanded.has(k.slug);
    const panel = el('tr', { hidden: !isOpen },
      el('td', { colspan: '11' }, el('div', { class: 'tracker-panel' },
        el('p', { class: 'hint' }, 'Loading…'))));

    rows.push(el('tr', {},
      el('td', {}, el('button', {
        class: 'expand-btn',
        'aria-expanded': isOpen ? 'true' : 'false',
        'aria-label': `Categories and tags for ${k.name}`,
        onClick: (e) => toggleTracker(e.currentTarget, k, panel),
      }, isOpen ? '▾' : '▸')),
      el('td', {}, el('a', {
        href: router.href('settings', { param: `trackers/${k.slug}` }),
        'data-route': '',
        title: `Edit ${k.name} in Settings`,
      }, k.name), healthBadge(k), announceBadge(k)),
      el('td', { class: 'num' }, String(k.torrents)),
      el('td', { class: 'num' }, fmt.bytes(k.size_bytes)),
      el('td', { class: 'num' }, fmt.bytes(k.uploaded)),
      el('td', { class: 'num' }, k.at_risk ? el('span', { class: 'badge warn' }, String(k.at_risk)) : '0'),
      el('td', { class: 'num' }, k.breached ? el('span', { class: 'badge danger' }, String(k.breached)) : '0'),
      el('td', { class: 'num' }, siteRatio(k)),
      el('td', { class: 'num site-downloaded' }, siteVolume(k, 'downloaded')),
      el('td', { class: 'num site-uploaded' }, siteVolume(k, 'uploaded')),
      el('td', { class: 'num' }, siteBuffer(k))));
    rows.push(panel);

    if (isOpen) loadTrackerPanel(k, panel);
  }
  fill(tbody, rows);
}

function toggleTracker(button, tracker, panel) {
  const open = !expanded.has(tracker.slug);
  if (open) expanded.add(tracker.slug);
  else expanded.delete(tracker.slug);

  button.textContent = open ? '▾' : '▸';
  button.setAttribute('aria-expanded', open ? 'true' : 'false');
  panel.hidden = !open;
  if (open) loadTrackerPanel(tracker, panel);
}

// Newznab group names. The normalised ids are what make categories
// comparable across trackers; the native ids are what you search with.
const NEWZNAB_GROUPS = {
  1000: 'Console', 2000: 'Movies', 3000: 'Audio', 4000: 'PC',
  5000: 'TV', 6000: 'XXX', 7000: 'Books', 8000: 'Other',
};

async function loadTrackerPanel(tracker, panel) {
  const slug = encodeURIComponent(tracker.slug);
  const body = panel.querySelector('td');
  try {
    const [cats, usage] = await Promise.all([
      api.get(`trackers/${slug}/categories`),
      api.get(`trackers/${slug}/usage`),
    ]);
    fill(body, el('div', { class: 'tracker-panel' },
      categoryColumn(tracker, cats.items || []),
      usageColumn(usage.items || [])));
  } catch (err) {
    fill(body, el('p', { class: 'error-text' },
      `Could not load categories: ${err.message}`));
  }
}

/** What the tracker offers: its Prowlarr taxonomy, grouped by normalised
    Newznab group so the same shape reads the same across trackers. */
function categoryColumn(tracker, cats) {
  if (!cats.length) {
    return el('div', {},
      el('h4', {}, 'Categories the tracker offers'),
      el('p', { class: 'hint' }, tracker.prowlarr_synced
        ? 'Prowlarr reports no categories for this indexer.'
        : 'Not synced from Prowlarr, so no taxonomy is known. Prowlarr provides this.'));
  }

  const groups = new Map();
  for (const c of cats) {
    const key = c.newznab || 0;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(c);
  }
  const ordered = [...groups.entries()].sort((a, b) => a[0] - b[0]);

  return el('div', {},
    el('h4', {}, 'Categories the tracker offers'),
    el('p', { class: 'hint panel-hint' },
      `${fmt.plural(cats.length, 'category', 'categories')} from Prowlarr. `
      + 'The number is the tracker-native id you search with.'),
    ordered.map(([group, entries]) => el('div', { class: 'cat-group' },
      el('div', { class: 'group-name' }, NEWZNAB_GROUPS[group] || 'Uncategorised'),
      el('div', { class: 'cat-chips' },
        entries
          .slice()
          .sort((a, b) => a.id - b.id)
          .map((c) => el('span', { class: 'cat-chip', title: `Newznab group ${group || 'none'}` },
            el('span', { class: 'id' }, String(c.id)),
            el('span', {}, c.name)))))));
}

/** What you actually hold: the qBittorrent categories this tracker's
    torrents sit in, and the tags in use within each. */
function usageColumn(usage) {
  if (!usage.length) {
    return el('div', {},
      el('h4', {}, 'Tags in use on your instances'),
      el('p', { class: 'hint' }, 'No torrents are attributed to this tracker yet.'));
  }
  const total = usage.reduce((n, u) => n + u.torrents, 0);

  return el('div', {},
    el('h4', {}, 'Tags in use on your instances'),
    el('p', { class: 'hint panel-hint' },
      `${fmt.plural(total, 'torrent')} across `
      + `${fmt.plural(usage.length, 'qBittorrent category', 'qBittorrent categories')}.`),
    usage.map((u) => el('div', { class: 'usage-row' },
      el('div', { class: 'usage-head' },
        el('span', { class: 'name' }, u.category || '(no category)'),
        el('span', { class: 'meta' },
          el('b', {}, String(u.torrents)), ' · ', fmt.bytes(u.size_bytes))),
      u.tags.length
        ? el('div', { class: 'cat-chips' },
          u.tags.map((t) => el('span', { class: 'cat-chip' },
            el('span', {}, t.tag),
            el('span', { class: 'id' }, String(t.torrents)))))
        : el('div', { class: 'hint' }, 'no tags'))));
}

/** The ratio the tracker's own site reports, with when it was read. */
/** Prowlarr failing for two days is the sign a site is gone rather than
    having a bad hour. */
export const DOWN_AFTER_S = 2 * 86400;

/** Whether Prowlarr reports the tracker failing: null when healthy. */
export function health(k) {
  if (!k.failing_since) return null;
  const forS = Date.now() / 1000 - k.failing_since;
  return {
    down: forS >= DOWN_AFTER_S,
    since: new Date(k.failing_since * 1000)
      .toLocaleDateString(undefined, { day: 'numeric', month: 'long' }),
    days: Math.floor(forS / 86400),
  };
}

function healthBadge(k) {
  const h = health(k);
  if (!h) return null;
  return el('span', {
    class: `badge ${h.down ? 'danger' : 'warn'}`,
    style: 'margin-left:var(--sp-2)',
    title: `Prowlarr has not reached it since ${h.since}`,
  }, h.down ? `down since ${h.since}` : 'failing');
}

function announceBadge(k) {
  if (!k.not_announced) return null;
  return el('span', {
    class: 'badge danger',
    style: 'margin-left:var(--sp-2)',
    title: 'Running, but the tracker has not answered for over 30 minutes',
  }, `${k.not_announced} of ${k.torrents} not announced`);
}

export function siteRatio(k) {
  const e = k.ratio_estimate;
  if (e && e.ratio !== null && e.ratio !== undefined) {
    const required = k.site_stats?.required_ratio;
    return el('span', {
      class: required && e.ratio < required ? 'badge danger' : '',
      title: `Estimated from your reading of ${fmt.ago(e.base_at)}`
        + ` + ${fmt.bytes(e.gained_uploaded)} up / ${fmt.bytes(e.gained_downloaded)} down seen since`
        + (required ? ` · required ${required}` : ''),
    }, `≈${e.ratio.toFixed(2)}`);
  }
  const s = k.site_stats;
  if (!s) {
    return k.account?.last_error
      ? el('span', { class: 'badge warn', title: k.account.last_error }, 'failed')
      : el('span', { class: 'hint' }, '—');
  }
  const low = s.required_ratio && s.ratio !== null && s.ratio !== undefined && s.ratio < s.required_ratio;
  return el('span', {
    class: low ? 'badge danger' : '',
    title: `Read from the site ${fmt.ago(s.at)}`
      + (s.required_ratio ? ` · required ${s.required_ratio}` : '')
      + (k.account?.last_error ? ` · last attempt failed: ${k.account.last_error}` : ''),
  }, ratioText(s));
}

/** A reading's ratio: ∞ with nothing downloaded, — when the site did not
 *  show one. */
export function ratioText(s) {
  if (s.ratio !== null && s.ratio !== undefined) return s.ratio.toFixed(2);
  return s.downloaded === 0 ? '∞' : '—';
}

/** A volume the tracker's site reports, or a dash where it does not. */
export function siteVolume(k, field) {
  const value = k.site_stats?.[field];
  if (value === null || value === undefined) return el('span', { class: 'hint' }, '—');
  return el('span', { title: `Read from the site ${fmt.ago(k.site_stats.at)}` }, fmt.bytes(value));
}

export function siteBuffer(k) {
  const s = k.site_stats;
  if (!s || s.buffer === null || s.buffer === undefined) return el('span', { class: 'hint' }, '—');
  return fmt.bytes(s.buffer);
}

export function policySummary(p) {
  if (!p) return el('span', { class: 'hint' }, 'none');
  const parts = [];
  if (p.min_ratio) parts.push(`ratio ${p.min_ratio}`);
  if (p.min_seed_time) parts.push(`seed ${fmt.duration(p.min_seed_time)}`);
  if (!parts.length) return el('span', { class: 'hint' }, 'none');
  return `${parts.join(p.require_both ? ' and ' : ' or ')}`;
}

// ── Coverage ──────────────────────────────────────────────────────────────

/** The library counted by content: one file seeded by four trackers is one
    content, so the shares say how much of what you hold each tracker
    carries, and the overlap how much of it you would keep without it. */
export async function loadCoverage() {
  const card = $('#coverage-card');
  let data;
  try {
    data = await api.get('coverage');
  } catch {
    card.hidden = true;
    return;
  }
  if (!data.contents || !data.trackers.length) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  fill(card,
    el('h2', {}, 'Coverage'),
    el('p', { class: 'hint' },
      `Your library as ${fmt.plural(data.contents, 'distinct content')} (${fmt.bytes(data.size)}): `
      + 'a file seeded through several trackers counts once. A tracker only shows here for '
      + 'releases identical to yours, so this is how much of your library it carries, not the '
      + 'size of its catalogue.'
      + (data.unscanned ? ` ${fmt.plural(data.unscanned, 'torrent')} not yet scanned are left out.` : '')),
    coverageTable(data),
    el('p', { class: 'hint', style: 'margin-top:var(--sp-3)' }, spreadLine(data)),
    el('h3', {}, 'Overlap'),
    el('p', { class: 'hint' },
      'Each row: of that tracker\u2019s contents, the share also on the column\u2019s tracker. '
      + 'A row high everywhere is a tracker you could lose without losing much.'),
    overlapMatrix(data));
}

function pct(n, of) {
  return of ? `${Math.round((100 * n) / of)}%` : '—';
}

function shareBar(fraction) {
  return el('span', { class: 'share-bar', 'aria-hidden': 'true' },
    el('span', { style: `width:${(Math.max(0, Math.min(1, fraction)) * 100).toFixed(1)}%` }));
}

function coverageTable(data) {
  return el('div', { class: 'table-scroll' }, el('table', { class: 'grid coverage' },
    el('thead', {}, el('tr', {},
      el('th', {}, 'Tracker'),
      el('th', { title: 'Share of your contents this tracker carries' }, 'Coverage'),
      el('th', { class: 'num', title: 'Contents no other tracker carries' }, 'Only here'))),
    el('tbody', {}, data.trackers.map((k) => el('tr', {},
      el('td', {}, k.name),
      el('td', {}, el('span', { class: 'share' },
        shareBar(k.contents / data.contents),
        el('span', { class: 'num' }, el('b', {}, pct(k.contents, data.contents)),
          el('span', { class: 'muted' }, ` · ${fmt.plural(k.contents, 'content')} · ${fmt.bytes(k.size)}`)))),
      el('td', { class: 'num' }, k.only_here
        ? el('a', {
          href: router.href('torrents', {
            query: new URLSearchParams({ tracker: k.slug, single_tracker: 'true' }),
          }),
          'data-route': '',
          title: `Torrents whose content only ${k.name} carries`,
        }, `${k.only_here} · ${fmt.bytes(k.only_here_size)}`)
        : '0'))))));
}

function spreadLine(data) {
  const parts = Object.entries(data.spread)
    .filter(([n]) => n !== '0')
    .map(([n, count]) => `${count} on ${fmt.plural(Number(n), 'tracker')}`);
  const untracked = data.untracked ? `, ${data.untracked} on none of your trackers` : '';
  return `By how many trackers carry them: ${parts.join(', ')}${untracked}.`;
}

function overlapMatrix(data) {
  const ts = data.trackers;
  return el('div', { class: 'table-scroll' }, el('table', { class: 'grid overlap' },
    el('thead', {}, el('tr', {},
      el('th', {}, ''),
      ts.map((k) => el('th', { class: 'num', title: k.name }, k.name)))),
    el('tbody', {}, ts.map((row) => el('tr', {},
      el('th', { scope: 'row' }, row.name),
      ts.map((col) => {
        if (row.slug === col.slug) return el('td', { class: 'num self' }, '—');
        const shared = data.overlap[row.slug]?.[col.slug] || 0;
        const share = row.contents ? shared / row.contents : 0;
        return el('td', {
          class: 'num',
          // Capped below full strength so the figure stays legible on the fill.
          style: `--share:${Math.round(share * 70)}%`,
          title: `${shared} of ${row.name}\u2019s ${row.contents} contents are also on ${col.name}`,
        }, pct(shared, row.contents));
      }))))));
}

// ── Idle content ──────────────────────────────────────────────────────────

const IDLE_SHOWN = 25;
const IDLE_WINDOWS = [['14d', '14 days'], ['30d', '30 days'], ['90d', '90 days']];
let idleWindow = '14d';
let idleData = null;
let idleSort = { key: 'size', desc: true };
/** Selected contents, by their key in the list, kept across re-sorts. */
const idleSelected = new Set();
const idleKey = (c) => c.content_key || c.refs.map((r) => `${r.instance}:${r.hash}`).join('|');

const IDLE_SORTS = {
  name: (c) => c.name.toLowerCase(),
  size: (c) => c.size,
  uploaded: (c) => c.uploaded,
  trackers: (c) => c.trackers.join(', ').toLowerCase(),
};

/** What takes room and earns nothing: contents that uploaded under 1% of
    their size over the window, largest first. Nothing is removed from
    here; each row leads to its torrents. */
export async function loadIdle() {
  const card = $('#idle-card');
  let data;
  try {
    data = await api.get('idle', { window: idleWindow });
  } catch {
    card.hidden = true;
    return;
  }
  idleData = data;
  const keys = new Set(data.items.map(idleKey));
  for (const k of [...idleSelected]) if (!keys.has(k)) idleSelected.delete(k);
  renderIdle();
}

async function removeIdleSelected() {
  const chosen = idleData.items.filter((c) => idleSelected.has(idleKey(c)));
  const targets = chosen.flatMap((c) => c.refs);
  if (!targets.length) return;
  await actions.run('delete', targets);
  // The rows change once the instance confirms, on the next poll.
  idleSelected.clear();
  setTimeout(loadIdle, 5000);
}

function sortIdle(key) {
  // A text column reads best A to Z first, a figure largest first.
  idleSort = idleSort.key === key
    ? { key, desc: !idleSort.desc }
    : { key, desc: key === 'size' || key === 'uploaded' };
  renderIdle();
}

function idleSelectionBar() {
  const chosen = idleData.items.filter((c) => idleSelected.has(idleKey(c)));
  if (!chosen.length) return null;
  const size = chosen.reduce((n, c) => n + c.size, 0);
  const torrents = chosen.reduce((n, c) => n + c.refs.length, 0);
  return el('div', { class: 'card-actions idle-selection' },
    el('span', {}, `${fmt.plural(chosen.length, 'content')} selected — `
      + `${fmt.plural(torrents, 'torrent')}, ${fmt.bytes(size)}`),
    el('button', { class: 'small danger', onClick: removeIdleSelected }, 'Remove…'),
    el('button', { class: 'ghost small', onClick: () => { idleSelected.clear(); renderIdle(); } },
      'Clear'));
}

function idleHeader(key, label, num) {
  const sorted = idleSort.key === key;
  return el('th', {
    class: `sortable${num ? ' num' : ''}`,
    'aria-sort': sorted ? (idleSort.desc ? 'descending' : 'ascending') : null,
    tabindex: 0,
    onClick: () => sortIdle(key),
    onKeydown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); sortIdle(key); } },
  }, label);
}

function renderIdle() {
  const card = $('#idle-card');
  const data = idleData;
  card.hidden = false;
  const days = Math.round(data.window_seconds / 86400);
  const short = data.history_days < days;
  const value = IDLE_SORTS[idleSort.key];
  const rows = data.items.slice().sort((a, b) => {
    const [x, y] = [value(a), value(b)];
    const order = x < y ? -1 : x > y ? 1 : 0;
    return idleSort.desc ? -order : order;
  }).slice(0, IDLE_SHOWN);
  fill(card,
    el('h2', {}, 'Idle content'),
    el('div', { class: 'viz-filters' },
      el('span', { class: 'label' }, 'Over'),
      IDLE_WINDOWS.map(([key, label]) => el('button', {
        class: 'small',
        'aria-pressed': key === idleWindow ? 'true' : 'false',
        onClick: () => { idleWindow = key; loadIdle(); },
      }, label))),
    el('p', { class: 'hint' },
      `${fmt.plural(data.idle, 'content')} (${fmt.bytes(data.idle_size)} of ${fmt.bytes(data.size)}) `
      + `uploaded less than 1% of their size over the last ${days} days, across every tracker `
      + 'that carries them. Contents added within that window are left out. A badge marks those '
      + 'still owing seed time to a tracker.'
      + (short ? ` Daily history only goes back ${fmt.plural(data.history_days, 'day')} so far, `
        + 'so the upload is measured over that.' : '')),
    idleSelectionBar(),
    rows.length ? el('div', { class: 'table-scroll' }, el('table', { class: 'grid idle' },
      el('colgroup', {},
        el('col', { class: 'w-select' }), el('col', {}), el('col', { class: 'w-size' }),
        el('col', { class: 'w-up' }), el('col', { class: 'w-trackers' })),
      el('thead', {}, el('tr', {},
        el('th', {}, el('input', {
          type: 'checkbox',
          'aria-label': 'Select the rows shown',
          checked: rows.length > 0 && rows.every((c) => idleSelected.has(idleKey(c))),
          onChange: (e) => {
            for (const c of rows) {
              if (e.target.checked) idleSelected.add(idleKey(c));
              else idleSelected.delete(idleKey(c));
            }
            renderIdle();
          },
        })),
        idleHeader('name', 'Content'),
        idleHeader('size', 'Size', true),
        idleHeader('uploaded', `Uploaded, ${days} days`, true),
        idleHeader('trackers', 'Trackers'))),
      el('tbody', {}, rows.map((c) => el('tr', {},
        el('td', {}, el('input', {
          type: 'checkbox',
          'aria-label': `Select ${c.name}`,
          checked: idleSelected.has(idleKey(c)),
          onChange: (e) => {
            if (e.target.checked) idleSelected.add(idleKey(c));
            else idleSelected.delete(idleKey(c));
            renderIdle();
          },
        })),
        el('td', { title: c.name },
          c.content_key
            ? el('a', {
              href: router.href('torrents', { query: new URLSearchParams({ content_key: c.content_key }) }),
              'data-route': '',
              title: `${fmt.plural(c.torrents, 'torrent')} carry this content`,
            }, c.name)
            : c.name,
          c.obligation
            ? el('span', { class: 'badge warn', style: 'margin-left:var(--sp-2)' }, 'still owed')
            : null),
        el('td', { class: 'num' }, fmt.bytes(c.size)),
        el('td', { class: 'num' }, c.uploaded ? fmt.bytes(c.uploaded) : '0'),
        el('td', { title: c.trackers.join(', ') }, c.trackers.join(', ') || '—')))))) : null,
    data.idle > IDLE_SHOWN
      ? el('p', { class: 'hint', style: 'margin-top:var(--sp-3)' },
        `The first ${IDLE_SHOWN} shown, of ${data.idle}.`)
      : null);
}

// ── Health ────────────────────────────────────────────────────────────────

/** Whether each tracker's site and announce hosts answer, probed from tm:
    the state now, the uptime over 24 hours, 7 and 30 days, and the week
    hour by hour. */
export async function loadHealth() {
  const card = $('#health-card');
  let data;
  try {
    data = await api.get('trackers/health');
  } catch {
    card.hidden = true;
    return;
  }
  if (!data.enabled && !data.items.length) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  const run = el('button', { class: 'small' }, 'Probe now');
  run.addEventListener('click', async () => {
    try {
      await api.post('trackers/health/run', {});
      run.disabled = true;
      setTimeout(loadHealth, 20000);
    } catch (err) {
      actions.reportError(err, 'Could not start the probes');
    }
  });
  const rows = data.items.flatMap((k) => healthRows(k));
  fill(card,
    el('h2', {}, 'Health'),
    el('p', { class: 'hint' },
      'Each tracker\'s site and announce hosts, asked for their root page from where tm runs — '
      + 'never an announce path, so no passkey is sent. Any answer below HTTP 500 is up: a login '
      + 'page or a Cloudflare challenge still proves the host is there.'),
    data.items.length
      ? el('div', { class: 'table-scroll' }, el('table', { class: 'grid health-table' },
        el('thead', {}, el('tr', {},
          el('th', {}, 'Tracker'), el('th', {}, 'Site'), el('th', {}, 'Announce'),
          el('th', { class: 'num' }, '24 h'), el('th', { class: 'num' }, '7 d'), el('th', { class: 'num' }, '30 d'),
          el('th', {}, 'Last 7 days, hour by hour'), el('th', {}, 'Answer time'))),
        el('tbody', {}, rows)))
      : el('p', { class: 'empty' }, 'No probe yet: the first round runs shortly after start.'),
    data.enabled ? el('div', { class: 'card-actions' }, run) : null);
}

// Trackers whose addresses are shown one by one, kept across reloads.
const healthOpen = new Set();

/** One line per tracker — its site, its announce hosts taken together, the
    uptime of all its addresses — and, unfolded, one per address. */
function healthRows(k) {
  const site = k.targets.find((t) => t.kind === 'site');
  const announces = k.targets.filter((t) => t.kind === 'announce');
  const open = healthOpen.has(k.slug);
  const details = k.targets.map((t) => el('tr', { class: 'health-detail', hidden: !open },
    el('td', {}, el('span', { class: 'mono' }, t.target.replace(/^https?:\/\//, '')),
      ' ', el('span', { class: 'hint' }, t.kind)),
    el('td', { colspan: '2' }, stateBadge([t]),
      t.up ? null : el('span', { class: 'hint' }, ` ${t.last_error}`)),
    el('td', { class: 'num' }, uptimeText(t.uptime_24h)),
    el('td', { class: 'num' }, uptimeText(t.uptime_7d)),
    el('td', { class: 'num' }, uptimeText(t.uptime_30d)),
    el('td', {}, uptimeStrip(t.hours)),
    el('td', { class: 'health-latency' }, latency(t))));
  const toggle = el('button', {
    class: 'expand-btn', 'aria-expanded': String(open),
    'aria-label': `Addresses of ${k.name}`,
  }, open ? '▾' : '▸');
  toggle.addEventListener('click', () => {
    const now = !healthOpen.has(k.slug);
    if (now) healthOpen.add(k.slug); else healthOpen.delete(k.slug);
    toggle.textContent = now ? '▾' : '▸';
    toggle.setAttribute('aria-expanded', String(now));
    for (const row of details) row.hidden = !now;
  });
  const mean = (key) => {
    const known = k.targets.map((t) => t[key]).filter((v) => v !== null && v !== undefined);
    return known.length ? known.reduce((a, b) => a + b, 0) / known.length : null;
  };
  const hours = k.targets[0].hours.map((h, i) => ({
    start: h.start,
    probes: k.targets.reduce((n, t) => n + t.hours[i].probes, 0),
    ok: k.targets.reduce((n, t) => n + t.hours[i].ok, 0),
  }));
  const summary = el('tr', { class: 'health-summary' },
    el('td', {}, toggle, ' ', k.name,
      k.retired ? el('span', { class: 'badge muted', style: 'margin-left:var(--sp-2)' }, 'retired') : null),
    el('td', {}, site ? stateBadge([site]) : el('span', { class: 'hint' }, '—')),
    el('td', {}, announces.length ? stateBadge(announces) : el('span', { class: 'hint' }, '—')),
    el('td', { class: 'num' }, uptimeText(mean('uptime_24h'))),
    el('td', { class: 'num' }, uptimeText(mean('uptime_7d'))),
    el('td', { class: 'num' }, uptimeText(mean('uptime_30d'))),
    el('td', {}, uptimeStrip(hours)),
    el('td', { class: 'health-latency' }, latency(site || announces[0])));
  return [summary, ...details];
}

/** up, down, or how many of several addresses answered. */
function stateBadge(targets) {
  const up = targets.filter((t) => t.up).length;
  const state = up === targets.length ? 'ok' : up ? 'warn' : 'danger';
  const text = targets.length === 1 || !up || up === targets.length
    ? (up ? 'up' : 'down')
    : `${up}/${targets.length} up`;
  const title = targets.map((t) => `${t.target.replace(/^https?:\/\//, '')}: `
    + `${t.up ? `HTTP ${t.last_status}` : t.last_error}`).join('\n');
  return el('span', { class: `badge ${state}`, title }, text);
}

function latency(t) {
  if (!t) return null;
  return [
    sparkline(t.hours.filter((h) => h.ms).map((h) => h.ms)),
    t.up ? el('span', { class: 'hint' }, `${t.last_ms} ms`) : null,
  ];
}

function uptimeText(share) {
  if (share === null || share === undefined) return '—';
  const pct = share * 100;
  const text = pct === 100 ? '100 %' : `${pct.toFixed(pct >= 99 ? 2 : 1)} %`;
  return el('span', { class: pct >= 99 ? '' : pct >= 90 ? 'warn-text' : 'danger-text' }, text);
}

/** One cell per hour: green when every probe answered, amber when some
    did, red when none, empty when nothing was probed. */
function uptimeStrip(hours) {
  const w = 2;
  const width = hours.length * w;
  return svg('svg', {
    class: 'uptime-strip', viewBox: `0 0 ${width} 16`, preserveAspectRatio: 'none',
    role: 'img', 'aria-label': 'Uptime, hour by hour, over the last seven days',
  }, hours.map((h, i) => {
    const state = !h.probes ? 'none' : h.ok === h.probes ? 'up' : h.ok ? 'partial' : 'down';
    return svg('rect', { x: i * w, y: 0, width: w - 0.4, height: 16, class: `uptime-${state}` },
      svg('title', {}, `${new Date(h.start * 1000).toLocaleString(undefined, {
        weekday: 'short', hour: '2-digit', minute: '2-digit',
      })} — ${h.probes ? `${h.ok}/${h.probes} up` : 'not probed'}`));
  }));
}
