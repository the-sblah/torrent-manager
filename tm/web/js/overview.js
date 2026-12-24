// The homepage: what this instance is doing, in one view.
//
// Form choices follow web/css/viz.css. Two worth stating here:
//
//   The state breakdown is *identity* — what torrents are doing — so it
//   wears categorical slots, including for "errored". The risk breakdown
//   *means* good-to-critical, so it wears status tokens throughout. A
//   chart never mixes the two channels: a status colour in a categorical
//   chart impersonates a series, and a series colour on a status
//   impersonates a state.
//
//   Live up and down speeds are two tiles, never one chart with two
//   y-scales. Two measures of different magnitude on one plot invent a
//   correlation that is not in the data. Hourly upload and download share
//   one chart because they share one byte axis.

import { $, el, fill } from './dom.js';
import { api } from './api.js';
import * as fmt from './format.js';
import { distribution, meter, ratioLines, ratioOf, stackedBars, tableView, tile, timeSeries } from './viz.js';
import { reportError } from './actions.js';
import { health } from './trackers.js';

const RANGES = [
  { key: '24h', label: '24 hours' },
  { key: '7d', label: '7 days' },
  { key: '30d', label: '30 days' },
];

// Fixed slot order. Never cycled, never generated.
const STATE_SLOTS = [
  { key: 'downloading', label: 'Downloading', color: 'var(--series-1)' },
  { key: 'seeding', label: 'Seeding', color: 'var(--series-2)' },
  { key: 'paused', label: 'Paused', color: 'var(--series-3)' },
  { key: 'checking', label: 'Checking', color: 'var(--series-4)' },
  { key: 'errored', label: 'Errored', color: 'var(--series-5)' },
];

// Status scale: reserved meaning, and every slice carries a glyph so the
// colour is never the only channel. On a light surface warning and serious
// sit below 3:1 by design; the glyph and label are the mitigation.
const RISK_SLOTS = [
  { key: 'none', label: 'No obligation', color: 'var(--status-none)', glyph: '○' },
  { key: 'watch', label: 'On track', color: 'var(--status-good)', glyph: '✓' },
  { key: 'at_risk', label: 'At risk', color: 'var(--status-warning)', glyph: '▲' },
  { key: 'breached', label: 'Breached', color: 'var(--status-critical)', glyph: '✕' },
];

let range = '24h';
let onFilter = () => {};
let lastData = null;
// Every tracker's readings from its site over RATIO_DAYS, for the ratio
// charts. Daily readings: the overview's hour ranges do not apply.
let lastRatios = [];
const RATIO_DAYS = 90;

export function bind(handlers = {}) {
  onFilter = handlers.onFilter || (() => {});
  renderRangeControls();
}

/** Fetch and render. Keeps the previous render at reduced opacity while
    reloading rather than flashing a skeleton. */
export async function load() {
  const view = $('#view-overview');
  if (lastData) view.classList.add('viz-stale');
  try {
    const [data, ratios] = await Promise.all([
      api.get('overview', { range }),
      api.get('site-stats', { days: RATIO_DAYS }).then((r) => r.items || []).catch(() => []),
    ]);
    lastData = data;
    lastRatios = ratios;
    render(data);
  } catch (err) {
    reportError(err, 'Could not load the overview');
  } finally {
    view.classList.remove('viz-stale');
  }
}

/** Re-render from the data already held, when the instance or tracker
    lists change underneath us. */
export function refresh(instances, trackers) {
  cached.instances = instances || cached.instances;
  cached.trackers = trackers || cached.trackers;
  if (lastData) render(lastData);
}

const cached = { instances: [], trackers: [] };

function renderRangeControls() {
  const row = $('#overview-range');
  fill(row,
    el('span', { class: 'label' }, 'Range'),
    RANGES.map((r) => el('button', {
      class: 'small',
      'aria-pressed': r.key === range ? 'true' : 'false',
      onClick: () => {
        range = r.key;
        renderRangeControls();
        load();
      },
    }, r.label)));
}

function render(data) {
  const totals = data.totals || {};
  const perHour = hourlyDeltas(data.series || [], 'uploaded');
  const downPerHour = hourlyDeltas(data.series || [], 'downloaded');
  const uploadedInRange = perHour.reduce((n, p) => n + p.value, 0);
  const downloadedInRange = downPerHour.reduce((n, p) => n + p.value, 0);

  fill($('#overview-body'),
    downTrackers(),
    heroCard(data, totals),
    tilesCard(data, totals, perHour, uploadedInRange, downPerHour, downloadedInRange),
    throughputCard(perHour, downPerHour, uploadedInRange, downloadedInRange, data.range),
    trackerUploadCard(data.tracker_series || [], data.series || [], data.range),
    distributionCard(totals),
    attentionCard(totals),
    instancesCard(data),
    trackersCard(),
    ratiosCard(),
    systemCard(data));
}

// ── Trackers that look down ───────────────────────────────────────────────

function downTrackers() {
  const down = cached.trackers.filter((k) => health(k)?.down && k.torrents > 0);
  if (!down.length) return null;
  return el('div', { class: 'down-trackers' }, down.map((k) => {
    const { since, days } = health(k);
    return el('div', { class: 'down-tracker', role: 'alert' },
      el('div', {},
        el('b', {}, `${k.name || k.slug} looks down`),
        el('div', {}, `Prowlarr has not reached it since ${since} (${fmt.plural(days, 'day')}). `
          + `${k.torrents} of its torrents are still in qBittorrent.`)),
      el('button', { class: 'small', onClick: () => onFilter({ tracker: k.slug }) },
        'Show its torrents'));
  }));
}

// ── Hero ──────────────────────────────────────────────────────────────────

function heroCard(data, totals) {
  const ratio = totals.downloaded > 0 ? totals.uploaded / totals.downloaded : 0;
  return el('div', { class: 'card viz' },
    el('div', { class: 'hero' },
      el('div', {},
        // Exactly one hero figure per view.
        el('div', { class: 'figure' }, compact(totals.torrents || 0)),
        el('div', { class: 'figure-label' },
          `torrents across ${fmt.plural(totals.instances || 0, 'instance')}`
          + ` and ${fmt.plural(totals.trackers || 0, 'tracker')}`)),
      el('div', { class: 'hero-aside' },
        el('div', {}, el('b', {}, fmt.bytes(totals.size_bytes || 0)), 'on disk'),
        el('div', {}, el('b', {}, fmt.ratio(ratio)), 'overall ratio'),
        el('div', {}, el('b', {}, fmt.duration(data.app.uptime_seconds)), 'uptime'))));
}

// ── Tiles ─────────────────────────────────────────────────────────────────

function tilesCard(data, totals, perHour, uploadedInRange, downPerHour, downloadedInRange) {
  const enabled = data.poll.instances_enabled || 0;
  const ok = data.poll.instances_ok || 0;
  const fraction = enabled > 0 ? ok / enabled : 1;
  const state = ok === enabled ? 'ok' : ok === 0 ? 'critical' : 'warning';

  return el('div', { class: 'card viz' },
    el('div', { class: 'tiles' },
      tile({
        label: 'Uploaded',
        value: fmt.bytes(totals.uploaded || 0),
        delta: `+${fmt.bytes(uploadedInRange)} in ${rangeLabel(data.range)}`,
        deltaDirection: uploadedInRange > 0 ? 'up' : '',
        trend: perHour.map((p) => p.value),
      }),
      tile({
        label: 'Downloaded',
        value: fmt.bytes(totals.downloaded || 0),
        delta: `+${fmt.bytes(downloadedInRange)} in ${rangeLabel(data.range)}`,
        deltaDirection: downloadedInRange > 0 ? 'up' : '',
        trend: downPerHour.map((p) => p.value),
      }),
      tile({
        label: 'Upload now',
        value: fmt.speed(totals.up_speed || 0),
      }),
      tile({
        label: 'Download now',
        value: fmt.speed(totals.dl_speed || 0),
      }),
      tile({
        label: 'Instances reachable',
        value: `${ok} of ${enabled}`,
        meter: meter(fraction, state),
      }),
      tile({
        label: 'Trackers',
        value: String(totals.trackers || 0),
        delta: data.prowlarr.configured
          ? `${data.prowlarr.indexers} from Prowlarr`
          : 'Prowlarr not configured',
      })));
}

// ── Throughput ────────────────────────────────────────────────────────────

function throughputCard(upPerHour, downPerHour, uploadedInRange, downloadedInRange, rangeKey) {
  return el('div', { class: 'card viz' },
    el('h2', {}, 'Upload and download per hour'),
    el('p', { class: 'hint' },
      `${fmt.bytes(uploadedInRange)} uploaded and ${fmt.bytes(downloadedInRange)} downloaded `
      + `over ${rangeLabel(rangeKey)}, from the hourly rollups. Counters that go backwards — `
      + 'a recheck, a removal, a statistics reset — are read as zero rather than as a spike.'),
    timeSeries([
      { key: 'uploaded', label: 'Uploaded', points: upPerHour },
      { key: 'downloaded', label: 'Downloaded', points: downPerHour },
    ], {
      title: 'Upload and download per hour',
      valueLabel: (v) => fmt.bytes(v),
      timeLabel: (t, long) => formatHour(t, long, rangeKey),
    }));
}

/** Difference the cumulative rollups into per-hour throughput, clamping
    negatives: the totals come from the instances, and they reset. */
function hourlyDeltas(series, field) {
  const out = [];
  for (let i = 1; i < series.length; i += 1) {
    out.push({
      t: series[i].t,
      value: Math.max(0, (series[i][field] || 0) - (series[i - 1][field] || 0)),
    });
  }
  return out;
}

// ── Upload per tracker ────────────────────────────────────────────────────

const TOP_TRACKERS = 5;

/** Hourly upload stacked by tracker: the biggest few by name, the rest
    folded into one band so the colours stay distinguishable. */
function trackerUploadCard(trackerSeries, instanceSeries, rangeKey) {
  // Align every tracker on the instance's hours, so a tracker with a gap
  // in its rollups reads as zero for that hour rather than shifting.
  const hours = instanceSeries.map((p) => p.t);
  const perTracker = trackerSeries.map((k) => {
    const byHour = new Map(k.points.map((p) => [p.t, p.uploaded]));
    const points = hours.slice(1).map((t, i) => {
      const prev = byHour.get(hours[i]);
      const cur = byHour.get(t);
      const value = prev === undefined || cur === undefined ? 0 : Math.max(0, cur - prev);
      return { t, value };
    });
    return { label: k.name || k.slug, points, total: points.reduce((n, p) => n + p.value, 0) };
  }).filter((k) => k.total > 0).sort((a, b) => b.total - a.total);

  const top = perTracker.slice(0, TOP_TRACKERS);
  const rest = perTracker.slice(TOP_TRACKERS);
  const stacks = top.map((k, n) => ({ ...k, colour: `var(--series-${n + 1})` }));
  if (rest.length) {
    stacks.push({
      label: `${fmt.plural(rest.length, 'other tracker')}`,
      colour: 'var(--viz-deemph)',
      points: rest[0].points.map((p, i) => ({ t: p.t, value: rest.reduce((n, k) => n + k.points[i].value, 0) })),
      total: rest.reduce((n, k) => n + k.total, 0),
    });
  }

  const card = el('div', { class: 'card viz' },
    el('h2', {}, 'Upload per tracker'),
    el('p', { class: 'hint' },
      stacks.length
        ? `Where the ${fmt.bytes(stacks.reduce((n, s) => n + s.total, 0))} uploaded over `
          + `${rangeLabel(rangeKey)} went, hour by hour. `
          + stacks.map((s) => `${s.label} ${fmt.bytes(s.total)}`).join(', ') + '.'
        : `Nothing uploaded over ${rangeLabel(rangeKey)}.`));
  if (stacks.length) {
    // Biggest at the bottom, where its bars sit on the axis and compare.
    card.appendChild(stackedBars(stacks, {
      title: 'Upload per tracker per hour',
      valueLabel: (v) => fmt.bytes(v),
      timeLabel: (t, long) => formatHour(t, long, rangeKey),
    }));
  }
  return card;
}

// ── Distributions ─────────────────────────────────────────────────────────

function distributionCard(totals) {
  const byGroup = totals.by_group || {};
  const byRisk = totals.by_risk || {};

  return el('div', { class: 'card viz' },
    el('h2', {}, 'What everything is doing'),
    el('p', { class: 'hint' },
      'State as qBittorrent reports it, and tracker obligations as the policies '
      + 'compute them.'),

    el('h3', {}, 'By state'),
    distribution(
      STATE_SLOTS.map((s) => ({ ...s, value: byGroup[s.key] || 0 })),
      { valueLabel: (v) => compact(v) }),

    el('h3', { style: 'margin-top:var(--sp-5)' }, 'By obligation'),
    distribution(
      RISK_SLOTS.map((s) => ({ ...s, value: byRisk[s.key] || 0 })),
      { valueLabel: (v) => compact(v) }));
}

// ── Needs attention ───────────────────────────────────────────────────────

function attentionCard(totals) {
  const byRisk = totals.by_risk || {};
  const flags = [
    {
      label: 'Breached obligations', count: byRisk.breached || 0, status: 'critical', glyph: '✕',
      filter: { risk: 'breached' },
      hint: 'the hit-and-run window expired with the obligation open',
    },
    {
      label: 'At risk', count: byRisk.at_risk || 0, status: 'warning', glyph: '▲',
      filter: { risk: 'at_risk' },
      hint: 'unlikely to meet the obligation in the window left',
    },
    {
      label: 'Not announced', count: totals.not_announced || 0, status: 'critical', glyph: '✕',
      filter: { not_announced: true },
      hint: 'running, but no tracker has answered for over 30 minutes: nobody can find them',
    },
    {
      label: 'Unregistered', count: totals.unregistered || 0, status: 'serious', glyph: '!',
      filter: { unregistered: true },
      hint: 'the tracker says these are gone — safe to clean up',
    },
    {
      label: 'Public trackers', count: totals.public_trackers || 0, status: 'warning', glyph: '▲',
      filter: { public_trackers: true },
      hint: 'a private tracker’s torrents also announcing to public trackers',
    },
    {
      label: 'Stale', count: totals.stale || 0, status: 'none', glyph: '○',
      filter: { stale: true },
      hint: 'on an unreachable instance; these are last known values',
    },
  ];
  const urgent = flags.filter((f) => f.count > 0);

  return el('div', { class: 'card viz' },
    el('h2', {}, 'Needs attention'),
    urgent.length === 0
      ? el('p', { class: 'hint' }, 'Nothing overdue, everything announced, nothing unregistered, every instance reachable.')
      : el('div', { class: 'tiles' },
        urgent.map((f) => el('div', { class: 'tile' },
          el('div', { class: 'tile-label' },
            el('span', { class: 'chip', dataset: { status: f.status } },
              el('span', { class: 'glyph', 'aria-hidden': 'true' }, f.glyph),
              el('span', {}, f.label))),
          el('div', { class: 'tile-value' }, compact(f.count)),
          el('div', { class: 'tile-delta' }, f.hint),
          el('div', { class: 'card-actions' },
            el('button', {
              class: 'small',
              onClick: () => onFilter(f.filter),
            }, 'Show these'))))),
    el('p', { class: 'hint', style: 'margin-top:var(--sp-3)' },
      `${fmt.plural(totals.cross_seeded || 0, 'infohash', 'infohashes')} present on more than one instance.`));
}

// ── Instances ─────────────────────────────────────────────────────────────

const INSTANCE_STATUS = {
  ok: { status: 'good', glyph: '✓', label: 'ok' },
  unreachable: { status: 'critical', glyph: '✕', label: 'unreachable' },
  unauthorised: { status: 'critical', glyph: '✕', label: 'bad credentials' },
  unknown: { status: 'none', glyph: '○', label: 'not polled yet' },
};

function instancesCard(data) {
  const rows = cached.instances.map((i) => {
    const s = INSTANCE_STATUS[i.enabled ? i.state : 'unknown'] || INSTANCE_STATUS.unknown;
    return el('tr', {},
      el('td', {}, i.name),
      el('td', {},
        el('span', { class: 'chip', dataset: { status: i.enabled ? s.status : 'none' }, title: i.last_error || '' },
          el('span', { class: 'glyph', 'aria-hidden': 'true' }, s.glyph),
          el('span', {}, i.enabled ? s.label : 'disabled'))),
      el('td', {}, i.app_version || '—'),
      el('td', { class: 'num' }, compact(i.torrents)),
      el('td', { class: 'num' }, fmt.bytes(i.size_bytes)),
      el('td', { class: 'num' }, fmt.speed(i.up_speed)),
      el('td', { class: 'num' }, fmt.speed(i.dl_speed)),
      el('td', { class: 'num' }, i.last_ok_at ? fmt.ago(i.last_ok_at) : 'never'));
  });

  const stalest = data.poll.stalest_success_age_seconds;
  return el('div', { class: 'card viz' },
    el('h2', {}, 'Instances'),
    el('p', { class: 'hint' },
      `Polling every ${fmt.duration(data.poll.interval_seconds)}; tracker attribution `
      + `every ${fmt.duration(data.poll.tracker_refresh_seconds)}. `
      + (stalest < 0
        ? 'One enabled instance has never polled successfully.'
        : `Least recently polled: ${fmt.duration(stalest)} ago.`)),
    rows.length === 0
      ? el('p', { class: 'hint' }, 'No instances configured yet.')
      : el('div', { class: 'table-scroll' }, el('table', { class: 'grid' },
        el('thead', {}, el('tr', {},
          el('th', {}, 'Name'), el('th', {}, 'State'), el('th', {}, 'Version'),
          el('th', { class: 'num' }, 'Torrents'), el('th', { class: 'num' }, 'Size'),
          el('th', { class: 'num' }, 'Up'), el('th', { class: 'num' }, 'Down'),
          el('th', { class: 'num' }, 'Last poll'))),
        el('tbody', {}, rows))));
}

// ── Trackers ──────────────────────────────────────────────────────────────

function trackersCard() {
  const top = cached.trackers.slice().sort((a, b) => b.uploaded - a.uploaded).slice(0, 8);
  if (!top.length) {
    return el('div', { class: 'card viz' },
      el('h2', {}, 'Trackers'),
      el('p', { class: 'hint' },
        'None yet. They appear as torrents are attributed, or after a Prowlarr sync.'));
  }
  return el('div', { class: 'card viz' },
    el('h2', {}, 'Top trackers by upload'),
    el('p', { class: 'hint' },
      'Locally observed: what your instances uploaded, which is close to but not '
      + 'identical to what the tracker counts.'),
    el('div', { class: 'table-scroll' }, el('table', { class: 'grid' },
      el('thead', {}, el('tr', {},
        el('th', {}, 'Tracker'), el('th', { class: 'num' }, 'Torrents'),
        el('th', { class: 'num' }, 'Size'), el('th', { class: 'num' }, 'Uploaded'),
        el('th', {}, 'Obligations'))),
      el('tbody', {}, top.map((k) => el('tr', {},
        el('td', {}, k.name),
        el('td', { class: 'num' }, compact(k.torrents)),
        el('td', { class: 'num' }, fmt.bytes(k.size_bytes)),
        el('td', { class: 'num' }, fmt.bytes(k.uploaded)),
        el('td', {}, obligationChip(k))))))));
}

// ── Ratio on tracker sites ────────────────────────────────────────────────

/** One point a day: the day's last reading with a ratio, placed at that
 *  day's noon, so every tracker's points line up on the same days. */
function daily(readings) {
  const days = new Map();
  for (const s of readings) {
    if (ratioOf(s) === null) continue;
    const noon = new Date(s.at * 1000);
    noon.setHours(12, 0, 0, 0);
    const t = noon.getTime() / 1000;
    const kept = days.get(t);
    if (!kept || s.at >= kept.at) days.set(t, s);
  }
  return [...days].sort(([a], [b]) => a - b).map(([t, s]) => ({ t, value: ratioOf(s) }));
}

/** Every tracker's ratio on one chart, on a log scale: ratios run from
 *  below 1 into the hundreds. */
function ratiosCard() {
  // A reading typed in by hand counts as much as a site account.
  if (!cached.trackers.some((k) => k.account || k.site_stats)) return null;
  const card = el('div', { class: 'card viz', id: 'ratio-history' },
    el('h2', {}, 'Ratio on tracker sites'),
    el('p', { class: 'hint' },
      `As each tracker's site reports it, one point a day — the day's last reading; the last `
      + `${RATIO_DAYS} days, on a log scale.`
      + ' Five lines at most are coloured — at first the lowest ratios; click a '
      + 'tracker to colour it.'));
  if (!lastRatios.length) {
    card.append(el('p', { class: 'hint' }, 'No reading yet: the first comes within a day, '
      + 'or use Refresh now on a tracker\'s page.'));
    return card;
  }
  const now = Math.floor(Date.now() / 1000);
  card.append(ratioLines(lastRatios.map((k) => {
    const latest = k.readings[k.readings.length - 1];
    const points = daily(k.readings);
    // A hand-typed reading is projected to now; drawn dashed until the
    // next reading replaces it.
    const e = cached.trackers.find((t) => t.slug === k.slug)?.ratio_estimate;
    const last = points[points.length - 1];
    const estimate = e && e.ratio > 0 && last && now > last.t ? { t: now, value: e.ratio } : null;
    return {
      key: k.slug,
      name: k.name,
      required: latest.required_ratio || 0,
      points,
      estimate,
    };
  }), { timeLabel: fmt.day }));
  return card;
}

function obligationChip(tracker) {
  if (tracker.breached > 0) {
    return el('span', { class: 'chip', dataset: { status: 'critical' } },
      el('span', { class: 'glyph', 'aria-hidden': 'true' }, '✕'),
      el('span', {}, `${tracker.breached} breached`));
  }
  if (tracker.at_risk > 0) {
    return el('span', { class: 'chip', dataset: { status: 'warning' } },
      el('span', { class: 'glyph', 'aria-hidden': 'true' }, '▲'),
      el('span', {}, `${tracker.at_risk} at risk`));
  }
  if (!tracker.policy || (!tracker.policy.min_ratio && !tracker.policy.min_seed_time)) {
    return el('span', { class: 'chip', dataset: { status: 'none' } },
      el('span', { class: 'glyph', 'aria-hidden': 'true' }, '○'),
      el('span', {}, 'no policy'));
  }
  return el('span', { class: 'chip', dataset: { status: 'good' } },
    el('span', { class: 'glyph', 'aria-hidden': 'true' }, '✓'),
    el('span', {}, 'all met'));
}

// ── System ────────────────────────────────────────────────────────────────

function systemCard(data) {
  const app = data.app;
  const activity = data.activity || { by_outcome: {}, by_action: {} };
  const outcomes = activity.by_outcome || {};

  const rows = [
    ['Version', `${app.version} (${(app.commit || '').slice(0, 8) || 'unknown'})`],
    ['Runtime', app.runtime],
    ['Started', `${fmt.datetime(app.started_at)} — up ${fmt.duration(app.uptime_seconds)}`],
    ['Schema', app.schema_version === app.schema_available
      ? `version ${app.schema_version}`
      : `version ${app.schema_version} of ${app.schema_available} — migrations pending`],
    ['Database', `${fmt.bytes(app.db_size_bytes)}, revision ${app.revision}`],
    ['Live connections', `${fmt.plural(app.sse_clients, 'stream')}, ${fmt.plural(app.sessions, 'session')}`],
    ['Retention', `history ${fmt.duration(data.retention.samples_hours * 3600)}, `
      + `rollups ${fmt.duration(data.retention.rollups_hours * 3600)}, `
      + `audit ${fmt.duration(data.retention.audit_hours * 3600)}; `
      + `pruned at ${String(data.retention.maintenance_hour).padStart(2, '0')}:00`],
    ['Prowlarr', prowlarrSummary(data.prowlarr)],
    ['Actions', activity.total
      ? `${fmt.plural(activity.total, 'action')} in ${rangeLabel(data.range)} — `
        + `${outcomes.ok || 0} ok, ${outcomes.partial || 0} partial, ${outcomes.error || 0} failed`
      : `none in ${rangeLabel(data.range)}`],
  ];

  return el('div', { class: 'card viz' },
    el('h2', {}, 'This instance'),
    el('dl', { class: 'kv' }, rows.map(([k, v]) => [el('dt', {}, k), el('dd', {}, v)])),
    Object.keys(activity.by_action || {}).length
      ? tableView('Actions by kind', ['Action', 'Count'],
        Object.entries(activity.by_action)
          .sort((a, b) => b[1] - a[1])
          .map(([action, n]) => [action, String(n)]))
      : null);
}

function prowlarrSummary(p) {
  if (!p.configured) return 'not configured (optional)';
  if (p.last_error) return `${p.indexers} indexers — last sync failed: ${p.last_error}`;
  if (!p.enabled) return `${p.indexers} indexers — disabled`;
  return `${p.indexers} indexers, last synced ${p.last_sync_at ? fmt.ago(p.last_sync_at) : 'never'}`;
}

// ── Formatting ────────────────────────────────────────────────────────────

/** Compact counts for tile and hero values. */
function compact(n) {
  if (!Number.isFinite(n)) return '0';
  if (n < 1000) return String(n);
  if (n < 1e6) return `${(n / 1000).toFixed(n < 10000 ? 1 : 0)}K`;
  return `${(n / 1e6).toFixed(1)}M`;
}

function rangeLabel(key) {
  const found = RANGES.find((r) => r.key === key);
  return found ? `the last ${found.label}` : 'the range';
}

function formatHour(t, long, rangeKey) {
  const d = new Date(t * 1000);
  if (long) return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  if (rangeKey === '24h') return d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}
