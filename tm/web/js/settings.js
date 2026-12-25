// Settings: instances, Prowlarr, the account and the audit log; trackers
// are in tracker-settings.js, library categories in library-admin.js.
// Everything here writes to the database, not to a config file, so a
// change takes effect without a restart.

import { $, $$, el, fill, on } from './dom.js';
import * as router from './router.js';
import { api } from './api.js';
import * as fmt from './format.js';
import { openDialog, toast, reportError } from './actions.js';

let onChanged = () => {};

// ── Tabs ──────────────────────────────────────────────────────────────────

/** The tab shown at /settings with no tab named. */
export const DEFAULT_TAB = 'instances';

/** Show one tab and hide the rest; returns the tab actually shown, since an
 *  unknown one falls back to the default rather than showing nothing. */
export function showTab(requested) {
  const tabs = $$('#view-settings [data-tab]').map((a) => a.dataset.tab);
  // /settings/trackers/<slug> is a page within the Trackers tab.
  const first = String(requested || '').split('/')[0];
  const tab = tabs.includes(first) ? first : DEFAULT_TAB;
  for (const panel of $$('#view-settings [data-tab-panel]')) {
    panel.hidden = panel.dataset.tabPanel !== tab;
  }
  let label = '';
  for (const link of $$('#view-settings [data-tab]')) {
    if (link.dataset.tab === tab) {
      link.setAttribute('aria-current', 'page');
      label = link.textContent;
      // On a phone the row scrolls within itself; keep the current tab on it.
      link.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    } else {
      link.removeAttribute('aria-current');
    }
  }
  document.title = `${label} · Settings · Torrent Manager`;
  return tab;
}

/** Called after any change that other views depend on. */
export function bind(handler) {
  onChanged = handler || (() => {});
  // Only the router knows the application's base, as for the main nav.
  for (const link of $$('#view-settings [data-tab]')) {
    link.href = router.href('settings', { param: link.dataset.tab });
  }
  // Links to a tab from elsewhere on the page.
  for (const link of $$('[data-settings-tab]')) {
    link.href = router.href('settings', { param: link.dataset.settingsTab });
  }
  on($('#instance-add'), 'click', () => editInstance(null));
  on($('#prowlarr-form'), 'submit', saveProwlarr);
  on($('#p-sync'), 'click', syncProwlarr);
  on($('#p-remove'), 'click', removeProwlarr);
  on($('#password-form'), 'submit', changePassword);
}

// ── Instances ─────────────────────────────────────────────────────────────

export function renderInstances(list) {
  const tbody = $('#instance-table tbody');
  if (!list.length) {
    fill(tbody, el('tr', {}, el('td', { colspan: '7', class: 'empty' },
      'No instances yet. Add one to start seeing torrents.')));
    return;
  }
  fill(tbody, list.map((i) => el('tr', {},
    el('td', {}, el('div', {}, i.name),
      i.undecryptable
        ? el('span', { class: 'badge danger', title: 'the stored password cannot be decrypted' },
          'undecryptable')
        : null),
    el('td', { class: 'mono' }, i.base_url),
    el('td', {}, stateBadge(i)),
    el('td', {}, i.app_version ? `${i.app_version} (API ${i.api_version})` : '—'),
    el('td', { class: 'num' }, String(i.torrents)),
    el('td', { class: 'num' }, i.poll_interval ? `${i.poll_interval}s` : 'default'),
    el('td', {},
      el('button', { class: 'small', onClick: () => testInstance(i) }, 'Test'),
      ' ',
      el('button', { class: 'small', onClick: () => editInstance(i) }, 'Edit'),
      ' ',
      el('button', { class: 'small danger', onClick: () => deleteInstance(i) }, 'Remove')))));
}

function stateBadge(i) {
  if (!i.enabled) return el('span', { class: 'badge muted' }, 'disabled');
  const map = {
    ok: ['badge ok', 'ok'],
    unreachable: ['badge danger', 'unreachable'],
    unauthorised: ['badge danger', 'bad credentials'],
    unknown: ['badge muted', 'not polled yet'],
  };
  const [cls, text] = map[i.state] || map.unknown;
  return el('span', { class: cls, title: i.last_error || '' }, text);
}

async function editInstance(existing) {
  const result = await openDialog({
    title: existing ? `Edit ${existing.name}` : 'Add qBittorrent instance',
    confirmLabel: existing ? 'Save' : 'Add',
    hint: 'Connectivity is checked before saving.',
    build: (body, { setEnabled }) => {
      const name = el('input', { type: 'text', value: existing ? existing.name : '' });
      const url = el('input', {
        type: 'url', placeholder: 'https://seedbox.example:8080',
        value: existing ? existing.base_url : '',
      });
      const user = el('input', {
        type: 'text', autocomplete: 'off', value: existing ? existing.username : '',
      });
      const pass = el('input', {
        type: 'password', autocomplete: 'new-password',
        placeholder: existing ? 'leave blank to keep the stored password' : '',
      });
      const poll = el('input', {
        type: 'number', min: '1',
        value: existing && existing.poll_interval ? String(existing.poll_interval) : '',
        placeholder: 'use the global default',
      });
      const paths = el('textarea', {
        rows: '2',
        placeholder: '/data/media\n/data/archive  (blank = any path)',
      });
      if (existing && existing.allowed_paths) paths.value = existing.allowed_paths.join('\n');
      const enabled = el('input', { type: 'checkbox', checked: !existing || existing.enabled });
      const skipTLS = el('input', { type: 'checkbox', checked: existing ? existing.tls_skip_verify : false });

      fill(body,
        el('div', { class: 'field-row' },
          el('label', {}, 'Name', name),
          el('label', {}, 'Base URL', url)),
        el('div', { class: 'field-row' },
          el('label', {}, 'Username', user),
          el('label', {}, 'Password', pass)),
        el('label', {}, 'Poll interval (seconds)', poll),
        el('p', { class: 'hint' },
          'How old speeds and progress may be. What you do here shows within seconds anyway.'),
        el('label', {}, 'Allowed save-path prefixes', paths),
        el('p', { class: 'hint' },
          'Moves and adds are refused outside these prefixes. Leave blank to allow any path.'),
        el('label', { class: 'checkbox' }, enabled, el('span', {}, 'Enabled (polled)')),
        el('label', { class: 'checkbox' }, skipTLS,
          el('span', {}, 'Skip TLS verification (self-signed certificates)')));

      const sync = () => setEnabled(name.value.trim() !== '' && url.value.trim() !== ''
        && (existing !== null || pass.value !== ''));
      for (const node of [name, url, pass]) node.addEventListener('input', sync);
      sync();

      return () => ({
        name: name.value.trim(),
        base_url: url.value.trim(),
        username: user.value,
        password: pass.value,
        enabled: enabled.checked,
        poll_interval: poll.value ? Number(poll.value) : 0,
        allowed_paths: paths.value.split('\n').map((p) => p.trim()).filter(Boolean),
        tls_skip_verify: skipTLS.checked,
      });
    },
  });
  if (!result) return;

  try {
    if (existing) await api.put(`instances/${existing.id}`, result);
    else await api.post('instances', result);
    toast('ok', existing ? 'Instance saved' : 'Instance added',
      'Connectivity verified; polling starts immediately.');
    onChanged();
  } catch (err) {
    reportError(err, 'Could not save instance');
  }
}

async function testInstance(i) {
  try {
    const res = await api.post(`instances/${i.id}/test`);
    if (res.ok) {
      toast('ok', `${i.name} reachable`,
        `qBittorrent ${res.app_version} (API ${res.api_version}), ${fmt.plural(res.torrents, 'torrent')}.`);
    } else {
      toast('error', `${i.name} unreachable`, res.error);
    }
  } catch (err) {
    reportError(err, `Could not test ${i.name}`);
  }
}

async function deleteInstance(i) {
  const result = await openDialog({
    title: `Remove ${i.name}?`,
    confirmLabel: 'Remove',
    danger: true,
    build: (body) => {
      const purge = el('input', { type: 'checkbox' });
      fill(body,
        el('p', {}, `This removes the instance and its ${fmt.plural(i.torrents, 'mirrored row')} from `
          + 'this tool. Nothing is deleted on the instance itself, and no torrent data is touched.'),
        el('label', { class: 'checkbox' }, purge,
          el('span', {}, 'Also discard its history and notes')));
      return () => ({ purge: purge.checked });
    },
  });
  if (!result) return;

  try {
    await api.del(`instances/${i.id}`, result.purge ? { purge: 'true' } : undefined);
    toast('ok', 'Instance removed');
    onChanged();
  } catch (err) {
    reportError(err, 'Could not remove instance');
  }
}

// ── Prowlarr ──────────────────────────────────────────────────────────────

export function renderProwlarr(cfg) {
  const status = $('#p-status');
  if (!cfg.configured) {
    status.textContent = 'Not configured.';
    return;
  }
  $('#p-url').value = cfg.base_url || '';
  if (cfg.undecryptable) {
    status.textContent = 'Stored API key cannot be decrypted — re-enter it.';
    return;
  }
  status.textContent = cfg.last_error
    ? `Last sync failed: ${cfg.last_error}`
    : (cfg.last_sync_at ? `Last synced ${fmt.ago(cfg.last_sync_at)}.` : 'Never synced.');
}

async function saveProwlarr(e) {
  e.preventDefault();
  const status = $('#p-status');
  status.textContent = 'Testing…';
  try {
    const res = await api.put('prowlarr', {
      base_url: $('#p-url').value.trim(),
      api_key: $('#p-key').value,
    });
    $('#p-key').value = '';
    status.textContent = `Connected. ${fmt.plural(res.indexers, 'indexer')} available.`;
    toast('ok', 'Prowlarr saved');
    onChanged();
  } catch (err) {
    status.textContent = '';
    reportError(err, 'Could not save Prowlarr');
  }
}

async function syncProwlarr() {
  const status = $('#p-status');
  status.textContent = 'Syncing…';
  try {
    const res = await api.post('prowlarr/sync');
    const failed = res.failed || [];
    const warnings = res.warnings || [];

    status.textContent = failed.length
      ? `Synced ${res.trackers} of ${fmt.plural(res.indexers, 'indexer')} — `
        + `${fmt.plural(failed.length, 'failure')}.`
      : `Synced ${fmt.plural(res.indexers, 'indexer')}, `
        + `${fmt.plural(res.categories, 'category', 'categories')}.`;

    // Name the trackers that did not make it: a count alone leaves the
    // operator guessing which of forty indexers is missing.
    const lines = [
      ...failed.map((f) => `${f.tracker}: ${f.error}`),
      ...warnings,
    ];
    toast(failed.length ? 'warn' : 'ok',
      failed.length ? 'Prowlarr synced with failures' : 'Prowlarr synced',
      `${fmt.plural(res.trackers, 'tracker')} updated, `
      + `${fmt.plural(res.hosts, 'announce host')} recorded.`,
      lines);
    onChanged();
  } catch (err) {
    status.textContent = '';
    reportError(err, 'Sync failed');
  }
}

async function removeProwlarr() {
  const ok = await openDialog({
    title: 'Remove Prowlarr?',
    confirmLabel: 'Remove',
    danger: true,
    build: (body) => {
      fill(body, el('p', {}, 'Trackers keep their policies, hosts and categories. '
        + 'Search becomes unavailable until Prowlarr is configured again.'));
      return () => ({});
    },
  });
  if (!ok) return;
  try {
    await api.del('prowlarr');
    $('#p-url').value = '';
    toast('ok', 'Prowlarr removed');
    onChanged();
  } catch (err) {
    reportError(err, 'Could not remove Prowlarr');
  }
}

// ── Account and audit ─────────────────────────────────────────────────────

async function changePassword(e) {
  e.preventDefault();
  const status = $('#pw-status');
  status.textContent = '';
  try {
    await api.post('auth/password', {
      current: $('#pw-current').value,
      new: $('#pw-new').value,
    });
    status.textContent = 'Changed. Signing out…';
    setTimeout(() => { window.location.href = 'login.html'; }, 1200);
  } catch (err) {
    status.textContent = err.message;
  }
}

export function renderAudit(entries) {
  const tbody = $('#audit-table tbody');
  if (!entries.length) {
    fill(tbody, el('tr', {}, el('td', { colspan: '5', class: 'empty' }, 'Nothing yet.')));
    return;
  }
  fill(tbody, entries.slice(0, 40).map((e) => el('tr', {},
    el('td', { title: fmt.datetime(e.at) }, fmt.ago(e.at)),
    el('td', {}, e.action),
    el('td', { class: 'num' }, String((e.targets || []).length)),
    el('td', {}, el('span', {
      class: `badge ${e.outcome === 'ok' ? 'ok' : e.outcome === 'partial' ? 'warn' : 'danger'}`,
    }, e.outcome)),
    el('td', {}, e.detail || '—'))));
}
