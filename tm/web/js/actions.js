// Action dispatch and its dialogs. Destructive actions name their blast
// radius before they run, and every action reports what happened —
// including the half that did not.

import { $, el, fill } from './dom.js';
import { api, ApiError } from './api.js';
import { store } from './store.js';
import * as fmt from './format.js';

let instancesRef = [];

/** Keep the instance list available to dialogs that need to name one. */
export function setInstances(list) { instancesRef = list; }

/** Show a toast. Kind is ok, warn or error. */
export function toast(kind, title, body, items) {
  const node = el('div', { class: `toast ${kind}` },
    el('b', {}, title),
    body ? el('span', {}, body) : null,
    items && items.length
      ? el('ul', {}, items.map((line) => el('li', {}, line)))
      : null);
  $('#toasts').appendChild(node);
  $('#announcer').textContent = `${title}. ${body || ''}`;
  setTimeout(() => node.remove(), kind === 'error' ? 12000 : 6000);
}

/** Report an API error in a toast, using the server's own message. */
export function reportError(err, context) {
  const message = err instanceof ApiError ? err.message : String(err);
  toast('error', context || 'Request failed', message);
}

// ── Dialog plumbing ───────────────────────────────────────────────────────

/** Open the shared dialog. build(body) fills it; returns a promise that
    resolves with the result of confirm(), or null on cancel. */
export function openDialog({ title, build, confirmLabel = 'Confirm', danger = false, hint = '' }) {
  const dialog = $('#dialog');
  const body = $('#dialog-body');
  $('#dialog-title').textContent = title;
  $('#dialog-hint').textContent = hint;
  fill(body);

  const confirmBtn = $('#dialog-confirm');
  confirmBtn.textContent = confirmLabel;
  confirmBtn.className = danger ? 'danger' : 'primary';
  // The button is shared: a dialog that disabled it until something was
  // picked, then was cancelled, must not leave the next one disabled.
  confirmBtn.disabled = false;

  const collect = build(body, { setEnabled: (ok) => { confirmBtn.disabled = !ok; } });

  return new Promise((resolve) => {
    const finish = (value) => {
      confirmBtn.removeEventListener('click', onConfirm);
      $('#dialog-cancel').removeEventListener('click', onCancel);
      dialog.removeEventListener('close', onCancel);
      dialog.close();
      resolve(value);
    };
    const onConfirm = () => {
      const value = collect ? collect() : {};
      if (value === null || value === undefined) return; // invalid; stay open
      finish(value);
    };
    const onCancel = () => finish(null);

    confirmBtn.addEventListener('click', onConfirm);
    $('#dialog-cancel').addEventListener('click', onCancel);
    dialog.addEventListener('close', onCancel, { once: true });
    dialog.showModal();
  });
}

// ── Running actions ───────────────────────────────────────────────────────

const NEEDS_PARAMS = new Set(['set_category', 'add_tags', 'remove_tags', 'set_location',
  'set_limits', 'delete', 'cross_seed', 'force_start', 'set_auto_tmm', 'remove_public_trackers']);

/** The field that shows an action was carried out, where there is one. */
const SHOWN_BY = {
  start: 'state', stop: 'state', force_start: 'state', recheck: 'state',
  set_category: 'category', add_tags: 'tags', remove_tags: 'tags',
  set_location: 'save_path',
};

/** Run an action over the current selection. */
export async function run(action, targets) {
  if (!targets || !targets.length) {
    toast('warn', 'Nothing selected', 'Select at least one torrent first.');
    return;
  }

  let params = {};
  if (NEEDS_PARAMS.has(action)) {
    params = await collectParams(action, targets);
    if (params === null) return; // cancelled
  }

  const keys = targets.map((t) => `${t.instance}:${t.hash}`);
  store.markPending(keys, SHOWN_BY[action]);

  try {
    const res = await api.post('torrents/actions', { action, targets, params });
    reportResult(action, res, targets.length);
  } catch (err) {
    for (const key of keys) store.clearPending(key);
    reportError(err, `${label(action)} failed`);
  }
}

/** Add torrents, from files, magnets or a Prowlarr release. */
export async function add({ release, defaults } = {}) {
  const result = await openDialog({
    title: release ? `Grab: ${release.title}` : 'Add torrents',
    confirmLabel: 'Add',
    build: (body) => buildAddForm(body, release, defaults),
  });
  if (!result) return;

  const form = new FormData();
  form.set('instance', String(result.instance));
  if (result.category) form.set('category', result.category);
  if (result.tags) form.set('tags', result.tags);
  if (result.savePath) form.set('save_path', result.savePath);
  // Always said: left out, the instance's own "do not start" preference
  // decides, and an unchecked box would still add it stopped.
  form.set('paused', result.paused ? 'true' : 'false');
  if (result.skipChecking) form.set('skip_checking', 'true');
  for (const file of result.files || []) form.append('file', file, file.name);
  for (const magnet of result.magnets || []) form.append('magnet', magnet);
  if (release) form.append('release_guid', release.guid);

  try {
    const res = await api.upload('torrents', form);
    const lines = [];
    if (res.added && res.added.length) lines.push(`${fmt.plural(res.added.length, 'torrent')} added`);
    for (const dup of res.duplicates || []) {
      lines.push(`already present: ${dup.name || dup.hash}`);
    }
    for (const fail of res.failed || []) {
      lines.push(`failed: ${fail.name || fail.source} — ${fail.error}`);
    }
    const kind = (res.failed && res.failed.length) ? 'warn' : 'ok';
    toast(kind, 'Add complete', '', lines);
    await store.refetch();
  } catch (err) {
    reportError(err, 'Add failed');
  }
}

function reportResult(action, res, requested) {
  const okCount = (res.ok || []).reduce((n, r) => n + r.count, 0);
  const lines = [];
  for (const failure of res.failed || []) {
    lines.push(`${failure.instance_name || `instance ${failure.instance}`}: ${failure.error}`);
  }
  if (lines.length && okCount) {
    toast('warn', `${label(action)} partly applied`,
      `${okCount} of ${requested} succeeded.`, lines);
  } else if (lines.length) {
    toast('error', `${label(action)} failed`, '', lines);
  } else {
    toast('ok', `${label(action)} accepted`,
      `${fmt.plural(okCount, 'torrent')} — the table updates when the instance confirms.`);
  }
}

function label(action) {
  return {
    start: 'Start', stop: 'Stop', recheck: 'Recheck', reannounce: 'Reannounce',
    set_category: 'Set category', add_tags: 'Add tags', remove_tags: 'Remove tags',
    set_location: 'Move', set_limits: 'Set limits', delete: 'Delete',
    cross_seed: 'Cross-seed', force_start: 'Force start', set_auto_tmm: 'Auto management',
    remove_public_trackers: 'Remove public trackers',
  }[action] || action;
}

// ── Per-action parameter dialogs ──────────────────────────────────────────

async function collectParams(action, targets) {
  if (action === 'delete') return collectDelete(targets);
  if (action === 'set_location') return collectMove(targets);
  if (action === 'cross_seed') return collectCrossSeed(targets);
  if (action === 'remove_public_trackers') {
    return openDialog({
      title: `Remove public trackers from ${fmt.plural(targets.length, 'torrent')}`,
      confirmLabel: 'Remove',
      build: (body) => {
        fill(body, el('p', {},
          'Announce URLs that belong to none of your trackers are removed from qBittorrent. '
          + 'Your trackers, DHT and PeX are left as they are. Torrents with nothing to remove are skipped.'));
        return () => ({});
      },
    });
  }

  if (action === 'set_category') {
    return openDialog({
      title: `Set category on ${fmt.plural(targets.length, 'torrent')}`,
      build: (body) => {
        const input = el('input', { type: 'text', id: 'dlg-category', placeholder: 'leave blank to clear' });
        fill(body, el('label', {}, 'Category', input));
        return () => ({ category: input.value.trim() });
      },
    });
  }
  if (action === 'add_tags' || action === 'remove_tags') {
    return openDialog({
      title: `${label(action)} on ${fmt.plural(targets.length, 'torrent')}`,
      build: (body, { setEnabled }) => {
        const input = el('input', { type: 'text', placeholder: 'comma separated' });
        input.addEventListener('input', () => setEnabled(input.value.trim() !== ''));
        fill(body, el('label', {}, 'Tags', input));
        setEnabled(false);
        return () => {
          const tags = input.value.split(',').map((t) => t.trim()).filter(Boolean);
          return tags.length ? { tags } : null;
        };
      },
    });
  }
  if (action === 'force_start' || action === 'set_auto_tmm') {
    return openDialog({
      title: label(action),
      build: (body) => {
        const select = el('select', {}, el('option', { value: 'true' }, 'Enable'),
          el('option', { value: 'false' }, 'Disable'));
        fill(body, el('label', {}, label(action), select));
        return () => ({ enabled: select.value === 'true' });
      },
    });
  }
  return {};
}

async function collectDelete(targets) {
  const pf = await preflight(targets);
  return openDialog({
    title: `Delete ${fmt.plural(targets.length, 'torrent')}?`,
    confirmLabel: 'Delete',
    danger: true,
    build: (body, { setEnabled }) => {
      const withData = el('input', { type: 'checkbox' });
      const confirmed = el('input', { type: 'checkbox' });

      fill(body,
        blastRadius(pf),
        obligations(pf),
        el('label', { class: 'checkbox' }, withData,
          el('span', {}, 'Also delete the downloaded files from disk')),
        el('div', { class: 'destructive-confirm' },
          el('label', { class: 'checkbox' }, confirmed,
            el('span', {}, 'I understand this cannot be undone'))));

      const sync = () => setEnabled(confirmed.checked);
      confirmed.addEventListener('change', sync);
      sync();

      return () => (confirmed.checked
        ? { delete_files: withData.checked, confirm: true }
        : null);
    },
  });
}

async function collectMove(targets) {
  const pf = await preflight(targets);
  return openDialog({
    title: `Move ${fmt.plural(targets.length, 'torrent')}`,
    confirmLabel: 'Move data',
    danger: true,
    hint: 'The instance moves the files; this can take a while.',
    build: (body, { setEnabled }) => {
      const path = el('input', { type: 'text', placeholder: '/data/archive' });
      const confirmed = el('input', { type: 'checkbox' });
      fill(body,
        blastRadius(pf),
        el('label', {}, 'New save path', path),
        el('div', { class: 'destructive-confirm' },
          el('label', { class: 'checkbox' }, confirmed,
            el('span', {}, 'I understand the data will be moved on disk'))));

      const sync = () => setEnabled(confirmed.checked && path.value.trim() !== '');
      confirmed.addEventListener('change', sync);
      path.addEventListener('input', sync);
      sync();

      return () => (confirmed.checked && path.value.trim()
        ? { path: path.value.trim(), confirm: true }
        : null);
    },
  });
}

async function collectCrossSeed(targets) {
  return openDialog({
    title: `Cross-seed ${fmt.plural(targets.length, 'torrent')}`,
    confirmLabel: 'Cross-seed',
    hint: 'The .torrent is exported from the source instance, not re-fetched from the tracker.',
    build: (body, { setEnabled }) => {
      const select = el('select', {}, instancesRef.map((i) =>
        el('option', { value: String(i.id) }, i.name)));
      const savePath = el('input', { type: 'text', placeholder: 'leave blank to reuse the source path' });
      const skip = el('input', { type: 'checkbox', checked: true });
      fill(body,
        el('label', {}, 'Target instance', select),
        el('label', {}, 'Save path', savePath),
        el('label', { class: 'checkbox' }, skip,
          el('span', {}, 'Skip hash check (the data is already there)')),
        el('p', { class: 'hint' },
          'Same infohash, second instance. For the same content on a different tracker, use Search.'));
      setEnabled(instancesRef.length > 0);
      return () => ({
        to_instance: Number(select.value),
        save_path: savePath.value.trim(),
        skip_checking: skip.checked,
      });
    },
  });
}

function buildAddForm(body, release, defaults) {
  const instance = el('select', {}, instancesRef.map((i) =>
    el('option', { value: String(i.id) }, i.name)));
  if (defaults && defaults.instance) instance.value = String(defaults.instance);

  const files = el('input', { type: 'file', accept: '.torrent', multiple: true });
  const magnets = el('textarea', { rows: '3', placeholder: 'magnet:?xt=urn:btih:…  (one per line)' });
  const category = el('input', { type: 'text' });
  const tags = el('input', { type: 'text', placeholder: 'comma separated' });
  const savePath = el('input', { type: 'text', placeholder: "the instance's default" });
  const paused = el('input', { type: 'checkbox' });
  const skip = el('input', { type: 'checkbox' });

  fill(body,
    el('label', {}, 'Instance', instance),
    release
      ? el('p', { class: 'hint' },
        `Grabbing from ${release.tracker ? release.tracker.name : 'the tracker'} · ${fmt.bytes(release.size)}`)
      : [
        el('label', {}, 'Torrent files', files),
        el('label', {}, 'Magnet links', magnets),
      ],
    el('div', { class: 'field-row' },
      el('label', {}, 'Category', category),
      el('label', {}, 'Tags', tags)),
    el('label', {}, 'Save path', savePath),
    el('label', { class: 'checkbox' }, paused, el('span', {}, 'Add stopped')),
    el('label', { class: 'checkbox' }, skip, el('span', {}, 'Skip hash check')));

  // Offer the instance's own categories and default save path.
  const loadPrefs = async () => {
    try {
      const prefs = await api.get(`instances/${instance.value}/preferences`);
      savePath.placeholder = prefs.save_path || "the instance's default";
      const names = Object.keys(prefs.categories || {});
      category.setAttribute('list', 'dlg-categories');
      const existing = document.getElementById('dlg-categories');
      if (existing) existing.remove();
      body.appendChild(el('datalist', { id: 'dlg-categories' },
        names.map((n) => el('option', { value: n }))));
    } catch {
      // Not fatal: the fields still accept free text.
    }
  };
  instance.addEventListener('change', loadPrefs);
  if (instance.value) loadPrefs();

  return () => ({
    instance: Number(instance.value),
    files: Array.from(files.files || []),
    magnets: magnets.value.split('\n').map((m) => m.trim()).filter(Boolean),
    category: category.value.trim(),
    tags: tags.value.trim(),
    savePath: savePath.value.trim(),
    paused: paused.checked,
    skipChecking: skip.checked,
  });
}

async function preflight(targets) {
  try {
    return await api.post('torrents/preflight', { targets });
  } catch {
    return null;
  }
}

function blastRadius(pf) {
  if (!pf) return null;
  return el('div', { class: 'blast-radius' },
    el('div', {}, `${fmt.plural(pf.torrents, 'torrent')}, ${fmt.bytes(pf.size_bytes)} total`),
    el('ul', {}, (pf.instances || []).map((i) =>
      el('li', {}, `${i.instance_name || `instance ${i.instance}`}: ${fmt.plural(i.count, 'torrent')}`))),
    pf.unregistered
      ? el('p', { class: 'hint' },
        `${fmt.plural(pf.unregistered, 'torrent')} already unregistered at the tracker — safe to clean up.`)
      : null);
}

function obligations(pf) {
  if (!pf || !pf.obligations || !pf.obligations.length) return null;
  return el('div', { class: 'obligations' },
    el('b', {}, `${fmt.plural(pf.obligations.length, 'torrent')} still owe their tracker:`),
    el('ul', {}, pf.obligations.slice(0, 8).map((o) =>
      el('li', {}, `${o.tracker}: ${o.detail}`))),
    pf.obligations.length > 8
      ? el('p', { class: 'hint' }, `…and ${pf.obligations.length - 8} more.`)
      : null);
}
