// The Trackers page: what you hold on each tracker, and how it stands
// against its policy. Read-only — a tracker, its policy, its upload rules
// and the library subcategories it takes are edited in Settings → Trackers,
// which each name here links to.

import { $, el, fill } from './dom.js';
import * as router from './router.js';
import { api } from './api.js';
import * as fmt from './format.js';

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
      }, k.name)),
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
