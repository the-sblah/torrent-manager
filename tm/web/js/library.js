// The library: content organised the way a tracker organises it.
//
//   /library                         the categories, with what each holds
//   /library/<category>[/<sub>]      the works in them, one row per title
//   /library/work/<id>[/<tab>]       one work, in tabs: description,
//                                    screenshots, releases, trackers, actions
//   /library/unsorted                held releases not filed yet
//
// Every row carries a PRESENT/IGNORED/MISSING count over the trackers that
// count — see docs/library.md. The three always add up to the same total,
// because each tracker is in exactly one of them.

import { $, el, fill } from './dom.js';
import { api } from './api.js';
import * as fmt from './format.js';
import * as router from './router.js';
import { openDialog, toast, reportError } from './actions.js';
import * as bbcode from './bbcode.js';
import * as imagePolicy from './image-policy.js';

const SORTS = [
  ['title', 'Title'],
  ['-size', 'Largest'],
  ['-releases', 'Most releases'],
  ['-recent', 'Recently changed'],
  ['-year', 'Newest year'],
  ['year', 'Oldest year'],
  ['-unseeded', 'Most unseeded'],
];

// Works with files on disk that no live torrent holds, across every
// subcategory: /library/unseeded.
const UNSEEDED = 'unseeded';

let trackers = [];
let instances = [];
let tree = [];
// Bumped by every load, so a slow response for a page the reader has
// already left does not paint over the page they are on.
let generation = 0;

export function setTrackers(list) { trackers = list || []; }
export function setInstances(list) { instances = list || []; }

const root = () => $('#library-root');

function link(param, text, attrs = {}) {
  return el('a', { href: router.href('library', { param }), 'data-route': true, ...attrs }, text);
}

function go(param, query = null, replace = false) {
  router.navigate('library', { param, query, replace });
}

/** Render whatever the URL says. */
export async function load(param, query) {
  const mine = ++generation;
  // Another tab of the title on screen: no refetch, only a switch.
  if (param.startsWith('work/') && shownWork && root().contains(shownWork.node)) {
    const [, id, tab = ''] = param.split('/');
    if (Number(id) === shownWork.id) {
      shownWork.select(tab);
      return;
    }
  }
  try {
    const cats = await api.get('library/categories');
    if (mine !== generation) return;
    tree = cats.items || [];
    if (!param) await renderHome(mine);
    else if (param === 'unsorted') await renderUnsorted(mine, query);
    else if (param === UNSEEDED) await renderList(mine, UNSEEDED, query);
    else if (param.startsWith('work/')) {
      const [, id, tab = ''] = param.split('/');
      await renderWork(mine, Number(id), tab);
    }
    else await renderList(mine, param, query);
  } catch (err) {
    if (mine === generation) reportError(err, 'Could not load the library');
  }
}

function findCategory(path) {
  for (const top of tree) {
    if (top.path === path) return { top, sub: null };
    for (const child of top.children) if (child.path === path) return { top, sub: child };
  }
  return null;
}

function subcategories(kind = '') {
  return tree.flatMap((top) => top.children
    .filter((c) => !kind || c.kind === kind)
    .map((c) => ({ ...c, label: `${top.name} › ${c.name}` })));
}

function breadcrumb(...parts) {
  const out = [link('', 'Library')];
  for (const [param, text] of parts) out.push(' › ', param === null ? text : link(param, text));
  return el('nav', { class: 'breadcrumb', 'aria-label': 'Breadcrumb' }, out);
}

// ── The PRESENT / IGNORED / MISSING badge ─────────────────────────────────

function counts(c, { label = true } = {}) {
  if (!c) return el('span', { class: 'hint' }, '—');
  const title = `${fmt.plural(c.present, 'tracker')} with it · ${c.ignored} ignored · `
    + `${c.missing} without it`;
  // The visually hidden text is what a screen reader announces; an
  // aria-label on a plain span is ignored by most of them.
  return el('span', { class: 'tcount', title },
    el('b', { class: 'present' }, String(c.present)), '/',
    el('span', { class: 'ignored' }, String(c.ignored)), '/',
    el('span', { class: c.missing ? 'missing' : 'none' }, String(c.missing)),
    label ? el('span', { class: 'visually-hidden' }, ` — ${title}`) : null);
}

// ── Home ──────────────────────────────────────────────────────────────────

async function renderHome(mine) {
  const [unsorted, disk] = await Promise.all([
    api.get('library/unsorted', { limit: 1 }),
    api.get('library/disk'),
  ]);
  if (mine !== generation) return;

  const blocks = tree.map((top) => el('section', { class: 'card lib-category' },
    el('h2', {}, link(top.path, top.name), ' ', el('span', { class: 'hint' }, `${top.works}`)),
    top.children.length
      ? el('ul', { class: 'lib-subs' }, top.children.map((c) => el('li', {},
        link(c.path, c.name), ' ', el('span', { class: 'hint' }, String(c.works)))))
      : el('p', { class: 'hint' }, 'No subcategories yet.')));

  fill(root(),
    el('div', { class: 'lib-head' },
      el('h1', {}, 'Library'),
      el('span', { class: 'hint' }, 'Categories are managed in Settings.')),
    unsorted.total
      ? el('div', { class: 'card lib-unsorted' },
        el('p', {}, el('b', {}, fmt.plural(unsorted.total, 'release')),
          ' on your instances are not filed yet. '),
        link('unsorted', 'File them →', { class: 'button-link' }))
      : null,
    disk.enabled ? diskCard(disk) : null,
    el('div', { class: 'lib-grid' }, blocks));
  document.title = 'Library · Torrent Manager';
}

function diskCard(disk) {
  const scanned = disk.finished_at
    ? `Last disk scan ${fmt.ago(disk.finished_at)}.`
    : 'The disk has not been scanned yet.';
  const run = el('button', { class: 'small' }, disk.running ? 'Scanning…' : 'Scan now');
  run.disabled = disk.running;
  run.addEventListener('click', async () => {
    try {
      await api.post('library/disk/run');
      toast('ok', 'Disk scan started', 'Reload in a minute to see what it found.');
      run.disabled = true;
      run.textContent = 'Scanning…';
    } catch (err) {
      reportError(err, 'Could not start the disk scan');
    }
  });
  return el('div', { class: 'card lib-unsorted' },
    el('p', {},
      disk.unseeded_items
        ? [el('b', {}, fmt.plural(disk.unseeded_items, 'folder')),
          ` of your library (${fmt.bytes(disk.unseeded_size)}) have files no live torrent holds. `]
        : 'Every file of your library is held by a live torrent. ',
      el('span', { class: 'hint' }, scanned),
      disk.error ? el('span', { class: 'badge danger', title: disk.error }, 'last scan failed') : null),
    el('div', { class: 'card-actions' },
      disk.unseeded_items ? link(UNSEEDED, 'See them →', { class: 'button-link' }) : null,
      run));
}

// ── A list of works ───────────────────────────────────────────────────────

async function renderList(mine, path, query) {
  const unseeded = path === UNSEEDED;
  const found = unseeded
    ? { top: { path: UNSEEDED, name: 'On disk, not seeded', children: [] }, sub: null }
    : findCategory(path);
  if (!found) {
    fill(root(), breadcrumb(), el('p', { class: 'empty' }, `No category "${path}".`));
    return;
  }
  const { top, sub } = found;
  const q = query.get('q') || '';
  const sort = query.get('sort') || (unseeded ? '-unseeded' : 'title');

  const search = el('input', {
    class: 'search', type: 'search', placeholder: 'Search titles and release names…',
    'aria-label': 'Search', value: q, autocomplete: 'off',
  });
  let timer = null;
  search.addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(() => go(path, queryOf({ q: search.value, sort }), true), 250);
  });
  const sortSelect = el('select', { 'aria-label': 'Sort' },
    SORTS.map(([value, label]) => el('option', { value, selected: value === sort }, label)));
  sortSelect.addEventListener('change', () => go(path, queryOf({ q, sort: sortSelect.value }), true));

  const tbody = el('tbody');
  const more = el('button', { class: 'small', hidden: true }, 'Load more');
  const total = el('span', { class: 'hint' });

  fill(root(),
    sub ? breadcrumb([top.path, top.name], [null, sub.name]) : breadcrumb([null, top.name]),
    el('div', { class: 'lib-head' },
      el('h1', {}, sub ? sub.name : top.name),
      sub ? el('span', { class: 'badge muted' }, sub.kind) : null),
    !sub && top.children.length
      ? el('div', { class: 'cat-chips lib-subnav' }, top.children.map((c) =>
        link(c.path, `${c.name} (${c.works})`, { class: 'cat-chip' })))
      : null,
    el('div', { class: 'card' },
      el('div', { class: 'viz-filters' }, search, sortSelect),
      el('div', { class: 'table-scroll' }, el('table', { class: 'grid lib-works' },
        el('thead', {}, el('tr', {},
          el('th', {}, 'Title'),
          el('th', { class: 'num' }, 'Size'),
          el('th', { class: 'num' }, 'Files'),
          el('th', { class: 'num' }, 'Releases'),
          el('th', { class: 'num', title: 'Trackers with it / ignored / without it' },
            'With / ign. / without'))),
        tbody)),
      el('div', { class: 'card-actions' }, more, total)));
  document.title = `${sub ? sub.name : top.name} · Library · Torrent Manager`;
  if (q) search.focus();

  let cursor = '';
  const page = async () => {
    const res = await api.get('library/works', unseeded
      ? { unseeded: 1, q, sort, cursor, limit: 100 }
      : { category: path, q, sort, cursor, limit: 100 });
    if (mine !== generation) return;
    const rows = (res.items || []).map((w) => workRow(w, !sub));
    if (!cursor && !rows.length) {
      fill(tbody, el('tr', {}, el('td', { colspan: '5', class: 'empty' },
        q ? 'Nothing matches.' : unseeded ? 'Every file on disk is seeded.' : 'Nothing filed here yet.')));
    } else {
      tbody.append(...rows);
    }
    cursor = res.next_cursor || '';
    more.hidden = !cursor;
    total.textContent = fmt.plural(res.total, 'title');
  };
  more.addEventListener('click', () => page().catch((err) => reportError(err, 'Could not load more')));
  await page();
}

function queryOf(values) {
  const out = new URLSearchParams();
  for (const [k, v] of Object.entries(values)) if (v && !(k === 'sort' && v === 'title')) out.set(k, v);
  return out;
}

function workRow(w, showSub) {
  const detail = [];
  if (showSub) detail.push(w.subcategory_name);
  if (w.kind === 'series' && (w.seasons || w.episodes)) {
    detail.push([w.seasons ? fmt.plural(w.seasons, 'season') : '',
      w.episodes ? fmt.plural(w.episodes, 'episode') : ''].filter(Boolean).join(' · '));
  }
  if (w.kind === 'book' && w.episodes) detail.push(fmt.plural(w.episodes, 'volume'));
  if (!w.held) detail.push('not on your instances');
  if (w.unseeded_size) detail.push(`${fmt.bytes(w.unseeded_size)} on disk not seeded`);
  return el('tr', {},
    el('td', {},
      link(`work/${w.id}`, w.year ? `${w.title} (${w.year})` : w.title),
      detail.length ? el('div', { class: 'hint' }, detail.join(' · ')) : null),
    el('td', { class: 'num' }, w.size ? fmt.bytes(w.size) : '—'),
    el('td', { class: 'num' }, w.file_count ? String(w.file_count) : '—'),
    el('td', { class: 'num' }, String(w.releases)),
    el('td', { class: 'num' }, counts(w.trackers)));
}

// ── One work ──────────────────────────────────────────────────────────────

// The tabs of a title's page, each its own URL: /library/work/<id>/<tab>,
// the first with no suffix.
const WORK_TABS = [
  ['description', 'Description'],
  ['screenshots', 'Screenshots'],
  ['releases', 'Releases'],
  ['trackers', 'Trackers'],
  ['actions', 'Actions'],
];

// The title on screen: its id, its root node, and how to switch tab.
let shownWork = null;

// Which description is shown first: Calewood's, the one written for the
// re-upload, then the original Sharewood one.
const DESCRIPTION_ORDER = ['lacale', 'sharewood'];

function workTabParam(id, tab) {
  return !tab || tab === WORK_TABS[0][0] ? `work/${id}` : `work/${id}/${tab}`;
}

async function renderWork(mine, id, tab) {
  const [detail, texts] = await Promise.all([
    api.get(`library/works/${id}`),
    api.get(`library/works/${id}/texts`).then((r) => r.items || []),
    imagePolicy.load(),
  ]);
  if (mine !== generation) return;
  const w = detail.work;
  const found = findCategory(w.path);
  const crumbs = found
    ? [[found.top.path, found.top.name], [w.path, w.subcategory_name], [null, w.title]]
    : [[null, w.title]];

  const described = ['movie', 'series'].includes(w.kind);
  const poster = described && detail.tmdb_state === 'matched'
    ? el('img', {
      class: 'lib-poster',
      alt: '',
      src: router.resolve(`api/v1/library/works/${w.id}/poster`).pathname,
      onError: (e) => e.target.remove(),
    })
    : null;

  const facts = [w.subcategory_name, fmt.plural(w.releases, 'release')];
  if (w.size) facts.push(fmt.bytes(w.size));
  if (!w.held) facts.push('not on your instances');

  // Each panel is built the first time it is shown: the screenshots come
  // from other sites, and should not be fetched until asked for.
  // A decision about an image site changes both image tabs: the one shown
  // is redrawn at once, the other when next shown.
  let currentTab = '';
  const view = { choice: 0 };
  view.imagesDecided = () => {
    for (const key of ['description', 'screenshots']) delete panels[key].dataset.built;
    select(currentTab);
  };
  const builders = {
    description: () => descriptionPanel(detail, texts, view),
    screenshots: () => screenshotsPanel(detail, texts, view),
    releases: () => [
      detail.groups.length ? positionsCard(w, detail) : null,
      releasesCard(w, detail.releases),
    ],
    trackers: () => trackerCard(w, detail.trackers),
    actions: () => actionsPanel(w, detail, described),
  };
  const panels = {};
  const links = {};
  const labels = {
    releases: ['Releases ', el('span', { class: 'badge muted' }, String(detail.releases.length))],
    trackers: ['Trackers ', counts(w.trackers, { label: false })],
  };
  const nav = el('nav', { class: 'tabs', 'aria-label': 'Title sections' },
    WORK_TABS.map(([key, label]) => {
      links[key] = el('a', {
        href: router.href('library', { param: workTabParam(w.id, key) }),
        'data-route': '',
        'data-tab': key,
      }, labels[key] || label);
      return links[key];
    }));
  const body = el('div', { class: 'lib-tab-panels' },
    WORK_TABS.map(([key]) => {
      panels[key] = el('div', { 'data-work-tab': key, hidden: true });
      return panels[key];
    }));

  const select = (requested) => {
    const key = WORK_TABS.some(([k]) => k === requested) ? requested : WORK_TABS[0][0];
    currentTab = key;
    for (const [k] of WORK_TABS) {
      panels[k].hidden = k !== key;
      if (k === key) links[k].setAttribute('aria-current', 'page');
      else links[k].removeAttribute('aria-current');
    }
    if (!panels[key].dataset.built) {
      panels[key].dataset.built = 'true';
      fill(panels[key], builders[key]());
    }
    const label = WORK_TABS.find(([k]) => k === key)[1];
    document.title = key === WORK_TABS[0][0]
      ? `${w.title} · Library · Torrent Manager`
      : `${label} · ${w.title} · Library · Torrent Manager`;
  };

  const node = el('div', { class: 'lib-work' },
    breadcrumb(...crumbs),
    el('div', { class: 'lib-hero' },
      poster,
      el('div', {},
        el('div', { class: 'lib-head' },
          el('h1', {}, w.year ? `${w.title} (${w.year})` : w.title),
          counts(w.trackers),
          w.locked ? el('span', { class: 'badge muted', title: 'Edited by hand: never re-derived from release names' }, 'edited') : null),
        el('p', { class: 'hint' }, facts.join(' · ')))),
    nav,
    body);
  fill(root(), node);
  shownWork = { id: w.id, node, select };
  select(tab);
}

// ── Description ───────────────────────────────────────────────────────────

function descriptionPanel(detail, texts, view) {
  const releases = new Map(detail.releases.map((r) => [r.id, r]));
  const byRelease = new Map();
  for (const t of texts) {
    if (!byRelease.has(t.release)) byRelease.set(t.release, {});
    byRelease.get(t.release)[t.kind] = t.body;
  }
  // Held releases first, then the page's own order.
  const ordered = [...detail.releases]
    .sort((a, b) => Number(b.held.length > 0) - Number(a.held.length > 0))
    .filter((r) => byRelease.has(r.id));
  const options = ordered.flatMap((r) => DESCRIPTION_ORDER
    .filter((kind) => byRelease.get(r.id)[kind])
    .map((kind) => ({ release: r, kind, body: byRelease.get(r.id)[kind] })));

  const synopsis = detail.overview
    ? el('div', { class: 'card' },
      el('h2', {}, 'Synopsis'),
      el('p', { class: 'lib-overview' }, detail.overview),
      el('p', { class: 'hint' }, 'From TMDB.'))
    : null;

  if (!options.length) {
    return [synopsis, el('div', { class: 'card' },
      el('h2', {}, 'Description'),
      el('p', { class: 'hint' },
        'No description for this title: none came with its releases from the Sharewood '
        + 'catalogue.'),
      nfoButton(ordered[0], byRelease))];
  }

  const shown = el('div', { class: 'bbcode' });
  const tools = el('div', { class: 'lib-desc-tools' });
  const held = el('div');
  const choose = (option) => {
    // Kept across a redraw after an image site is decided.
    view.choice = options.indexOf(option);
    const hosts = new Set();
    fill(shown, bbcode.render(option.body, {
      decide: imagePolicy.decide,
      onHeld: (host) => hosts.add(host),
    }));
    fill(held, imagePolicy.notice([...hosts], view.imagesDecided));
    fill(tools,
      options.length > 1
        ? picker(options, option, choose)
        : el('span', { class: 'hint' }, TEXT_LABELS[option.kind]),
      nfoButton(option.release, byRelease));
  };
  choose(options[view.choice] || options[0]);
  return [synopsis, el('div', { class: 'card' },
    el('div', { class: 'lib-desc-head' }, el('h2', {}, 'Description'), tools),
    held,
    shown)];
}

function picker(options, current, choose) {
  const multipleReleases = new Set(options.map((o) => o.release.id)).size > 1;
  const select = el('select', { 'aria-label': 'Description shown' },
    options.map((o, i) => el('option', { value: String(i), selected: o === current },
      multipleReleases ? `${TEXT_LABELS[o.kind]} — ${o.release.name}` : TEXT_LABELS[o.kind])));
  select.addEventListener('change', () => choose(options[Number(select.value)]));
  return select;
}

function nfoButton(release, byRelease) {
  const nfo = release && byRelease.get(release.id)?.nfo;
  if (!nfo) return null;
  return el('button', {
    class: 'small',
    type: 'button',
    onClick: () => openDialog({
      title: `NFO — ${release.name}`,
      confirmLabel: 'Close',
      build: (body) => {
        fill(body, el('pre', { class: 'lib-text lib-nfo' }, nfo));
        return () => ({});
      },
    }),
  }, 'View NFO');
}

// ── Screenshots ───────────────────────────────────────────────────────────

// Smaller than this on either side is a banner or an icon, not a picture.
const MIN_IMAGE = 120;

function screenshotsPanel(detail, texts, view) {
  const names = new Map(detail.releases.map((r) => [r.id, r.name]));
  const order = { screenshots: 0, lacale: 1, sharewood: 2 };
  const seen = new Set();
  const found = [];
  const held = new Set();
  for (const t of [...texts].sort((a, b) => (order[a.kind] ?? 9) - (order[b.kind] ?? 9))) {
    if (t.kind === 'nfo') continue;
    for (const image of bbcode.images(t.body)) {
      if (seen.has(image.src)) continue;
      seen.add(image.src);
      // Only images from allowed sites are requested at all.
      const decision = imagePolicy.decide(image.src);
      if (decision === imagePolicy.UNKNOWN) held.add(imagePolicy.hostOf(image.src));
      if (decision !== imagePolicy.ALLOWED) continue;
      found.push({ ...image, release: names.get(t.release) || '' });
    }
  }

  const status = el('p', { class: 'hint', 'aria-live': 'polite' });
  const card = el('div', { class: 'card' },
    el('h2', {}, 'Screenshots'),
    el('p', { class: 'hint' },
      'Pictures from the imported descriptions, and screenshots pasted when preparing an '
      + 'upload. Small banners and icons are left out. They load from the sites that host '
      + 'them, and only from sites you allowed.'),
    imagePolicy.notice([...held], view.imagesDecided),
    status);
  if (!found.length) {
    status.textContent = held.size
      ? 'No images from allowed sites.'
      : 'No images in this title\'s descriptions.';
    return card;
  }

  let pending = found.length;
  let kept = 0;
  const settle = (keep, figure) => {
    if (!keep) figure.remove();
    else kept += 1;
    pending -= 1;
    status.textContent = pending
      ? `Loading ${fmt.plural(pending, 'image')}…`
      : kept ? fmt.plural(kept, 'image') : 'No pictures: only banners and icons, or images no longer online.';
  };
  const grid = el('div', { class: 'lib-shots' }, found.map((image) => {
    const figure = el('figure', { class: 'lib-shot' });
    const img = el('img', {
      src: image.src,
      alt: '',
      loading: 'lazy',
      referrerpolicy: 'no-referrer',
      onLoad: (e) => settle(e.target.naturalWidth >= MIN_IMAGE && e.target.naturalHeight >= MIN_IMAGE, figure),
      onError: () => settle(false, figure),
    });
    fill(figure,
      el('a', { href: image.href || image.src, target: '_blank', rel: 'noreferrer noopener' }, img),
      image.release ? el('figcaption', { class: 'hint' }, image.release) : null);
    return figure;
  }));
  status.textContent = `Loading ${fmt.plural(pending, 'image')}…`;
  card.append(grid);
  return card;
}

// ── Actions ───────────────────────────────────────────────────────────────

function actionsPanel(w, detail, described) {
  const action = (label, onClick, text) => el('div', { class: 'lib-action' },
    el('button', { class: 'small', onClick }, label),
    el('p', { class: 'hint' }, text));
  return [
    el('div', { class: 'card lib-actions-card' },
      el('h2', {}, 'This title'),
      action('Rename', () => renameWork(w),
        'Change the title or the year. Releases still parsed to the old title keep landing here.'),
      action('Move', () => moveWork(w),
        `Move it, with all its releases, to another ${w.kind} subcategory.`),
      action('Merge another title into this', () => mergeInto(w),
        'Fold a duplicate into this one: its releases join these, and its names keep finding this title.')),
    described ? tmdbCard(w, detail) : null,
  ];
}

// What each state reads as, and why a tracker is in it.
const TRACKER_STATE = {
  present: ['ok', 'has it'],
  missing: ['warn', 'without it'],
  ignored: ['muted', 'ignored'],
  unset: ['muted', 'not counted'],
};
const TRACKER_VIA = {
  held: 'held',
  imported: 'imported',
  tracker: 'set on the tracker',
  work: 'set for this title',
};

function trackerCard(w, states) {
  return el('div', { class: 'card' },
    el('h2', {}, 'Trackers'),
    el('p', { class: 'hint' },
      'Held means one of your instances seeds it; imported presence comes from the Sharewood '
      + 'catalogue and is dated. Whether a tracker takes this subcategory is set on the tracker, '
      + 'in ', el('a', { href: router.href('settings', { param: 'trackers' }), 'data-route': '' }, 'Settings → Trackers'),
      '. A tracker with no answer is not counted. An override applies to this title only.'),
    states.length
      ? el('div', { class: 'table-scroll' }, el('table', { class: 'grid' },
        el('thead', {}, el('tr', {}, el('th', {}, 'Tracker'), el('th', {}, 'State'), el('th', {}, 'For this title'))),
        el('tbody', {}, states.map((t) => {
          const select = el('select', { 'aria-label': `Override for ${t.name}` },
            el('option', { value: '', selected: t.override === null }, 'As the tracker says'),
            el('option', { value: 'ignore', selected: t.override === true }, 'Ignore'),
            el('option', { value: 'count', selected: t.override === false }, 'Count it'));
          select.addEventListener('change', () => setOverride(w, t.slug, select.value));
          const [tone, label] = TRACKER_STATE[t.state] || ['muted', t.state];
          return el('tr', { 'data-state': t.state },
            el('td', {}, el('a', {
              // Its library tab: what it takes is what this row is about.
              href: router.href('settings', { param: `trackers/${t.slug}/library` }), 'data-route': '',
            }, t.name)),
            el('td', {},
              el('span', { class: `badge ${tone}` }, label),
              t.via ? el('span', { class: 'hint' }, ` ${TRACKER_VIA[t.via] || t.via}`) : null,
              t.seen_at ? el('span', { class: 'hint' }, `, as of ${fmt.datetime(t.seen_at)}`) : null,
              t.url ? [' ', el('a', { href: t.url, target: '_blank', rel: 'noreferrer noopener' }, 'page')] : null),
            el('td', {}, select));
        }))))
      : el('p', { class: 'hint' }, 'No trackers yet.'));
}

function positionsCard(w, detail) {
  const byId = new Map(detail.releases.map((r) => [r.id, r]));
  return el('div', { class: 'card' },
    el('h2', {}, w.kind === 'series' ? 'Seasons and episodes' : 'Volumes'),
    detail.groups.map((g) => el('section', { class: 'lib-season' },
      el('h3', {}, g.label, ' ', counts(g.trackers)),
      el('div', { class: 'table-scroll' }, el('table', { class: 'grid' }, el('tbody', {}, g.entries.map((e) => el('tr', {},
        el('td', { class: 'mono' }, e.label),
        el('td', {}, e.releases.map((rid) => el('div', { class: 'hint' }, byId.get(rid)?.name || `#${rid}`))),
        el('td', { class: 'num' }, counts(e.trackers))))))))));
}

function releasesCard(w, releases) {
  return el('div', { class: 'card' },
    el('h2', {}, 'Releases'),
    el('div', { class: 'table-scroll' }, el('table', { class: 'grid' },
      el('thead', {}, el('tr', {},
        el('th', {}, 'Release'), el('th', { class: 'num' }, 'Size'), el('th', { class: 'num' }, 'Files'),
        el('th', {}, 'On your instances'), el('th', { class: 'num' }, 'Trackers'), el('th', {}))),
      el('tbody', {}, releases.map((r) => el('tr', {},
        el('td', {},
          el('div', { class: 'mono' }, r.name),
          el('div', { class: 'hint' },
            placement(r),
            r.texts.map((kind) => [' · ', el('a', {
              href: '#', onClick: (e) => { e.preventDefault(); showText(r, kind); },
            }, TEXT_LABELS[kind] || kind)]))),
        el('td', { class: 'num' }, r.size ? fmt.bytes(r.size) : '—'),
        el('td', { class: 'num' }, r.file_count ? String(r.file_count) : '—'),
        el('td', {}, heldCopies(r)),
        el('td', { class: 'num' }, counts(r.trackers)),
        el('td', { class: 'actions' },
          el('button', { class: 'small', onClick: () => moveRelease(w, r) }, 'Move'),
          ' ',
          el('button', { class: 'small', onClick: () => unsort([r.id], w) }, 'Unsort'))))))));
}

const TEXT_LABELS = { lacale: 'Calewood description', sharewood: 'Sharewood description', nfo: 'NFO' };

function placement(r) {
  const labels = { manual: 'filed by hand', legacy: 'filed by the import', qbit: 'filed by its qBittorrent category' };
  if (r.origin === 'disk' && r.placed_by === 'legacy') return 'filed by the disk scan';
  return labels[r.placed_by] || '';
}

function heldCopies(r) {
  if (r.origin === 'disk') return el('span', { class: 'badge warn' }, 'on disk, not seeded');
  if (!r.held.length) return el('span', { class: 'hint' }, 'not held');
  return el('div', {},
    r.held.map((c) => el('div', { class: 'hint' },
      `${c.instance_name} · ${trackerName(c.tracker)} · `,
      el('span', { class: 'mono' }, c.category || 'no category'))),
    r.qbit_mismatch
      ? el('div', {}, el('span', {
        class: 'badge warn',
        title: 'A copy\'s qBittorrent category is not one of this subcategory\'s names',
      }, 'category differs'))
      : null);
}

function trackerName(slug) {
  if (!slug) return 'unattributed';
  return trackers.find((t) => t.slug === slug)?.name || slug;
}

async function showText(release, kind) {
  try {
    const { body } = await api.get(`library/releases/${release.id}/texts/${kind}`);
    await openDialog({
      title: `${TEXT_LABELS[kind] || kind} — ${release.name}`,
      confirmLabel: 'Close',
      build: (dialogBody) => {
        fill(dialogBody, el('pre', { class: 'lib-text' }, body));
        return () => ({});
      },
    });
  } catch (err) {
    reportError(err, 'Could not load the text');
  }
}

// ── TMDB ──────────────────────────────────────────────────────────────────

function tmdbCard(w, detail) {
  const kindPath = detail.tmdb_type === 'tv' ? 'tv' : 'movie';
  const body = el('div', {});
  const card = el('div', { class: 'card lib-tmdb' }, el('h2', {}, 'TMDB'), body);

  if (detail.tmdb_state === 'matched') {
    fill(body, el('p', {},
      'Matched to ',
      el('a', { href: `https://www.themoviedb.org/${kindPath}/${detail.tmdb_id}`, target: '_blank', rel: 'noreferrer noopener' },
        `${kindPath} ${detail.tmdb_id}`),
      '. ',
      el('button', { class: 'small', onClick: () => resetTmdb(w) }, 'Wrong? Look it up again')));
    return card;
  }

  const results = el('div', { class: 'lib-candidates' });
  const query = el('input', { type: 'search', value: w.title, 'aria-label': 'Search TMDB' });
  const year = el('input', { type: 'number', min: '0', step: '1', value: w.year || '', 'aria-label': 'Year', class: 'lib-year' });
  const search = async () => {
    try {
      const res = await api.post(`library/works/${w.id}/tmdb/search`, { query: query.value, year: Number(year.value) || 0 });
      showCandidates(w, results, res.items || []);
    } catch (err) {
      reportError(err, 'Could not search TMDB');
    }
  };
  const form = el('form', { class: 'viz-filters', onSubmit: (e) => { e.preventDefault(); search(); } },
    query, year, el('button', { class: 'small', type: 'submit' }, 'Search'));

  const lead = {
    ambiguous: 'The automatic lookup found possible matches but none it was sure of. Pick the right one, or search.',
    none: 'The automatic lookup found nothing. Search under another title, perhaps the original one.',
  }[detail.tmdb_state] || 'Not looked up yet. It happens in the background once a TMDB key is set in Settings; you can also search now.';
  fill(body, el('p', { class: 'hint' }, lead), form, results);
  if (detail.tmdb_state === 'ambiguous') {
    api.get(`library/works/${w.id}/tmdb`)
      .then((res) => showCandidates(w, results, res.items || []))
      .catch((err) => reportError(err, 'Could not load the candidates'));
  }
  return card;
}

function showCandidates(w, box, candidates) {
  if (!candidates.length) {
    fill(box, el('p', { class: 'hint' }, 'Nothing found.'));
    return;
  }
  fill(box, candidates.map((c) => el('div', { class: 'lib-candidate' },
    el('div', {},
      el('b', {}, c.year ? `${c.title} (${c.year})` : c.title),
      el('span', { class: 'hint' }, ` · ${c.tmdb_type} ${c.tmdb_id}`),
      c.overview ? el('p', { class: 'hint' }, c.overview.length > 240 ? `${c.overview.slice(0, 240)}…` : c.overview) : null),
    el('button', { class: 'small primary', onClick: () => pickTmdb(w, c) }, 'This one'))));
}

async function pickTmdb(w, c) {
  try {
    await api.post(`library/works/${w.id}/tmdb`, { tmdb_id: c.tmdb_id, tmdb_type: c.tmdb_type });
    toast('ok', `Matched to ${c.title}`);
    await refreshWork(w.id);
  } catch (err) {
    reportError(err, 'Could not apply the match');
  }
}

async function resetTmdb(w) {
  try {
    await api.del(`library/works/${w.id}/tmdb`);
    toast('ok', 'It will be looked up again');
    await refreshWork(w.id);
  } catch (err) {
    reportError(err, 'Could not reset the match');
  }
}

// ── Editing a work ────────────────────────────────────────────────────────

/** Reload a title from the server, staying on the tab shown. */
async function refreshWork(id) {
  const [, , tab = ''] = router.route().param.split('/');
  shownWork = null;
  await load(workTabParam(id, tab), new URLSearchParams());
}

async function renameWork(w) {
  const result = await openDialog({
    title: `Rename ${w.title}`,
    confirmLabel: 'Rename',
    hint: 'Releases still parsed to the old title keep landing here.',
    build: (body, { setEnabled }) => {
      const title = el('input', { type: 'text', value: w.title });
      const year = el('input', { type: 'number', min: '0', step: '1', value: w.year || '' });
      fill(body, el('label', {}, 'Title', title), el('label', {}, 'Year', year));
      title.addEventListener('input', () => setEnabled(title.value.trim() !== ''));
      return () => ({ title: title.value.trim(), year: year.value ? Number(year.value) : 0 });
    },
  });
  if (!result) return;
  try {
    await api.put(`library/works/${w.id}`, result);
    toast('ok', 'Renamed');
    await refreshWork(w.id);
  } catch (err) {
    reportError(err, 'Could not rename');
  }
}

async function moveWork(w) {
  const targets = subcategories(w.kind).filter((s) => s.id !== w.subcategory);
  if (!targets.length) {
    toast('warn', `No other ${w.kind} subcategory`, 'A title moves only between subcategories that recognise titles the same way.');
    return;
  }
  const result = await openDialog({
    title: `Move ${w.title}`,
    confirmLabel: 'Move',
    hint: `Only ${w.kind} subcategories are offered. If the title already exists there, the two are merged.`,
    build: (body) => {
      const select = el('select', {}, targets.map((s) => el('option', { value: String(s.id) }, s.label)));
      fill(body, el('label', {}, 'Subcategory', select));
      return () => ({ subcategory: Number(select.value) });
    },
  });
  if (!result) return;
  try {
    const { id } = await api.put(`library/works/${w.id}`, result);
    toast('ok', id === w.id ? 'Moved' : 'Moved and merged');
    go(`work/${id}`);
  } catch (err) {
    reportError(err, 'Could not move');
  }
}

/** A dialog to pick one work, searching within a subcategory. */
async function pickWork({ title, hint, confirmLabel, subcategory, exclude }) {
  const path = subcategories().find((s) => s.id === subcategory)?.path;
  return openDialog({
    title,
    confirmLabel,
    hint,
    build: (body, { setEnabled }) => {
      const input = el('input', { type: 'search', placeholder: 'Search titles…', autocomplete: 'off' });
      const list = el('div', { class: 'lib-pick', role: 'listbox' });
      let chosen = null;
      let timer = null;
      const search = async () => {
        const res = await api.get('library/works', { category: path, q: input.value, limit: 20 });
        fill(list, (res.items || []).filter((x) => x.id !== exclude).map((x) => {
          const option = el('label', { class: 'checkbox' },
            el('input', { type: 'radio', name: 'pick', value: String(x.id) }),
            el('span', {}, x.year ? `${x.title} (${x.year})` : x.title,
              el('span', { class: 'hint' }, ` · ${fmt.plural(x.releases, 'release')}`)));
          option.querySelector('input').addEventListener('change', () => { chosen = x.id; setEnabled(true); });
          return option;
        }));
      };
      input.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(search, 200); });
      fill(body, input, list);
      setEnabled(false);
      search();
      return () => (chosen ? { id: chosen } : null);
    },
  });
}

async function mergeInto(w) {
  const picked = await pickWork({
    title: `Merge into ${w.title}`,
    confirmLabel: 'Merge',
    hint: 'The other title\'s releases move here, and releases parsed to its name keep landing here.',
    subcategory: w.subcategory,
    exclude: w.id,
  });
  if (!picked) return;
  try {
    await api.post('library/works/merge', { into: w.id, works: [picked.id] });
    toast('ok', 'Merged');
    await refreshWork(w.id);
  } catch (err) {
    reportError(err, 'Could not merge');
  }
}

async function moveRelease(w, r) {
  const picked = await pickWork({
    title: 'Move this release to another title',
    confirmLabel: 'Move',
    hint: 'For a release the name parser put under the wrong title.',
    subcategory: w.subcategory,
    exclude: w.id,
  });
  if (!picked) return;
  try {
    await api.put(`library/releases/${r.id}`, { work: picked.id });
    toast('ok', 'Release moved');
    await refreshWork(w.id);
  } catch (err) {
    reportError(err, 'Could not move the release');
  }
}

async function unsort(ids, w) {
  try {
    await api.post('library/releases/assign', { releases: ids, subcategory: 0 });
    toast('ok', 'Back in Unsorted');
    if (w.releases > ids.length) await refreshWork(w.id);
    else go(w.path);
  } catch (err) {
    reportError(err, 'Could not unsort');
  }
}

async function setOverride(w, slug, value) {
  const override = value === 'ignore' ? true : value === 'count' ? false : null;
  try {
    await api.put(`library/works/${w.id}/ignores`, { trackers: { [slug]: override } });
    await refreshWork(w.id);
  } catch (err) {
    reportError(err, 'Could not save the override');
  }
}

// ── Unsorted ──────────────────────────────────────────────────────────────

async function renderUnsorted(mine, query) {
  const filter = {
    q: query.get('q') || '',
    qbit: query.get('qbit') || '',
    tracker: query.get('tracker') || '',
    instance: query.get('instance') || '',
  };
  const inUse = await api.get('library/qbit-categories');
  if (mine !== generation) return;

  const apply = (patch) => go('unsorted', queryOf({ ...filter, ...patch }), true);
  const search = el('input', {
    class: 'search', type: 'search', placeholder: 'Search release names…',
    'aria-label': 'Search', value: filter.q, autocomplete: 'off',
  });
  let timer = null;
  search.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(() => apply({ q: search.value }), 250); });

  const select = (label, value, options, key) => {
    const node = el('select', { 'aria-label': label },
      options.map(([v, text]) => el('option', { value: v, selected: v === value }, text)));
    node.addEventListener('change', () => apply({ [key]: node.value }));
    return node;
  };
  const qbitSelect = select('qBittorrent category', filter.qbit, [
    ['', 'Any qBittorrent category'], ['-', 'No category'],
    ...(inUse.items || []).map((q) => [q.name, `${q.name} (${q.torrents})`]),
  ], 'qbit');
  const trackerSelect = select('Tracker', filter.tracker, [
    ['', 'Any tracker'], ['-', 'Unattributed'], ...trackers.map((t) => [t.slug, t.name]),
  ], 'tracker');
  const instanceSelect = select('Instance', filter.instance, [
    ['', 'Any instance'], ...instances.map((i) => [String(i.id), i.name]),
  ], 'instance');

  const target = el('select', { 'aria-label': 'Subcategory to file into' },
    el('option', { value: '' }, 'File into…'),
    tree.map((top) => el('optgroup', { label: top.name },
      top.children.map((c) => el('option', { value: String(c.id) }, `${c.name}${c.qbit.some((q) => q.primary) ? '' : ' (no qBittorrent name)'}`)))));
  const writeBack = el('input', { type: 'checkbox', checked: true });
  const fileSelected = el('button', { class: 'primary small', disabled: true }, 'File selected');
  const fileAll = el('button', { class: 'small', disabled: true }, 'File all matching');
  const selected = new Set();
  const tbody = el('tbody');
  const more = el('button', { class: 'small', hidden: true }, 'Load more');
  const total = el('span', { class: 'hint' });
  const all = el('input', { type: 'checkbox', 'aria-label': 'Select every row shown' });

  const refreshButtons = () => {
    fileSelected.disabled = !target.value || !selected.size;
    fileSelected.textContent = selected.size ? `File ${selected.size} selected` : 'File selected';
    fileAll.disabled = !target.value;
  };
  target.addEventListener('change', refreshButtons);

  fill(root(),
    breadcrumb([null, 'Unsorted']),
    el('div', { class: 'lib-head' }, el('h1', {}, 'Unsorted')),
    el('p', { class: 'hint' },
      'Releases on your instances that are not filed yet. Narrow the list with the filters, then '
      + 'file a selection — or everything matching — into a subcategory. Each release lands in '
      + 'the title its name parses to. A qBittorrent category mapped in Settings files its '
      + 'releases on its own.'),
    el('div', { class: 'card' },
      el('div', { class: 'viz-filters' }, search, qbitSelect, trackerSelect, instanceSelect),
      el('div', { class: 'viz-filters lib-file-bar' },
        target,
        el('label', { class: 'checkbox', title: 'Where the subcategory has a primary qBittorrent name' },
          writeBack, el('span', {}, 'Also set the qBittorrent category')),
        fileSelected, fileAll),
      el('div', { class: 'table-scroll' }, el('table', { class: 'grid' },
        el('thead', {}, el('tr', {},
          el('th', {}, all), el('th', {}, 'Release'), el('th', { class: 'num' }, 'Size'),
          el('th', {}, 'qBittorrent'), el('th', {}, 'Tracker'), el('th', {}, 'Instances'))),
        tbody)),
      el('div', { class: 'card-actions' }, more, total)));
  document.title = 'Unsorted · Library · Torrent Manager';

  let cursor = '';
  let shown = 0;
  let matching = 0;
  const page = async () => {
    const res = await api.get('library/unsorted', { ...filter, cursor, limit: 200 });
    if (mine !== generation) return;
    matching = res.total;
    const rows = (res.items || []).map((r) => {
      const box = el('input', { type: 'checkbox', 'aria-label': `Select ${r.name}` });
      box.addEventListener('change', () => {
        if (box.checked) selected.add(r.id); else selected.delete(r.id);
        refreshButtons();
      });
      const unique = (values) => [...new Set(values)].join(', ');
      return el('tr', {},
        el('td', {}, box),
        el('td', { class: 'mono' }, r.name),
        el('td', { class: 'num' }, fmt.bytes(r.size)),
        el('td', { class: 'mono' }, unique(r.held.map((c) => c.category || '—'))),
        el('td', {}, unique(r.held.map((c) => trackerName(c.tracker)))),
        el('td', {}, unique(r.held.map((c) => c.instance_name))));
    });
    if (!cursor && !rows.length) {
      fill(tbody, el('tr', {}, el('td', { colspan: '6', class: 'empty' },
        Object.values(filter).some(Boolean) ? 'Nothing unsorted matches.' : 'Everything is filed.')));
    } else {
      tbody.append(...rows);
    }
    shown += rows.length;
    cursor = res.next_cursor || '';
    more.hidden = !cursor;
    total.textContent = `${shown} of ${fmt.plural(matching, 'release')}`;
    fileAll.textContent = `File all ${matching} matching`;
  };

  all.addEventListener('change', () => {
    for (const box of tbody.querySelectorAll('input[type=checkbox]')) {
      if (box.checked !== all.checked) { box.checked = all.checked; box.dispatchEvent(new Event('change')); }
    }
  });

  const file = async (body, count) => {
    const sub = subcategories().find((s) => String(s.id) === target.value);
    try {
      const res = await api.post('library/releases/assign', {
        ...body, subcategory: Number(target.value), write_back: writeBack.checked,
      });
      toast('ok', `Filed ${fmt.plural(res.assigned, 'release')} into ${sub.label}`,
        `${fmt.plural(res.works_created, 'new title')}${writeBackSummary(res)}`);
      await load('unsorted', router.route().query);
    } catch (err) {
      reportError(err, `Could not file ${fmt.plural(count, 'release')}`);
    }
  };
  fileSelected.addEventListener('click', () => file({ releases: [...selected] }, selected.size));
  fileAll.addEventListener('click', async () => {
    const ok = await openDialog({
      title: `File all ${matching} matching releases?`,
      confirmLabel: 'File them',
      hint: 'Every Unsorted release the filters select, not only the rows loaded on screen.',
      build: () => () => ({}),
    });
    if (ok) {
      await file({
        filter: {
          q: filter.q, qbit: filter.qbit, tracker: filter.tracker, instance: Number(filter.instance) || 0,
        },
      }, matching);
    }
  });
  more.addEventListener('click', () => page().catch((err) => reportError(err, 'Could not load more')));
  await page();
}

function writeBackSummary(res) {
  const wb = res.write_back;
  if (!wb) {
    return res.mismatched
      ? `. ${fmt.plural(res.mismatched, 'torrent')} keep a different qBittorrent category.`
      : '.';
  }
  const set = wb.ok.reduce((n, r) => n + r.count, 0);
  const skipped = wb.ok.reduce((n, r) => n + (r.skipped || 0), 0);
  const parts = [`qBittorrent category set on ${fmt.plural(set, 'torrent')}`];
  if (skipped) parts.push(`${skipped} left alone (automatic management would move their files)`);
  if (wb.failed.length) parts.push(`failed on ${wb.failed.map((f) => f.instance_name || f.instance).join(', ')}`);
  return `; ${parts.join('; ')}.`;
}
