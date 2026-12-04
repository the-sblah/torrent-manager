// Settings → Trackers: the list of trackers, and one page per tracker at
// /settings/trackers/<slug>[/<tab>] holding everything that describes it,
// in tabs: the tracker (name, site, announce hosts), your account on its
// site, its policy, the library subcategories it takes, and uploads
// (your announce URL and its rules).
//
// The Trackers page itself only reports; every edit is made here.

import { $, el, fill, on } from './dom.js';
import * as router from './router.js';
import { api } from './api.js';
import * as fmt from './format.js';
import { openDialog, toast, reportError } from './actions.js';
import { policySummary, ratioText, siteRatio } from './trackers.js';
import { ratioChart, ratioOf } from './viz.js';
import { ENGINE_HINTS, workbench } from './site-workbench.js';

// A tracker's answer for one subcategory, with what each means for the
// library's WITH / IGNORED / WITHOUT counts.
const STATES = [
  ['unset', 'Unset', 'Not counted, unless the content is already on this tracker'],
  ['allowed', 'Allowed', 'Counted: where the content is not on this tracker, it is WITHOUT'],
  ['ignored', 'Ignored', 'Counted as IGNORED where the content is not on this tracker'],
];

// The fields PUT /trackers/{slug}/upload accepts. The rules are replaced
// as a whole, so every save sends all of them — starting from what was
// loaded, so a form that shows only some of them keeps the rest.
const TEMPLATE_FIELDS = [
  'enabled', 'title_format', 'description', 'source_flag', 'set_private',
  'min_description', 'default_category', 'upload_url', 'rules',
];

// The tabs of a tracker's page, each its own URL; the first has no suffix.
const PAGE_TABS = [
  ['tracker', 'Tracker'],
  ['account', 'Site account'],
  ['policy', 'Policy'],
  ['library', 'Library'],
  ['upload', 'Upload'],
  ['download', 'Download'],
];

// The engines a torrent can be downloaded from by id; see tm/sites/worker.py.
const DOWNLOADABLE = ['unit3d'];

let onChanged = () => {};
let trackers = [];
let instances = [];
let unattributed = [];
// What follows /settings/trackers/ — "<slug>" or "<slug>/<tab>" — or ''
// for the list.
let current = '';
// The tracker page on screen: its slug, its root node, and how to switch
// tab without fetching it again.
let shownPage = null;

const currentSlug = () => current.split('/')[0];
const currentTab = () => current.split('/')[1] || '';

/** The URL param of a tracker page's tab. */
export function pageParam(slug, tab = '') {
  return !tab || tab === PAGE_TABS[0][0] ? `trackers/${slug}` : `trackers/${slug}/${tab}`;
}

export function bind(handler) {
  onChanged = handler || (() => {});
  on($('#tracker-add'), 'click', addTracker);
}

/** The list comes from the page's shared reference data. */
export function setTrackers(list) {
  trackers = list || [];
  renderList();
}

export function setInstances(list) {
  instances = list || [];
}

export function setUnattributed(list) {
  unattributed = list || [];
  renderUnattributed();
}

/** Show the list, or one tracker's page. ``rest`` is what follows
 *  /settings/trackers/ in the URL. */
export function show(rest) {
  current = rest || '';
  $('#tracker-settings-list').hidden = current !== '';
  $('#tracker-settings-page').hidden = current === '';
  if (!current) {
    renderIdentity();
    renderFlareSolverr();
    return;
  }
  // Another tab of the tracker on screen: a switch, not a refetch.
  if (shownPage && shownPage.slug === currentSlug()
    && $('#tracker-settings-page').contains(shownPage.node)) {
    shownPage.select(currentTab());
    return;
  }
  loadPage(currentSlug(), currentTab());
}

// ── FlareSolverr ──────────────────────────────────────────────────────────

async function renderFlareSolverr() {
  const root = $('#flaresolverr');
  let current;
  try {
    ({ url: current } = await api.get('flaresolverr'));
  } catch (err) {
    fill(root, el('p', { class: 'error-text' }, `Could not load it: ${err.message}`));
    return;
  }
  const url = el('input', { type: 'url', value: current, placeholder: 'http://flaresolverr:8191',
    'aria-label': 'FlareSolverr address' });
  const status = el('p', { class: 'hint', 'aria-live': 'polite' },
    current ? '' : 'Not set: no tracker can go through it.');
  const test = async () => {
    status.textContent = 'Asking it…';
    try {
      const res = await api.post('flaresolverr/test', { url: url.value.trim() });
      status.textContent = `FlareSolverr ${res.version} answers at ${res.url}.`;
      return true;
    } catch (err) {
      status.textContent = err.message;
      return false;
    }
  };
  const form = el('form', {},
    el('label', {}, 'Address', el('div', { class: 'inline-form' }, url,
      el('button', { class: 'small', type: 'button', onClick: test }, 'Test'))),
    status,
    el('div', { class: 'card-actions' }, el('button', { class: 'primary small', type: 'submit' }, 'Save')));
  on(form, 'submit', async (e) => {
    e.preventDefault();
    // A new address is tried before it is kept.
    if (url.value.trim() && !(await test())) return;
    try {
      await api.put('flaresolverr', { url: url.value.trim() });
      toast('ok', url.value.trim() ? 'FlareSolverr saved' : 'FlareSolverr unset');
    } catch (err) {
      reportError(err, 'Could not save it');
    }
  });
  fill(root, form);
}

// ── Browser identity ──────────────────────────────────────────────────────

/** This browser's languages as an Accept-Language header: the first as
 *  is, the rest with falling weights. */
function acceptLanguage() {
  const langs = navigator.languages && navigator.languages.length
    ? navigator.languages : [navigator.language || 'en'];
  return langs.slice(0, 6)
    .map((lang, i) => (i === 0 ? lang : `${lang};q=${Math.max(0.1, 1 - i / 10).toFixed(1)}`))
    .join(',');
}

/** The fields of an identity — User-Agent with its presets, languages,
 *  extra headers — and the headers it sends, shown under them. */
function identityFields(identity, scope) {
  const ua = el('input', { type: 'text', value: identity.user_agent, placeholder: identity.default_user_agent,
    'aria-label': 'User-Agent', class: 'mono' });
  const lang = el('input', { type: 'text', value: identity.accept_language, placeholder: 'fr-FR,fr;q=0.9,en;q=0.8',
    'aria-label': 'Accept-Language', class: 'mono' });
  const extra = el('textarea', { rows: '3', class: 'mono', 'aria-label': 'Extra headers',
    placeholder: 'DNT: 1\nSec-GPC: 1' });
  extra.value = identity.extra_headers || '';
  const sent = el('div', { class: 'identity-headers' });
  const showSent = (headers) => fill(sent,
    el('p', { class: 'hint' }, `What the first request to ${scope} carries, in this order — `
      + 'then each next page adds its Referer, and a login its Origin:'),
    el('pre', { class: 'lib-text', 'aria-label': 'Headers sent' },
      headers.map(([name, value]) => `${name}: ${value}`).join('\n')));
  showSent(identity.headers || []);
  const preset = (label, value) => el('button', {
    class: 'small', type: 'button', onClick: () => { ua.value = value; },
  }, label);
  const presets = identity.presets || {};
  const nodes = [
    el('label', {}, 'User-Agent', ua),
    el('div', { class: 'inline-form identity-presets' },
      preset('Use this browser\'s', navigator.userAgent),
      presets.firefox ? preset('Firefox', presets.firefox) : null,
      presets.chrome ? preset('Chrome', presets.chrome) : null,
      preset('tm\'s own', '')),
    el('label', {}, 'Accept-Language', el('div', { class: 'inline-form' }, lang,
      el('button', { class: 'small', type: 'button', onClick: () => { lang.value = acceptLanguage(); } },
        'Use this browser\'s'))),
    el('p', { class: 'hint' }, 'Empty is tm\'s own: ', el('span', { class: 'mono' }, identity.default_user_agent),
      '. As Firefox, Chrome, Edge or Safari, tm sends the headers that browser sends when it loads '
      + 'a page, in its order — the client hints of Chrome and Edge included. This browser\'s is '
      + 'the best one to copy: it is the one that made your cookies.'),
    el('label', {}, 'Extra headers, one "Name: value" per line', extra),
    el('p', { class: 'hint' }, 'Added last, and replacing any header of the same name. Host, Cookie, '
      + 'Content-Length, Content-Type, Transfer-Encoding, Connection and Authorization are tm\'s own. '
      + 'Headers help past rules that look at them; a bot check that also looks at the connection '
      + 'itself needs FlareSolverr.'),
    sent,
  ];
  return {
    nodes,
    inputs: [ua, lang, extra],
    value: () => ({ user_agent: ua.value.trim(), accept_language: lang.value.trim(), extra_headers: extra.value }),
    show(saved) {
      ua.value = saved.user_agent || '';
      lang.value = saved.accept_language || '';
      extra.value = saved.extra_headers || '';
      showSent(saved.headers || []);
    },
  };
}

async function renderIdentity() {
  const root = $('#site-identity');
  let identity;
  try {
    identity = await api.get('site-identity');
  } catch (err) {
    fill(root, el('p', { class: 'error-text' }, `Could not load it: ${err.message}`));
    return;
  }
  const fields = identityFields(identity, 'a tracker site');
  const form = el('form', {},
    el('p', { class: 'hint' }, 'Every tracker site sees this, from its next login or reading — '
      + 'unless its Site account gives it an identity of its own.'),
    ...fields.nodes,
    el('div', { class: 'card-actions' }, el('button', { class: 'primary small', type: 'submit' }, 'Save')));
  on(form, 'submit', async (e) => {
    e.preventDefault();
    try {
      fields.show(await api.put('site-identity', fields.value()));
      toast('ok', 'Browser identity saved');
    } catch (err) {
      reportError(err, 'Could not save it');
    }
  });
  fill(root, form);
}

/** The identity this tracker's site is shown: the common one, or its own. */
function trackerIdentityCard(tracker, account) {
  const enc = encodeURIComponent(tracker.slug);
  const root = el('div', { class: 'card', id: 'tracker-identity' },
    el('h2', {}, 'Browser identity'), el('p', { class: 'hint' }, 'Loading…'));
  (async () => {
    let identity;
    try {
      identity = await api.get(`trackers/${enc}/account/identity`);
    } catch (err) {
      fill(root, el('h2', {}, 'Browser identity'),
        el('p', { class: 'error-text' }, `Could not load it: ${err.message}`));
      return;
    }
    const fields = identityFields(identity, 'this site');
    const mode = el('select', {},
      el('option', { value: 'common', selected: !identity.own }, 'The common one, from Settings → Trackers'),
      el('option', { value: 'own', selected: identity.own }, 'Its own'));
    const box = el('div', {}, ...fields.nodes);
    const sync = () => {
      const own = mode.value === 'own';
      fields.inputs.forEach((input) => { input.disabled = !own; });
      box.querySelectorAll('.identity-presets button, .inline-form button').forEach((b) => { b.disabled = !own; });
    };
    on(mode, 'change', sync);
    sync();
    const form = el('form', {},
      el('label', {}, 'This tracker presents', mode),
      account.via_flaresolverr
        ? el('p', { class: 'hint' }, 'Through FlareSolverr, its browser presents itself: this '
          + 'identity applies only to a torrent fetched directly.')
        : null,
      box,
      el('div', { class: 'card-actions' }, el('button', { class: 'primary small', type: 'submit' }, 'Save')));
    on(form, 'submit', async (e) => {
      e.preventDefault();
      try {
        const saved = await api.put(`trackers/${enc}/account/identity`,
          { own: mode.value === 'own', ...fields.value() });
        fields.show(saved);
        toast('ok', saved.own ? 'Its own identity saved' : 'It uses the common identity',
          'A saved session was dropped if the identity changed.');
      } catch (err) {
        reportError(err, 'Could not save it');
      }
    });
    fill(root, el('h2', {}, 'Browser identity'),
      el('p', { class: 'hint' }, 'How tm presents itself to this site: the identity every tracker '
        + 'shares, or one of its own — tm\'s own name, a Chrome, the browser you log in with.'),
      form);
  })();
  return root;
}

function pageHref(slug, tab = '') {
  return router.href('settings', { param: pageParam(slug, tab) });
}

// ── The list ──────────────────────────────────────────────────────────────

function renderList() {
  const tbody = $('#tracker-settings-table tbody');
  if (!trackers.length) {
    fill(tbody, el('tr', {}, el('td', { colspan: '5', class: 'empty' },
      'No trackers yet. They appear after a Prowlarr sync, or add one here.')));
    return;
  }
  fill(tbody, trackers.map((k) => el('tr', {},
    el('td', {}, el('a', { href: pageHref(k.slug), 'data-route': '' }, k.name)),
    el('td', { class: 'engine' }, engineSummary(k)),
    el('td', {}, policySummary(k.policy)),
    el('td', {}, librarySummary(k)),
    el('td', { class: 'num' }, String(k.torrents)))));
}

// Short engine names, for the list; the account form says more.
const ENGINE_NAMES = { gazelle: 'Gazelle', unit3d: 'UNIT3D', xbtit: 'XBTIT', mam: 'MAM', custom: 'Custom' };

/** The site engine, from the tracker's site account; none without one. */
function engineSummary(k) {
  if (!k.account) return el('span', { class: 'hint', title: 'No site account' }, '—');
  return el('a', { href: pageHref(k.slug, 'account'), 'data-route': '', title: 'Its site account' },
    ENGINE_NAMES[k.account.engine] || k.account.engine);
}

function librarySummary(k) {
  if (!k.allowed_subcategories && !k.ignored_subcategories) {
    return el('span', { class: 'hint' }, 'not set');
  }
  return `${k.allowed_subcategories} allowed · ${k.ignored_subcategories} ignored`;
}

function renderUnattributed() {
  const card = $('#unattributed-card');
  card.hidden = unattributed.length === 0;
  if (!unattributed.length) return;

  fill($('#unattributed-table tbody'), unattributed.map((h) => el('tr', {},
    el('td', { class: 'mono' }, h.host),
    el('td', { class: 'num' }, String(h.torrents)),
    el('td', {}, el('button', {
      class: 'small',
      disabled: !trackers.length,
      onClick: () => assignHost(h),
    }, 'Assign to tracker…')))));
}

async function assignHost(host) {
  const result = await openDialog({
    title: `Assign ${host.host}`,
    confirmLabel: 'Assign',
    hint: `${fmt.plural(host.torrents, 'torrent')} will be re-attributed.`,
    build: (body) => {
      const select = el('select', {}, trackers.map((k) => el('option', { value: k.slug }, k.name)));
      fill(body, el('label', {}, 'Tracker', select));
      return () => ({ slug: select.value });
    },
  });
  if (!result) return;

  try {
    await api.post(`trackers/${encodeURIComponent(result.slug)}/hosts`, { host: host.host });
    toast('ok', 'Host assigned', `${fmt.plural(host.torrents, 'torrent')} re-attributed.`);
    onChanged();
  } catch (err) {
    reportError(err, 'Could not assign host');
  }
}

async function addTracker() {
  const result = await openDialog({
    title: 'Add tracker',
    confirmLabel: 'Add',
    hint: 'For a private tracker Prowlarr does not index.',
    build: (body, { setEnabled }) => {
      const name = el('input', { type: 'text' });
      const site = el('input', { type: 'url', placeholder: 'https://tracker.example' });
      const hosts = el('textarea', { rows: '2', placeholder: 'announce.tracker.example' });
      fill(body,
        el('label', {}, 'Name', name),
        el('label', {}, 'Site URL', site),
        el('label', {}, 'Announce hosts (one per line)', hosts));
      name.addEventListener('input', () => setEnabled(name.value.trim() !== ''));
      setEnabled(false);
      return () => ({
        name: name.value.trim(),
        site_url: site.value.trim(),
        hosts: hosts.value.split('\n').map((h) => h.trim()).filter(Boolean),
      });
    },
  });
  if (!result) return;

  try {
    const created = await api.post('trackers', result);
    toast('ok', 'Tracker added');
    onChanged();
    router.navigate('settings', { param: `trackers/${created.slug}` });
  } catch (err) {
    reportError(err, 'Could not add tracker');
  }
}

// ── One tracker ───────────────────────────────────────────────────────────

async function loadPage(slug, tab) {
  const root = $('#tracker-settings-page');
  shownPage = null;
  fill(root, backLink(), el('p', { class: 'hint' }, 'Loading…'));
  const enc = encodeURIComponent(slug);
  let tracker;
  let upload;
  let subs;
  let history;
  let solver;
  try {
    [tracker, upload, subs, history, solver] = await Promise.all([
      api.get(`trackers/${enc}`),
      api.get(`trackers/${enc}/upload`),
      api.get(`trackers/${enc}/subcategories`),
      api.get(`trackers/${enc}/stats`, { limit: 365 }).then((r) => r.items || []),
      api.get('flaresolverr').then((r) => r.url || ''),
    ]);
  } catch (err) {
    if (currentSlug() !== slug) return;
    fill(root, backLink(), el('div', { class: 'card' }, el('p', { class: 'error-text' },
      err.status === 404 ? `No tracker “${slug}”.` : `Could not load ${slug}: ${err.message}`)));
    return;
  }
  // Moved on while this loaded: the newer page owns the container.
  if (currentSlug() !== slug) return;

  const panels = {
    tracker: [identityCard(tracker)],
    // The tracker carries its account, secrets left out; none is null.
    account: [siteAccountCard(tracker, tracker.account || null, history, solver),
      tracker.account ? trackerIdentityCard(tracker, tracker.account) : null].filter(Boolean),
    policy: [policyCard(tracker)],
    library: [subcategoriesCard(tracker, subs.items || [])],
    upload: [announceCard(tracker, upload.template), uploadCard(tracker, upload.template, upload.defaults)],
    download: [downloadCard(tracker)],
  };
  const answered = tracker.allowed_subcategories + tracker.ignored_subcategories;
  const labels = {
    account: ['Site account ', tracker.site_stats ? ratioBadge(tracker.site_stats) : null],
    library: ['Library ', answered
      ? el('span', { class: 'badge muted', title: `${tracker.allowed_subcategories} allowed, ${tracker.ignored_subcategories} ignored` },
        `${tracker.allowed_subcategories} / ${tracker.ignored_subcategories}`)
      : null],
    policy: ['Policy ', tracker.policy ? null : el('span', { class: 'badge muted' }, 'none')],
  };
  const links = {};
  const boxes = {};
  const nav = el('nav', { class: 'tabs', 'aria-label': `${tracker.name} sections` },
    PAGE_TABS.map(([key, label]) => {
      links[key] = el('a', {
        href: router.href('settings', { param: pageParam(slug, key) }),
        'data-route': '',
        'data-page-tab': key,
      }, labels[key] || label);
      return links[key];
    }));
  const body = el('div', {}, PAGE_TABS.map(([key]) => {
    boxes[key] = el('div', { 'data-page-panel': key, hidden: true }, panels[key]);
    return boxes[key];
  }));

  const select = (requested) => {
    const key = PAGE_TABS.some(([k]) => k === requested) ? requested : PAGE_TABS[0][0];
    for (const [k] of PAGE_TABS) {
      boxes[k].hidden = k !== key;
      if (k === key) links[k].setAttribute('aria-current', 'page');
      else links[k].removeAttribute('aria-current');
    }
    const label = PAGE_TABS.find(([k]) => k === key)[1];
    document.title = `${key === PAGE_TABS[0][0] ? '' : `${label} · `}${tracker.name} · Trackers · Settings · Torrent Manager`;
  };

  const node = el('div', { class: 'tracker-page' },
    backLink(),
    el('div', { class: 'lib-head' },
      el('h1', {}, tracker.name),
      el('span', { class: 'hint mono' }, tracker.slug),
      tracker.prowlarr_synced ? el('span', { class: 'badge muted' }, 'prowlarr') : null),
    nav,
    body);
  fill(root, node);
  shownPage = { slug, node, select };
  select(tab);
}

function backLink() {
  return el('div', { class: 'breadcrumb' },
    el('a', { href: router.href('settings', { param: 'trackers' }), 'data-route': '' }, '← All trackers'));
}

/** The latest ratio as a badge: red when below the required one. */
function ratioBadge(s) {
  const low = s.required_ratio && s.ratio !== null && s.ratio !== undefined && s.ratio < s.required_ratio;
  return el('span', { class: `badge ${low ? 'danger' : 'muted'}`, title: 'Ratio on the site' }, ratioText(s));
}

/** Fetch the tracker again after a change, staying on the tab shown. */
function reload() {
  if (current) loadPage(currentSlug(), currentTab());
}

// ── Name, site and hosts ──────────────────────────────────────────────────

function identityCard(tracker) {
  const enc = encodeURIComponent(tracker.slug);
  const name = el('input', { type: 'text', value: tracker.name, required: true });
  const site = el('input', { type: 'url', value: tracker.site_url || '', placeholder: 'https://tracker.example' });
  const form = el('form', { class: 'tracker-identity' },
    el('div', { class: 'field-row' },
      el('label', {}, 'Name', name),
      el('label', {}, 'Site URL', site)),
    el('div', { class: 'card-actions' }, el('button', { class: 'primary small', type: 'submit' }, 'Save')));
  on(form, 'submit', async (e) => {
    e.preventDefault();
    try {
      await api.put(`trackers/${enc}`, { name: name.value.trim(), site_url: site.value.trim() });
      toast('ok', 'Tracker saved');
      onChanged();
      reload();
    } catch (err) {
      reportError(err, 'Could not save the tracker');
    }
  });

  const host = el('input', { type: 'text', placeholder: 'announce.tracker.example', 'aria-label': 'Announce host' });
  const addHost = el('form', { class: 'inline-form' }, host,
    el('button', { class: 'small', type: 'submit' }, 'Add host'));
  on(addHost, 'submit', async (e) => {
    e.preventDefault();
    if (!host.value.trim()) return;
    try {
      await api.post(`trackers/${enc}/hosts`, { host: host.value.trim() });
      toast('ok', 'Host added', 'Torrents announcing to it are re-attributed.');
      onChanged();
      reload();
    } catch (err) {
      reportError(err, 'Could not add the host');
    }
  });

  return el('div', { class: 'card' },
    el('h2', {}, 'Tracker'),
    form,
    el('h3', {}, 'Announce hosts'),
    el('p', { class: 'hint' },
      'How torrents are attributed to this tracker. A host belongs to one tracker: adding one '
      + 'here moves it, and every torrent announcing to it follows.'),
    tracker.hosts && tracker.hosts.length
      ? el('ul', { class: 'host-list' }, tracker.hosts.map((h) => el('li', {},
        el('span', { class: 'mono' }, h),
        el('button', {
          class: 'small ghost',
          'aria-label': `Remove ${h}`,
          onClick: () => removeHost(tracker, h),
        }, 'Remove'))))
      : el('p', { class: 'hint' }, 'No hosts: no torrent is attributed to this tracker.'),
    addHost,
    el('div', { class: 'card-actions danger-zone' },
      el('button', { class: 'small danger', onClick: () => deleteTracker(tracker) }, 'Delete tracker')));
}

async function removeHost(tracker, host) {
  try {
    await api.del(`trackers/${encodeURIComponent(tracker.slug)}/hosts/${encodeURIComponent(host)}`);
    toast('ok', 'Host removed');
    onChanged();
    reload();
  } catch (err) {
    reportError(err, 'Could not remove the host');
  }
}

async function deleteTracker(tracker) {
  const ok = await openDialog({
    title: `Delete ${tracker.name}?`,
    confirmLabel: 'Delete',
    danger: true,
    build: (body) => {
      fill(body, el('p', {},
        `Its policy, upload rules and library answers go with it. The ${fmt.plural(tracker.torrents, 'torrent')} `
        + 'attributed to it stay, unattributed.'));
      return () => ({});
    },
  });
  if (!ok) return;
  try {
    await api.del(`trackers/${encodeURIComponent(tracker.slug)}`);
    toast('ok', 'Tracker deleted');
    onChanged();
    router.navigate('settings', { param: 'trackers' });
  } catch (err) {
    reportError(err, 'Could not delete the tracker');
  }
}

// ── Your account on the site ──────────────────────────────────────────────

// How each engine can be logged into, best first, and what to enter.
const ENGINES = {
  gazelle: {
    label: 'Gazelle (Orpheus, Redacted…)',
    auths: {
      api_key: ['API key', 'An API key from your profile settings on the site. The supported way: '
        + 'no password is stored, and it survives a password change.'],
      password: ['Username and password', 'tm logs in like a browser and keeps the session. '
        + 'A login that asks for a two-factor code cannot be automated: use an API key.'],
    },
  },
  unit3d: {
    label: 'UNIT3D',
    auths: {
      password: ['Username and password', 'tm logs in through the site\'s form and keeps the '
        + 'session. A login with a captcha or two-step code cannot be automated: use a cookie.'],
      cookie: ['Session cookie', 'In a browser where you are logged in, open the developer tools, '
        + 'Network tab, reload, and copy the Cookie header of the page request (or just the '
        + 'laravel_session and remember_web_… cookies). It lasts as long as that session.'],
    },
  },
  xbtit: {
    label: 'XBTIT (xbtitFM)',
    auths: {
      password: ['Username and password', 'tm logs in through the site\'s login form and keeps the '
        + 'session, then reads your figures from the home page and your control panel. A login '
        + 'with a security code cannot be automated: use a cookie.'],
      cookie: ['Session cookie', 'In a browser where you are logged in, open the developer tools, '
        + 'Network tab, reload, and copy the whole Cookie header of the page request. It lasts '
        + 'as long as that session.'],
    },
  },
  mam: {
    label: 'MyAnonamouse',
    auths: {
      cookie: ['mam_id', 'On MyAnonamouse, Preferences → Security: create a session for the IP '
        + 'this server reaches MAM from (or its ASN, if that IP changes), and paste its mam_id — '
        + 'the value alone, or mam_id=…. MAM refuses it from anywhere else. tm keeps the fresh '
        + 'mam_id each answer sets.'],
    },
  },
  custom: {
    label: 'Custom (recipe)',
    auths: {
      password: ['Username and password', 'For a tracker on no known software: build how tm logs '
        + 'in and reads it in the workbench below, trying each part as you go.'],
      cookie: ['Session cookie', 'Paste the Cookie header of a logged-in page request; the '
        + 'workbench below then reads the site with it.'],
    },
  },
};

// A built-in engine that could not find the figures: a recipe may.
const NOT_FOUND = /is this an? \S+ site|theme puts them elsewhere|no ratio bar|without your stats|did not answer JSON/i;

const SECRET_LABELS = { api_key: 'API key', password: 'Password', cookie: 'Cookie' };

function siteAccountCard(tracker, account, history, solver = '') {
  const enc = encodeURIComponent(tracker.slug);
  const engine = el('select', { 'aria-label': 'Site engine' },
    Object.entries(ENGINES).map(([key, e]) => el('option', {
      value: key, selected: account ? account.engine === key : key === 'unit3d',
    }, e.label)));
  const auth = el('select', { 'aria-label': 'How tm logs in' });
  const base = el('input', { type: 'url', value: account?.base_url || tracker.site_url || '',
    placeholder: 'https://tracker.example' });
  const username = el('input', { type: 'text', value: account?.username || '', autocomplete: 'off' });
  const secretInput = el('input', { type: 'password', autocomplete: 'new-password' });
  const enabled = el('input', { type: 'checkbox', checked: account ? account.enabled : true });
  const viaSolver = el('input', {
    type: 'checkbox',
    checked: !!account?.via_flaresolverr,
    // Unset, it cannot be chosen — unless already on, to be turned off.
    disabled: !solver && !account?.via_flaresolverr,
  });
  const authHint = el('p', { class: 'hint' });
  const secretLabel = el('span');
  const userField = el('label', {}, 'Username', username);
  // The recipe's workbench, built the first time Custom is chosen.
  const benchBox = el('div', { hidden: true });
  let bench = null;
  let hint = null;
  const formState = () => ({
    base_url: base.value.trim(),
    auth: auth.value,
    username: username.value.trim(),
    secret: secretInput.value,
    via_flaresolverr: viaSolver.checked,
  });

  const sync = () => {
    const auths = ENGINES[engine.value].auths;
    const keep = auth.value;
    fill(auth, Object.entries(auths).map(([key, [label]]) => el('option', {
      value: key,
      selected: key === (keep && auths[keep] ? keep : account?.auth),
    }, label)));
    authHint.textContent = auths[auth.value][1];
    secretLabel.textContent = SECRET_LABELS[auth.value];
    userField.hidden = auth.value !== 'password';
    // Kept while the way in is the same, whatever the engine.
    const stored = account && account.has_secret && account.auth === auth.value;
    secretInput.placeholder = stored ? 'stored — leave blank to keep' : '';
    benchBox.hidden = engine.value !== 'custom';
    if (engine.value === 'custom') {
      if (!bench) {
        bench = workbench(tracker, account?.recipe || null, formState, hint);
        fill(benchBox, el('h3', {}, 'Recipe'), bench.node);
      } else {
        bench.refresh();
      }
    }
  };
  engine.addEventListener('change', sync);
  auth.addEventListener('change', sync);
  sync();

  const status = el('div', { class: 'site-status' });
  const showStatus = (acc) => {
    fill(status,
      !acc
        ? el('p', { class: 'hint' }, 'Not set: tm does not log into this site.')
        : [
          acc.last_success_at
            ? el('p', {}, 'Last read ', el('b', {}, fmt.ago(acc.last_success_at)), '.')
            : el('p', { class: 'hint' }, 'Not read yet.'),
          acc.undecryptable
            ? el('p', { class: 'error-text' }, 'The stored credential cannot be decrypted: enter it again.')
            : null,
          acc.last_error
            ? el('p', { class: 'error-text', role: 'status' }, `Last attempt failed: ${acc.last_error}`)
            : null,
          acc.last_error && acc.engine !== 'custom' && NOT_FOUND.test(acc.last_error)
            ? el('p', {}, el('button', {
              class: 'small', type: 'button',
              onClick: () => {
                // The recipe starts where that engine looked.
                hint = ENGINE_HINTS[acc.engine] || null;
                engine.value = 'custom';
                sync();
                benchBox.scrollIntoView({ block: 'start' });
              },
            }, 'Build a recipe from this site'))
            : null,
        ]);
  };
  showStatus(account);

  const refresh = el('button', { class: 'small', type: 'button', disabled: !account }, 'Refresh now');
  refresh.addEventListener('click', async () => {
    refresh.disabled = true;
    refresh.textContent = 'Reading…';
    try {
      await api.post(`trackers/${enc}/account/refresh`);
      toast('ok', `${tracker.name} read`);
      onChanged();
    } catch (err) {
      reportError(err, `Could not read ${tracker.name}`);
    } finally {
      reload();
    }
  });

  const form = el('form', {},
    el('div', { class: 'field-row' },
      el('label', {}, 'Engine', engine),
      el('label', {}, 'Site', base)),
    el('div', { class: 'field-row' },
      el('label', {}, 'Log in with', auth),
      userField),
    authHint,
    el('label', {}, secretLabel, secretInput),
    el('label', { class: 'checkbox' }, enabled, el('span', {}, 'Read my stats once a day')),
    el('label', { class: 'checkbox' }, viaSolver,
      el('span', {}, 'Go through FlareSolverr — for a site behind a bot check (Cloudflare)')),
    benchBox,
    solver
      ? null
      : el('p', { class: 'hint' }, 'Set FlareSolverr\'s address in ',
        el('a', { href: router.href('settings', { param: 'trackers' }), 'data-route': '' }, 'Settings → Trackers'),
        ' to use it.'),
    el('div', { class: 'card-actions' },
      el('button', { class: 'primary small', type: 'submit' }, 'Save'),
      refresh,
      account
        ? el('button', { class: 'small ghost', type: 'button', onClick: remove }, 'Forget the account')
        : null));
  on(form, 'submit', async (e) => {
    e.preventDefault();
    try {
      await api.put(`trackers/${enc}/account`, {
        engine: engine.value,
        base_url: base.value.trim(),
        auth: auth.value,
        username: auth.value === 'password' ? username.value.trim() : '',
        secret: secretInput.value,
        enabled: enabled.checked,
        via_flaresolverr: viaSolver.checked,
        recipe: engine.value === 'custom' && bench ? bench.recipe() : null,
      });
      toast('ok', 'Account saved', 'Use Refresh now to check it.');
      onChanged();
      reload();
    } catch (err) {
      reportError(err, 'Could not save the account');
    }
  });

  async function remove() {
    try {
      await api.del(`trackers/${enc}/account`);
      toast('ok', 'Account forgotten', 'Its readings are kept.');
      onChanged();
      reload();
    } catch (err) {
      reportError(err, 'Could not forget it');
    }
  }

  return el('div', { class: 'card', id: 'site-account' },
    el('h2', {}, 'Site account ', account ? siteRatio({ ...tracker, account }) : null),
    el('p', { class: 'hint' },
      'Your account on the tracker\'s website, so tm can read your ratio, buffer, bonus points '
      + 'and seeding counts there, once a day. The key, password or cookie is encrypted at rest '
      + 'and never sent back to this page.'),
    status,
    history.length
      ? el('div', { class: 'site-history' },
        el('h3', {}, 'Ratio over time'),
        ratioChart(history.slice().reverse().map((s) => ({
          t: s.at, value: ratioOf(s), required: s.required_ratio,
        })), { timeLabel: fmt.day, name: `${tracker.name} ratio` }),
        el('h3', {}, 'Latest readings'),
        statsTable(history.slice(0, 10)))
      : null,
    el('h3', {}, 'Record a reading by hand'),
    estimateLine(tracker.ratio_estimate),
    manualReadingForm(tracker, reload),
    el('h3', {}, 'Account'),
    form);
}

const GIB = 1024 ** 3;

function estimateLine(e) {
  if (!e) {
    return el('p', { class: 'hint' },
      'Give uploaded and downloaded, not only the ratio, and tm estimates the ratio from then on '
      + 'with the traffic it sees on this tracker\'s torrents.');
  }
  return el('p', {},
    'Estimated now: ', el('b', {}, e.ratio === null ? '—' : `≈${e.ratio.toFixed(2)}`),
    ` — your reading of ${fmt.ago(e.base_at)}, plus ${fmt.bytes(e.gained_uploaded)} uploaded and `
    + `${fmt.bytes(e.gained_downloaded)} downloaded seen since. Freeleech, bonuses and torrents `
    + 'outside qBittorrent make it drift: add a new reading now and then.');
}

// For a site tm cannot read: the figures from its profile page, typed in.
function manualReadingForm(tracker, reload) {
  const today = new Date();
  const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  const day = el('input', { type: 'date', value: iso(today), max: iso(today), required: true });
  const ratio = el('input', { type: 'number', step: '0.001', min: '0' });
  const uploaded = el('input', { type: 'number', step: '0.01', min: '0' });
  const downloaded = el('input', { type: 'number', step: '0.01', min: '0' });
  const required = el('input', { type: 'number', step: '0.01', min: '0' });
  const gib = (v) => (v === '' ? null : Math.round(Number(v) * GIB));

  const form = el('form', {},
    el('div', { class: 'field-row' },
      el('label', {}, 'Date', day),
      el('label', {}, 'Ratio', ratio),
      el('label', {}, 'Required ratio', required)),
    el('div', { class: 'field-row' },
      el('label', {}, 'Uploaded (GiB)', uploaded),
      el('label', {}, 'Downloaded (GiB)', downloaded)),
    el('p', { class: 'hint' },
      'Leave the ratio blank to compute it from uploaded and downloaded.'),
    el('div', { class: 'card-actions' },
      el('button', { class: 'primary small', type: 'submit' }, 'Add reading')));
  on(form, 'submit', async (e) => {
    e.preventDefault();
    const [y, m, d] = day.value.split('-').map(Number);
    const picked = new Date(y, m - 1, d, 12);
    const at = iso(picked) === iso(new Date()) ? 0 : Math.floor(picked.getTime() / 1000);
    try {
      await api.post(`trackers/${encodeURIComponent(tracker.slug)}/stats`, {
        at,
        ratio: numOrNull(ratio.value),
        uploaded: gib(uploaded.value),
        downloaded: gib(downloaded.value),
        required_ratio: numOrNull(required.value),
      });
      toast('ok', 'Reading added');
      onChanged();
      reload();
    } catch (err) {
      reportError(err, 'Could not add the reading');
    }
  });
  return form;
}

function statsTable(history) {
  const size = (v) => (v === null || v === undefined ? '—' : fmt.bytes(v));
  const num = (v, digits = 0) => (v === null || v === undefined ? '—'
    : Number(v).toLocaleString(undefined, { maximumFractionDigits: digits }));
  return el('div', { class: 'table-scroll' }, el('table', { class: 'grid site-stats' },
    el('thead', {}, el('tr', {},
      el('th', {}, 'Read'), el('th', { class: 'num' }, 'Ratio'), el('th', { class: 'num' }, 'Required'),
      el('th', { class: 'num' }, 'Uploaded'), el('th', { class: 'num' }, 'Downloaded'),
      el('th', { class: 'num' }, 'Buffer'), el('th', { class: 'num' }, 'Bonus'),
      el('th', { class: 'num' }, 'Seeding'), el('th', { class: 'num' }, 'Leeching'),
      el('th', { class: 'num', title: 'Hit-and-run warnings' }, 'H&R'))),
    el('tbody', {}, history.map((s) => el('tr', {},
      el('td', { title: fmt.datetime(s.at) }, fmt.ago(s.at),
        s.manual ? el('span', { class: 'badge muted' }, 'by hand') : null),
      el('td', { class: 'num' }, ratioText(s)),
      el('td', { class: 'num' }, s.required_ratio ? String(s.required_ratio) : '—'),
      el('td', { class: 'num' }, size(s.uploaded)),
      el('td', { class: 'num' }, size(s.downloaded)),
      el('td', { class: 'num' }, size(s.buffer)),
      el('td', { class: 'num' }, num(s.bonus)),
      el('td', { class: 'num' }, num(s.seeding)),
      el('td', { class: 'num' }, num(s.leeching)),
      el('td', { class: 'num' }, num(s.hit_and_runs)))))));
}

// ── Downloading from the site ─────────────────────────────────────────────

// The instance and category last used for a tracker, remembered in this
// browser only: a convenience, not a setting.
function remembered(slug) {
  try {
    return JSON.parse(localStorage.getItem(`tm-download-${slug}`) || '{}');
  } catch {
    return {};
  }
}

function remember(slug, value) {
  try {
    localStorage.setItem(`tm-download-${slug}`, JSON.stringify(value));
  } catch {
    // Private windows and blocked storage: nothing to remember.
  }
}

function downloadCard(tracker) {
  const card = el('div', { class: 'card', id: 'site-download' }, el('h2', {}, 'Download'));
  const account = tracker.account;
  if (!account) {
    card.append(el('p', { class: 'hint' }, 'tm downloads with your account on the site: set it up in ',
      el('a', { href: pageHref(tracker.slug, 'account'), 'data-route': '' }, 'Site account'), ' first.'));
    return card;
  }
  if (account.via_flaresolverr) {
    card.append(el('p', { class: 'hint' },
      'This tracker goes through FlareSolverr, which fetches pages, not files: a .torrent cannot '
      + 'come through it.'));
    return card;
  }
  if (!DOWNLOADABLE.includes(account.engine)) {
    card.append(el('p', { class: 'hint' },
      `Downloading from ${ENGINES[account.engine]?.label || account.engine} sites is not supported yet: UNIT3D only.`));
    return card;
  }
  const enc = encodeURIComponent(tracker.slug);
  const input = el('input', { type: 'text', placeholder: `123, or ${account.base_url}/torrents/123`,
    'aria-label': 'Torrent id or address', autocomplete: 'off' });
  const result = el('div', { class: 'download-result' });
  const lookup = el('form', { class: 'inline-form' }, input,
    el('button', { class: 'primary small', type: 'submit' }, 'Look up'));
  on(lookup, 'submit', async (e) => {
    e.preventDefault();
    if (!input.value.trim()) return;
    fill(result, el('p', { class: 'hint' }, 'Downloading the .torrent…'));
    try {
      const found = await api.post(`trackers/${enc}/download/lookup`, { torrent: input.value.trim() });
      fill(result, preview(tracker, found, () => { fill(result); input.value = ''; input.focus(); }));
    } catch (err) {
      fill(result, el('p', { class: 'error-text', role: 'status' }, err.message));
    }
  });
  card.append(
    el('p', { class: 'hint' },
      'A torrent\'s id is the number in its address on the site: ',
      el('span', { class: 'mono' }, `${account.base_url}/torrents/`, el('b', {}, 'id')),
      '. tm downloads it with your account and adds it to an instance.'),
    lookup,
    result);
  return card;
}

function preview(tracker, found, done) {
  const enc = encodeURIComponent(tracker.slug);
  const last = remembered(tracker.slug);
  const instance = el('select', { 'aria-label': 'Instance' },
    instances.map((i) => el('option', { value: String(i.id), selected: i.id === last.instance }, i.name)));
  const category = el('select', { 'aria-label': 'Category' });
  const tags = el('input', { type: 'text', placeholder: 'comma separated', 'aria-label': 'Tags' });
  const paused = el('input', { type: 'checkbox' });

  const loadCategories = async () => {
    fill(category, el('option', { value: '' }, '(no category)'));
    try {
      const prefs = await api.get(`instances/${instance.value}/preferences`);
      for (const name of Object.keys(prefs.categories || {}).sort()) {
        category.append(el('option', { value: name, selected: name === last.category }, name));
      }
    } catch (err) {
      reportError(err, 'Could not read the instance\'s categories');
    }
  };
  instance.addEventListener('change', loadCategories);
  if (instances.length) loadCategories();

  const held = found.held || [];
  const add = el('form', {},
    el('div', { class: 'field-row' },
      el('label', {}, 'Instance', instance),
      el('label', {}, 'Category', category)),
    el('label', {}, 'Tags', tags),
    el('label', { class: 'checkbox' }, paused, el('span', {}, 'Add it stopped')),
    el('div', { class: 'card-actions' },
      el('button', { class: 'primary small', type: 'submit', disabled: !instances.length }, 'Add'),
      el('button', { class: 'small ghost', type: 'button', onClick: done }, 'Cancel')));
  on(add, 'submit', async (e) => {
    e.preventDefault();
    remember(tracker.slug, { instance: Number(instance.value), category: category.value });
    try {
      const res = await api.post(`trackers/${enc}/download`, {
        token: found.token,
        instance: Number(instance.value),
        category: category.value,
        tags: tags.value.split(',').map((t) => t.trim()).filter(Boolean),
        paused: paused.checked,
      });
      const where = instance.options[instance.selectedIndex]?.text || 'the instance';
      if (res.added?.length) toast('ok', `Added to ${where}`, found.name);
      else if (res.duplicates?.length) toast('warn', `Already on ${where}`, found.name);
      else toast('error', 'Not added', (res.failed || []).map((f) => f.error).join('; '));
      done();
    } catch (err) {
      reportError(err, 'Could not add it');
    }
  });

  return el('div', { class: 'download-preview' },
    el('h3', {}, found.name),
    el('p', { class: 'hint' },
      `${fmt.bytes(found.size)} · ${fmt.plural(found.files, 'file')} · #${found.torrent_id}`,
      found.private ? '' : ' · not private',
      el('br'), el('span', { class: 'mono' }, found.infohash)),
    held.length
      ? el('p', { class: 'badge warn' }, `Already on ${held.map((h) => h.name).join(', ')}`)
      : null,
    instances.length ? null : el('p', { class: 'error-text' }, 'No qBittorrent instance to add it to.'),
    add);
}

// ── Announce URL ──────────────────────────────────────────────────────────

function templateBody(template, changes) {
  const body = {};
  for (const key of TEMPLATE_FIELDS) {
    if (template[key] !== undefined) body[key] = template[key];
  }
  // Blank keeps the stored announce URL.
  return { ...body, announce_url: '', ...changes };
}

function announceCard(tracker, template) {
  const enc = encodeURIComponent(tracker.slug);
  const url = el('input', {
    type: 'password',
    autocomplete: 'off',
    placeholder: template.announce_set ? 'stored — type a new one to replace it' : 'https://tracker.example/PASSKEY/announce',
    'aria-label': 'Announce URL',
  });
  const form = el('form', {},
    el('label', {}, 'Your announce URL', url),
    el('div', { class: 'card-actions' },
      el('button', { class: 'primary small', type: 'submit' }, 'Save'),
      template.announce_set
        ? el('button', { class: 'small ghost', type: 'button', onClick: clear }, 'Clear stored URL')
        : null));
  on(form, 'submit', async (e) => {
    e.preventDefault();
    if (!url.value.trim()) return;
    try {
      await api.put(`trackers/${enc}/upload`, templateBody(template, { announce_url: url.value.trim() }));
      toast('ok', 'Announce URL saved');
      reload();
    } catch (err) {
      reportError(err, 'Could not save the announce URL');
    }
  });

  async function clear() {
    try {
      await api.del(`trackers/${enc}/upload/announce`);
      toast('ok', 'Announce URL cleared');
      reload();
    } catch (err) {
      reportError(err, 'Could not clear it');
    }
  }

  return el('div', { class: 'card' },
    el('h2', {}, 'Announce URL ',
      template.announce_set
        ? el('span', { class: 'badge ok' }, 'stored')
        : el('span', { class: 'badge muted' }, 'none')),
    template.undecryptable
      ? el('p', { class: 'error-text' }, 'The stored URL cannot be decrypted — enter it again.')
      : null,
    el('p', { class: 'hint' },
      'Written into the torrents prepared for this tracker. Optional: most trackers write their '
      + 'own in on upload. It carries your passkey, so it is encrypted at rest and never sent '
      + 'back to this page.'),
    form);
}

// ── Policy ────────────────────────────────────────────────────────────────

function policyCard(tracker) {
  const p = tracker.policy || {};
  const ratio = el('input', { type: 'number', step: '0.01', min: '0', value: p.min_ratio ?? '' });
  const seedHours = el('input', {
    type: 'number', min: '0', step: '1',
    value: p.min_seed_time ? String(Math.round(p.min_seed_time / 3600)) : '',
  });
  const hnrDays = el('input', {
    type: 'number', min: '0', step: '1',
    value: p.hnr_window ? String(Math.round(p.hnr_window / 86400)) : '',
  });
  const target = el('input', { type: 'number', step: '0.01', min: '0', value: p.target_ratio ?? '' });
  const both = el('input', { type: 'checkbox', checked: !!p.require_both });
  const notes = el('textarea', { rows: '3', placeholder: "the tracker's own wording, and a link" });
  notes.value = p.notes || '';

  const form = el('form', {},
    el('div', { class: 'field-row' },
      el('label', {}, 'Minimum ratio', ratio),
      el('label', {}, 'Minimum seed time (hours)', seedHours)),
    el('div', { class: 'field-row' },
      el('label', {}, 'Hit-and-run window (days)', hnrDays),
      el('label', {}, 'Target ratio (reporting only)', target)),
    el('label', { class: 'checkbox' }, both,
      el('span', {}, 'This tracker requires BOTH ratio and seed time')),
    el('label', {}, 'Notes', notes),
    el('p', { class: 'hint' },
      'Leave a field blank for "no obligation tracked". Guessing wrong is worse than not guessing. '
      + 'Most trackers mean "ratio OR seed time", which is the default.'),
    el('div', { class: 'card-actions' }, el('button', { class: 'primary small', type: 'submit' }, 'Save policy')));
  on(form, 'submit', async (e) => {
    e.preventDefault();
    try {
      await api.put(`trackers/${encodeURIComponent(tracker.slug)}/policy`, {
        min_ratio: numOrNull(ratio.value),
        min_seed_time: seedHours.value ? Math.round(Number(seedHours.value) * 3600) : null,
        hnr_window: hnrDays.value ? Math.round(Number(hnrDays.value) * 86400) : null,
        target_ratio: numOrNull(target.value),
        max_active: null,
        require_both: both.checked,
        notes: notes.value,
      });
      toast('ok', 'Policy saved', 'Risk states are being recomputed.');
      onChanged();
    } catch (err) {
      reportError(err, 'Could not save policy');
    }
  });

  return el('div', { class: 'card' },
    el('h2', {}, 'Policy'),
    el('p', { class: 'hint' }, 'Currently: ', policySummary(tracker.policy)),
    form);
}

function numOrNull(v) {
  if (v === '' || v === null || v === undefined) return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

// ── Library subcategories ─────────────────────────────────────────────────

function subcategoriesCard(tracker, subs) {
  const enc = encodeURIComponent(tracker.slug);
  const summary = el('p', { class: 'hint', 'aria-live': 'polite' });
  // Subcategory id → its radios, so a save can put every row right.
  const radios = new Map();

  const showSummary = () => {
    const n = { unset: 0, allowed: 0, ignored: 0 };
    for (const s of subs) n[s.state] = (n[s.state] || 0) + 1;
    summary.textContent = `${n.allowed} allowed · ${n.ignored} ignored · ${n.unset} unset`;
  };

  const apply = (updated) => {
    subs = updated;
    for (const s of subs) {
      for (const radio of radios.get(s.id) || []) radio.checked = radio.value === s.state;
    }
    showSummary();
  };

  const save = async (states) => {
    try {
      const res = await api.put(`trackers/${enc}/subcategories`, { states });
      apply(res.items || []);
      onChanged();
    } catch (err) {
      // Put the radios back to what the server holds.
      apply(subs);
      reportError(err, 'Could not save');
    }
  };

  const groups = new Map();
  for (const s of subs) {
    if (!groups.has(s.category)) groups.set(s.category, []);
    groups.get(s.category).push(s);
  }

  const sections = [...groups.entries()].map(([category, children]) => el('section', { class: 'ts-group' },
    el('div', { class: 'ts-group-head' },
      el('h3', {}, category),
      el('span', { class: 'ts-bulk' },
        el('span', { class: 'hint' }, 'All:'),
        STATES.map(([value, label]) => el('button', {
          class: 'small ghost',
          type: 'button',
          title: `Set every subcategory of ${category} to ${label.toLowerCase()}`,
          onClick: () => save(Object.fromEntries(children.map((c) => [c.id, value]))),
        }, label)))),
    el('div', { class: 'ts-rows' }, children.map((s) => {
      const inputs = STATES.map(([value]) => el('input', {
        type: 'radio',
        name: `ts-${s.id}`,
        value,
        checked: s.state === value,
      }));
      radios.set(s.id, inputs);
      const group = el('div', { class: 'segmented', role: 'radiogroup', 'aria-label': `${category} / ${s.name}` },
        STATES.map(([value, label, title], i) => el('label', { title, 'data-value': value },
          inputs[i], el('span', {}, label))));
      on(group, 'change', (e) => save({ [s.id]: e.target.value }));
      return el('div', { class: 'ts-row', 'data-path': s.path },
        el('span', {}, s.name, ' ', el('span', { class: 'hint mono' }, s.kind)),
        group);
    }))));

  showSummary();
  return el('div', { class: 'card', id: 'tracker-subcategories' },
    el('h2', {}, 'Library subcategories'),
    el('p', { class: 'hint' },
      'What this tracker takes, for the library\'s WITH / IGNORED / WITHOUT counts. '
      + 'Allowed: where content is not on this tracker, it counts as without it — somewhere to '
      + 'upload. Ignored: it counts as ignored. Unset: not counted at all, unless the content is '
      + 'already there. A title can override this, from its own page.'),
    summary,
    subs.length
      ? sections
      : el('p', { class: 'hint' }, 'No subcategories yet: add some in ',
        el('a', { href: router.href('settings', { param: 'library' }), 'data-route': '' }, 'Library categories'), '.'));
}

// ── Upload rules ──────────────────────────────────────────────────────────

function uploadCard(tracker, template, defaults) {
  const enabled = el('input', { type: 'checkbox', checked: template.enabled });
  const sourceFlag = el('input', { type: 'text', value: template.source_flag || '', placeholder: 'e.g. EXAMPLE' });
  const setPrivate = el('input', { type: 'checkbox', checked: template.set_private });
  const uploadURL = el('input', { type: 'url', value: template.upload_url || '' });
  const minDescription = el('input', { type: 'number', min: '0', value: String(template.min_description || 0) });
  const titleFormat = el('textarea', { rows: '2', placeholder: defaults.title_format });
  titleFormat.value = template.title_format || '';
  const description = el('textarea', { rows: '10', placeholder: 'leave blank for the built-in default' });
  description.value = template.description || '';
  const rules = el('textarea', { rows: '3',
    placeholder: "the tracker's own wording, so it is in front of you at upload time" });
  rules.value = template.rules || '';

  const form = el('form', {},
    el('label', { class: 'checkbox' }, enabled, el('span', {}, 'Offer uploads to this tracker')),
    el('div', { class: 'field-row' },
      el('label', {}, 'Source flag', sourceFlag),
      el('label', {}, 'Minimum description length', minDescription)),
    el('p', { class: 'hint' },
      'The source flag goes inside the torrent, so setting it changes the infohash — '
      + 'which is exactly what trackers that require a unique hash want.'),
    el('label', { class: 'checkbox' }, setPrivate, el('span', {}, 'Mark the torrent private')),
    el('label', {}, 'Upload form URL', uploadURL),
    el('label', {}, 'Title template', titleFormat),
    el('label', {}, 'Description template (BBCode)', description),
    el('p', { class: 'hint' },
      'Jinja syntax. Variables: ',
      el('code', {}, '{{ name }} {{ title }} {{ size_human }} {{ file_count }} {{ more_files }} '
        + '{{ mediainfo }} {{ nfo }} {{ screenshots }} {{ notes }} {{ category }} '
        + '{{ tracker.name }} {{ source }} {{ private }} {{ piece_length }}'),
      ', and ', el('code', {}, '{% for f in files %}{{ f.name }} {{ f.size_human }}{% endfor %}'),
      '. Filters: ', el('code', {}, 'bytes upper lower trim'), ', and Jinja\'s own such as ',
      el('code', {}, 'join'), '.'),
    el('label', {}, 'Tracker rules, for your own reference', rules),
    el('div', { class: 'card-actions' }, el('button', { class: 'primary small', type: 'submit' }, 'Save rules')));
  on(form, 'submit', async (e) => {
    e.preventDefault();
    try {
      await api.put(`trackers/${encodeURIComponent(tracker.slug)}/upload`, templateBody(template, {
        enabled: enabled.checked,
        source_flag: sourceFlag.value.trim(),
        set_private: setPrivate.checked,
        upload_url: uploadURL.value.trim(),
        min_description: Number(minDescription.value) || 0,
        title_format: titleFormat.value,
        description: description.value,
        rules: rules.value,
      }));
      toast('ok', 'Upload rules saved');
      reload();
    } catch (err) {
      reportError(err, 'Could not save the rules');
    }
  });

  return el('div', { class: 'card' },
    el('h2', {}, 'Upload rules'),
    el('p', { class: 'hint' }, 'These describe the tracker, not an account on it.'),
    form);
}
