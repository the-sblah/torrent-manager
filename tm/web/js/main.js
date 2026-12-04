// Entry point: wiring, routing and lifecycle. Everything stateful lives in
// store.js; this module connects it to the DOM and to the stream.

import { $, $$, el, fill, on, setText } from './dom.js';
import { api } from './api.js';
import { store } from './store.js';
import { stream } from './stream.js';
import { fromQuery, toQuery, bindFilterBar, populateOptions } from './filters.js';
import * as router from './router.js';
import { TorrentTable, bindSorting, renderSortState } from './table.js';
import * as actions from './actions.js';
import * as detail from './detail.js';
import * as search from './search.js';
import * as settings from './settings.js';
import * as trackerSettings from './tracker-settings.js';
import * as trackersPage from './trackers.js';
import * as overview from './overview.js';
import * as content from './content.js';
import * as crossSeed from './cross-seed.js';
import * as libraryAdmin from './library-admin.js';
import * as library from './library.js';
import * as imagePolicy from './image-policy.js';
import * as fmt from './format.js';

let table = null;
let renderFilterBar = () => {};
let instances = [];
let trackers = [];
// Every piece of module state is declared here, before init() runs. init()
// routes synchronously — router.start() calls applyRoute before its first
// await — and a `let` further down the module is still in its temporal dead
// zone at that point. The first applyRoute of every page load used to throw
// there, so a page opened directly by URL never ran its loader; only the
// default Overview, visible without JavaScript, looked right.
let currentView = null;
let loadedQuery = null;
// Whether this session opened the drawer, so closing it can step back
// rather than leaving a history entry that would reopen it.
let drawerPushed = false;

init().catch((err) => {
  actions.reportError(err, 'Could not start');
});

async function init() {
  applyStoredTheme();

  table = new TorrentTable({
    wrap: $('#table-wrap'),
    body: $('#torrent-body'),
    onOpen: (key) => openDetail(key),
    onSelectionChange: () => renderSelection(),
  });

  renderFilterBar = bindFilterBar((filter) => applyFilter(filter));
  bindSorting((field) => toggleSort(field));
  detail.bind({ onClose: closeDetail });
  search.bind();
  settings.bind(() => refreshReference());
  trackerSettings.bind(() => refreshReference());
  libraryAdmin.bind();
  overview.bind({ onFilter: (patch) => jumpToTorrents(patch) });
  content.bind({
    onShowInTable: (patch) => jumpToTorrents(patch),
    // Opening a group is navigation: it gets its own URL, so it can be
    // linked to and Back closes it.
    onOpenGroup: (key) => router.navigate('content', { param: key }),
  });
  bindChrome();
  bindKeyboard();

  store.subscribe(onStoreChange);
  stream.onState(renderConnection);
  stream.onInstance(() => refreshReference());
  stream.onTracker(() => refreshReference());
  // A restarted server: instances, trackers and the summary may all have
  // moved while it was down.
  stream.onReconnect(() => refreshReference());
  stream.onCrossSeed(() => crossSeed.refresh());
  stream.onContent(() => {
    // Only the scan banner needs to move; re-rendering the whole list
    // under the operator would be worse than a slightly stale count.
    if (!$('#view-content').hidden) content.loadScan();
  });

  // Render the route before any fetch, so the right page is on screen
  // immediately rather than after a round trip.
  router.onChange((route) => { applyRoute(route); });
  router.start();

  await refreshReference();
  setInterval(() => refreshStats(), 30000);
}

// ── Routing ───────────────────────────────────────────────────────────────


/** Put the application in the state the URL describes.
 *
 *  Every way of getting somewhere goes through here — a nav click, a
 *  deep link, Back, Forward — so there is one description of what a URL
 *  means rather than one per entry point. */
async function applyRoute(route) {
  const filter = fromQuery(route.query);
  store.filter = filter;
  renderFilterBar(filter);
  renderSortState(filter.sort || '-added_on');

  currentView = route.view;
  showView(route.view);

  // The torrent list also backs the live stream, so it loads once even on
  // other pages; after that only a changed filter reloads it.
  await ensureTorrents();

  if (route.view === 'overview') overview.load();
  if (route.view === 'trackers') {
    trackersPage.loadCoverage();
    trackersPage.loadIdle();
  }
  if (route.view === 'settings') {
    // Each tab loads what it shows, when it is shown. Instances come with
    // the shared reference data, already loaded.
    const tab = settings.showTab(route.param);
    if (tab === 'prowlarr') refreshProwlarr();
    if (tab === 'library' || tab === 'tmdb') libraryAdmin.refresh();
    if (tab === 'audit') refreshAudit();
    if (tab === 'images') imagePolicy.renderSettings();
    if (tab === 'cross-seed') crossSeed.renderSettings();
    if (tab === 'instances') crossSeed.renderSsh(instances);
    if (tab === 'trackers') trackerSettings.show(route.param.split('/').slice(1).join('/'));
  }
  if (route.view === 'content') content.load({ open: route.param });
  if (route.view === 'cross-seed') crossSeed.load();
  if (route.view === 'library') library.load(route.param, route.query);

  // The drawer follows the query rather than the path: it overlays the
  // list it was opened from, and the list's filters have to survive it.
  if (filter.open) detail.open(filter.open);
  else detail.close();
}

/** Load the torrent list when the filter it depends on has changed. */
async function ensureTorrents(force = false) {
  const query = toQuery(store.filter).toString();
  if (!force && query === loadedQuery) return;
  loadedQuery = query;
  try {
    await store.load(store.filter);
    // The stream is reopened only after the matching fetch resolves: a
    // delta for a torrent the store has not heard of is wasted work.
    stream.connect();
  } catch (err) {
    actions.reportError(err, 'Could not load torrents');
  }
}

// ── Reference data shared by several views ────────────────────────────────

async function refreshReference() {
  try {
    const [instanceRes, trackerRes] = await Promise.all([
      api.get('instances'),
      api.get('trackers'),
    ]);
    instances = instanceRes.items || [];
    trackers = trackerRes.items || [];

    actions.setInstances(instances);
    search.setInstances(instances);
    search.setTrackers(trackers);
    settings.renderInstances(instances);
    trackersPage.render(trackers);
    trackerSettings.setInstances(instances);
    trackerSettings.setTrackers(trackers);
    overview.refresh(instances, trackers);
    content.setTrackers(trackers);
    library.setTrackers(trackers);
    library.setInstances(instances);

    populateOptions($('#f-instance'), instances, {
      value: (i) => i.id,
      label: (i) => i.name,
      keep: store.filter.instance,
    });
    populateOptions($('#f-tracker'), trackers, {
      value: (k) => k.slug,
      label: (k) => `${k.name} (${k.torrents})`,
      keep: store.filter.tracker,
    });

    await Promise.all([refreshStats(), refreshUnattributed(), refreshAudit()]);
  } catch (err) {
    actions.reportError(err, 'Could not load instances');
  }
}

async function refreshStats() {
  try {
    const res = await api.get('stats', { range: '24h' });
    renderSummary(res.stats);
  } catch {
    // The summary is decoration; a failure here must not break the table.
  }
}

async function refreshUnattributed() {
  try {
    const res = await api.get('trackers/unattributed');
    trackerSettings.setUnattributed(res.items || []);
  } catch {
    // Non-fatal.
  }
}

async function refreshAudit() {
  try {
    const res = await api.get('audit', { limit: 40 });
    settings.renderAudit(res.items || []);
  } catch {
    // Non-fatal.
  }
}

async function refreshProwlarr() {
  try {
    settings.renderProwlarr(await api.get('prowlarr'));
  } catch {
    // Non-fatal.
  }
}

function renderSummary(stats) {
  if (!stats) return;
  const needsAttention = (stats.by_risk?.at_risk || 0) + (stats.by_risk?.breached || 0);
  fill($('#summary'),
    el('span', {}, el('b', {}, String(stats.torrents)), ' torrents'),
    el('span', {}, el('b', {}, fmt.bytes(stats.size_bytes)), ' on disk'),
    el('span', {}, '↑ ', el('b', {}, fmt.speed(stats.up_speed))),
    el('span', {}, `${stats.instances_up}/${stats.instances} instances up`),
    needsAttention
      ? el('span', {},
        el('a', {
          href: '#',
          onClick: (e) => { e.preventDefault(); jumpToRisk(); },
        }, el('b', { class: 'badge warn' }, `${needsAttention} need attention`)))
      : null);
}

function jumpToRisk() {
  jumpToTorrents({ risk: 'at_risk,breached' });
}

// ── Filtering and sorting ─────────────────────────────────────────────────

/** Adjust the current page's filter.
 *
 *  This replaces rather than pushes: typing in the search box is not
 *  navigation, and pushing it would make Back step backwards through
 *  someone's keystrokes instead of returning them to the page before. */
function applyFilter(filter) {
  const next = { ...store.filter, ...filter };
  router.setQuery(toQuery(next));
}

function toggleSort(field) {
  const current = store.filter.sort || '-added_on';
  const desc = current.startsWith('-');
  const active = desc ? current.slice(1) : current;
  // Speeds and sizes are most useful largest-first on the first click.
  const preferDesc = ['size', 'up_speed', 'dl_speed', 'ratio', 'added_on',
    'uploaded', 'downloaded', 'seeding_time', 'progress'];
  let next;
  if (active === field) next = desc ? field : `-${field}`;
  else next = preferDesc.includes(field) ? `-${field}` : field;

  renderSortState(next);
  applyFilter({ sort: next });
}

// ── Store and connection rendering ────────────────────────────────────────

function onStoreChange(change) {
  switch (change.type) {
    case 'loaded':
    case 'appended':
    case 'structural':
      table.refresh();
      renderSelection();
      renderCount();
      break;
    case 'changed':
      table.update(change.keys);
      break;
    case 'selection':
      table.decorate();
      renderSelection();
      break;
    case 'cursor':
      table.decorate();
      break;
    default:
      break;
  }
}

function renderConnection(state) {
  const node = $('#conn');
  node.dataset.state = state;
  setText(node.querySelector('.conn-label'), state);
  node.title = {
    live: 'Receiving live updates',
    connecting: 'Reconnecting to the update stream',
    restarting: 'The server is restarting — checking every 10 seconds, and reconnecting when it is back',
  }[state] || 'Not receiving updates — values may be stale';
}

function renderCount() {
  const shown = store.order.length;
  setText($('#table-count'),
    store.total ? `${shown} of ${store.total} shown` : 'No torrents match');
  $('#load-more').hidden = !store.nextCursor;
  $('#torrent-empty').hidden = store.total > 0;
  if (!store.total) {
    fill($('#torrent-empty'),
      instances.length
        ? el('p', {}, 'No torrents match this filter.')
        : el('p', {}, 'No instances configured yet. ',
          el('a', { href: '#', onClick: (e) => { e.preventDefault(); showView('settings'); } },
            'Add one in Settings'), '.'));
  }
}

function renderSelection() {
  const count = store.selection.size;
  const bar = $('#selection-bar');
  bar.hidden = count === 0;
  setText($('#selection-count'), `${fmt.plural(count, 'torrent')} selected`);

  // "All matching" must never quietly mean "the loaded page".
  const allBtn = $('#select-all-matching');
  if (store.total > store.order.length && count === store.order.length && count > 0) {
    allBtn.hidden = false;
    setText(allBtn, `Select all ${store.total} matching`);
  } else {
    allBtn.hidden = true;
  }
  $('#select-page').checked = count > 0 && count >= store.order.length;
  $('#select-page').indeterminate = count > 0 && count < store.order.length;
}

// ── Chrome ────────────────────────────────────────────────────────────────

function bindChrome() {
  // The router intercepts these; the href is set here because only the
  // router knows the application's base URL.
  for (const link of $$('.topbar nav a[data-view]')) {
    link.href = router.href(link.dataset.view);
  }

  on($('#select-page'), 'change', (e) => store.selectLoaded(e.target.checked));
  on($('#selection-clear'), 'click', () => store.clearSelection());
  on($('#select-all-matching'), 'click', async () => {
    try {
      const targets = await store.allMatchingTargets();
      for (const t of targets) store.selection.add(`${t.instance}:${t.hash}`);
      store.emit({ type: 'selection' });
      actions.toast('ok', 'Selection expanded', `${fmt.plural(targets.length, 'torrent')} selected.`);
    } catch (err) {
      actions.reportError(err, 'Could not expand selection');
    }
  });

  for (const btn of $$('.selection-bar button[data-act]')) {
    on(btn, 'click', () => actions.run(btn.dataset.act, store.targets()));
  }

  on($('#add-btn'), 'click', () => actions.add({
    defaults: { instance: instances.length ? instances[0].id : null },
  }));
  on($('#f-content-clear'), 'click', () => {
    const filter = { ...store.filter };
    delete filter.content_key;
    router.setQuery(toQuery(filter));
  });
  on($('#load-more'), 'click', () => store.loadMore());
  on($('#logout-btn'), 'click', async () => {
    try { await api.post('auth/logout'); } finally { window.location.href = 'login.html'; }
  });
  on($('#theme-toggle'), 'click', toggleTheme);
  on($('#help-btn'), 'click', showHelp);
}

/** A content-group filter has no control in the filter bar, so without
 *  this the list would look inexplicably short with nothing to explain it
 *  or clear it. */
function renderContentFilterChip() {
  const chip = $('#f-content-group');
  const key = store.filter.content_key;
  chip.hidden = !key;
  if (key) setText(chip.querySelector('.label'), `One content group · ${key.slice(0, 8)}`);
}

/** Show one page. Visibility only — loading is applyRoute's job. */
function showView(view) {
  for (const name of router.routes()) {
    $(`#view-${name}`).hidden = name !== view;
  }
  for (const link of $$('.topbar nav a[data-view]')) {
    if (link.dataset.view === view) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  // The filter and selection bars belong to the torrent table only.
  $('#filterbar').hidden = view !== 'torrents';
  renderContentFilterChip();
  if (view !== 'torrents') $('#selection-bar').hidden = true;
  document.title = view === 'overview'
    ? 'Torrent Manager'
    : `${view[0].toUpperCase()}${view.slice(1)} · Torrent Manager`;
}

/** Go to the torrent table under a filter, from a dashboard or content
 *  link.
 *
 *  It starts from a clean filter rather than the one already in force.
 *  "Show these" has to show exactly those: carrying over a search term or
 *  a risk filter from wherever the reader happened to be would silently
 *  AND with the new one and show nothing, which is precisely the bug this
 *  replaced. Only the sort is kept, because that is a display preference
 *  rather than a filter.
 *
 *  This is navigation, so it pushes: Back returns you to where you were. */
function jumpToTorrents(patch) {
  router.navigate('torrents', {
    query: toQuery({ sort: store.filter.sort, ...patch }),
  });
}

function openDetail(key) {
  if (store.filter.open === key) return;
  router.navigate(currentView, {
    param: router.route().param,
    query: toQuery({ ...store.filter, open: key }),
  });
  drawerPushed = true;
}

function closeDetail() {
  if (!store.filter.open) {
    detail.close();
    return;
  }
  if (drawerPushed) {
    // Step back to the entry before the drawer, so Back does not reopen
    // what was just closed.
    drawerPushed = false;
    window.history.back();
    return;
  }
  // Arrived here on a direct link: there is nothing of ours to go back to.
  const filter = { ...store.filter };
  delete filter.open;
  router.setQuery(toQuery(filter));
}

// ── Keyboard ──────────────────────────────────────────────────────────────

function bindKeyboard() {
  on(document, 'keydown', (e) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName || '')
      || document.activeElement?.isContentEditable;

    if (e.key === 'Escape') {
      if (detail.isOpen()) closeDetail();
      return;
    }
    if (typing) return;

    switch (e.key) {
      case '/':
        e.preventDefault();
        $('#f-q').focus();
        $('#f-q').select();
        break;
      case 'j':
      case 'k': {
        e.preventDefault();
        const key = store.moveCursor(e.key === 'j' ? 1 : -1);
        if (key) table.scrollTo(key);
        break;
      }
      case 'x':
        if (store.cursorKey) { e.preventDefault(); store.toggle(store.cursorKey); }
        break;
      case 'Enter':
        if (store.cursorKey) { e.preventDefault(); openDetail(store.cursorKey); }
        break;
      case 'a':
        e.preventDefault();
        actions.add({ defaults: { instance: instances.length ? instances[0].id : null } });
        break;
      case '?':
        e.preventDefault();
        showHelp();
        break;
      default:
        break;
    }
  });
}

function showHelp() {
  actions.openDialog({
    title: 'Keyboard shortcuts',
    confirmLabel: 'Close',
    build: (body) => {
      const rows = [
        ['/', 'Focus search'],
        ['j / k', 'Move the row cursor'],
        ['x', 'Toggle selection of the cursor row'],
        ['Enter', 'Open the detail drawer'],
        ['a', 'Add torrents'],
        ['Esc', 'Close the drawer or a dialog'],
        ['?', 'This list'],
      ];
      fill(body, el('table', { class: 'grid' },
        el('tbody', {}, rows.map(([k, what]) => el('tr', {},
          el('td', {}, el('kbd', {}, k)), el('td', {}, what))))));
      return () => ({});
    },
  });
}

// ── Theme ─────────────────────────────────────────────────────────────────

function applyStoredTheme() {
  try {
    const stored = localStorage.getItem('tm-theme');
    if (stored) document.documentElement.dataset.theme = stored;
  } catch {
    // Private browsing can throw on access; the media query still applies.
  }
}

function toggleTheme() {
  const root = document.documentElement;
  const current = root.dataset.theme
    || (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
  const next = current === 'dark' ? 'light' : 'dark';
  root.dataset.theme = next;
  try { localStorage.setItem('tm-theme', next); } catch { /* ignore */ }
}
