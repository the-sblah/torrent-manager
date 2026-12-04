// Settings → Library categories: the category tree and each subcategory's
// qBittorrent names. Which trackers take a subcategory is set per tracker,
// in Settings → Trackers.
//
// Content belongs to subcategories only. Top-level categories are
// containers, so they get no kind and no qBittorrent mapping here — the
// server refuses both, and offering them would only produce an error.

import { $, el, fill, on } from './dom.js';
import { api } from './api.js';
import { openDialog, toast, reportError } from './actions.js';

const KINDS = [
  ['movie', 'Movie — one row per title and year'],
  ['series', 'Series — one row per show, with seasons and episodes'],
  ['music', 'Music — artist and album'],
  ['book', 'Book — series and volume'],
  ['generic', 'Generic — the release name, cleaned'],
];

let tree = [];
let inUse = [];

export function bind() {
  on($('#category-add'), 'click', () => editCategory(null, 0));
}

export async function refresh() {
  try {
    const [cats, qbit, tmdb] = await Promise.all([
      api.get('library/categories'),
      api.get('library/qbit-categories'),
      api.get('library/tmdb'),
    ]);
    tree = cats.items || [];
    inUse = qbit.items || [];
    render();
    renderTmdb(tmdb);
  } catch (err) {
    reportError(err, 'Could not load categories');
  }
}

function subcategories() {
  return tree.flatMap((top) => top.children.map((c) => ({ ...c, parentName: top.name })));
}

// ── Rendering ─────────────────────────────────────────────────────────────

function render() {
  const rows = [];
  tree.forEach((top, i) => {
    rows.push(el('tr', { class: 'category-top' },
      el('td', {}, el('b', {}, top.name), el('div', { class: 'hint mono' }, top.path)),
      el('td', {}, ''),
      el('td', { class: 'num' }, String(top.works)),
      el('td', {}, ''),
      el('td', { class: 'actions' },
        moveButtons(top, tree, i),
        el('button', { class: 'small', onClick: () => editCategory(null, top.id) }, 'Add subcategory'),
        ' ',
        el('button', { class: 'small', onClick: () => editCategory(top, top.parent) }, 'Edit'),
        ' ',
        el('button', { class: 'small danger', onClick: () => deleteCategory(top) }, 'Delete'))));

    top.children.forEach((child, j) => {
      rows.push(el('tr', {},
        el('td', { class: 'indent' }, child.name, el('div', { class: 'hint mono' }, child.path)),
        el('td', {}, child.kind),
        el('td', { class: 'num' }, `${child.works} / ${child.releases}`),
        el('td', {}, qbitChips(child.qbit)),
        el('td', { class: 'actions' },
          moveButtons(child, top.children, j),
          el('button', { class: 'small', onClick: () => editCategory(child, child.parent) }, 'Edit'),
          ' ',
          el('button', { class: 'small', onClick: () => editQbit(child) }, 'qBittorrent'),
          ' ',
          el('button', { class: 'small danger', onClick: () => deleteCategory(child) }, 'Delete'))));
    });
  });
  fill($('#category-table tbody'), rows);
  renderUnmapped();
}

function qbitChips(list) {
  if (!list.length) return el('span', { class: 'hint' }, 'not mapped');
  return el('div', { class: 'cat-chips' },
    list.map((q) => el('span', {
      class: 'cat-chip mono',
      title: q.primary ? 'primary: written when tm sets a category' : 'alias: recognised when reading',
    }, q.primary ? el('b', {}, q.name) : q.name)));
}

/** Up/down within the siblings: a swap of two positions. */
function moveButtons(node, siblings, index) {
  const swap = async (other) => {
    try {
      await api.put(`library/categories/${node.id}`, { position: other.position });
      await api.put(`library/categories/${other.id}`, { position: node.position });
      await refresh();
    } catch (err) {
      reportError(err, 'Could not reorder');
    }
  };
  const up = index > 0 ? siblings[index - 1] : null;
  const down = index < siblings.length - 1 ? siblings[index + 1] : null;
  return el('span', { class: 'reorder' },
    el('button', { class: 'small', disabled: !up, 'aria-label': 'Move up', onClick: () => up && swap(up) }, '↑'),
    el('button', { class: 'small', disabled: !down, 'aria-label': 'Move down', onClick: () => down && swap(down) }, '↓'),
    ' ');
}

/** qBittorrent names in use that nothing maps yet: a click each to map. */
function renderUnmapped() {
  const unmapped = inUse.filter((q) => !q.subcategory);
  const box = $('#qbit-unmapped');
  if (!unmapped.length) {
    fill(box, el('p', { class: 'hint' },
      inUse.length ? 'Every qBittorrent category in use is mapped.' : 'No qBittorrent categories in use.'));
    return;
  }
  const subs = subcategories();
  fill(box,
    el('p', { class: 'hint' },
      'qBittorrent categories on your instances that no subcategory claims yet. Mapping one '
      + 'tells tm which subcategory those torrents belong in.'),
    el('div', { class: 'table-scroll' }, el('table', { class: 'grid' },
      el('thead', {}, el('tr', {}, el('th', {}, 'qBittorrent'), el('th', { class: 'num' }, 'Torrents'),
        el('th', {}, 'Map to'))),
      el('tbody', {}, unmapped.map((q) => {
        const select = el('select', {},
          el('option', { value: '' }, 'Choose a subcategory…'),
          subs.map((s) => el('option', { value: String(s.id) }, `${s.parentName} › ${s.name}`)));
        select.addEventListener('change', () => {
          if (select.value) mapName(q.name, subs.find((s) => String(s.id) === select.value));
        });
        return el('tr', {},
          el('td', { class: 'mono' }, q.name),
          el('td', { class: 'num' }, String(q.torrents)),
          el('td', {}, select));
      })))));
}

async function mapName(name, sub) {
  // The first name a subcategory gets becomes its primary; later ones are
  // aliases, so mapping a second spelling never changes what tm writes.
  const primary = sub.qbit.find((q) => q.primary)?.name || name;
  const aliases = sub.qbit.filter((q) => !q.primary).map((q) => q.name);
  if (name !== primary) aliases.push(name);
  try {
    await api.put(`library/categories/${sub.id}/qbit`, { primary, aliases });
    toast('ok', `${name} → ${sub.parentName} › ${sub.name}`);
    await refresh();
  } catch (err) {
    reportError(err, 'Could not map category');
  }
}

// ── Dialogs ───────────────────────────────────────────────────────────────

/** Create (existing null) or edit a category. parent 0 is top level. */
async function editCategory(existing, parent) {
  const isSub = existing ? existing.parent !== 0 : parent !== 0;
  const parentName = tree.find((t) => t.id === parent)?.name;
  const result = await openDialog({
    title: existing ? `Edit ${existing.name}`
      : isSub ? `New subcategory in ${parentName}` : 'New category',
    confirmLabel: existing ? 'Save' : 'Create',
    hint: isSub
      ? 'The kind decides how titles are recognised, and so what one row of the list is.'
      : 'A top-level category holds subcategories; content is always filed in a subcategory.',
    build: (body, { setEnabled }) => {
      const name = el('input', { type: 'text', value: existing?.name || '' });
      const slug = el('input', { type: 'text', value: existing?.slug || '', placeholder: 'derived from the name' });
      const kind = el('select', {},
        KINDS.map(([value, label]) => el('option', { value, selected: value === (existing?.kind || 'generic') }, label)));
      const parentSelect = el('select', {},
        tree.filter((t) => t.id !== existing?.id)
          .map((t) => el('option', { value: String(t.id), selected: t.id === parent }, t.name)));

      const fields = [el('label', {}, 'Name', name), el('label', {}, 'Slug (URL)', slug)];
      if (isSub) {
        fields.push(el('label', {}, 'Kind', kind));
        if (existing) fields.push(el('label', {}, 'Category', parentSelect));
        if (existing?.works) {
          fields.push(el('p', { class: 'hint' },
            `Holds ${existing.works} works. Moving it to another category takes them along; `
            + 'its kind can only change once it is empty.'));
        }
      }
      fill(body, ...fields);

      const check = () => setEnabled(name.value.trim() !== '');
      name.addEventListener('input', check);
      check();

      return () => {
        const out = { name: name.value.trim() };
        if (slug.value.trim() && slug.value.trim() !== existing?.slug) out.slug = slug.value.trim();
        if (isSub) {
          out.kind = kind.value;
          if (existing) out.parent = Number(parentSelect.value);
        }
        return out;
      };
    },
  });
  if (!result) return;

  try {
    if (existing) {
      await api.put(`library/categories/${existing.id}`, result);
      toast('ok', 'Category saved');
    } else {
      await api.post('library/categories', { ...result, parent });
      toast('ok', 'Category created');
    }
    await refresh();
  } catch (err) {
    reportError(err, 'Could not save category');
  }
}

async function editQbit(sub) {
  const result = await openDialog({
    title: `qBittorrent names for ${sub.name}`,
    confirmLabel: 'Save',
    hint: 'The primary name is what tm writes when it files a torrent here. Aliases are other '
      + 'spellings already in use — video-films.cross, video-films-dl — recognised when reading.',
    build: (body) => {
      const listId = 'qbit-names';
      const datalist = el('datalist', { id: listId },
        inUse.map((q) => el('option', { value: q.name }, `${q.torrents} torrents`)));
      const primary = el('input', {
        type: 'text', list: listId, class: 'mono',
        value: sub.qbit.find((q) => q.primary)?.name || '',
      });
      const aliases = el('textarea', { rows: '3', class: 'mono', placeholder: 'one per line' });
      aliases.value = sub.qbit.filter((q) => !q.primary).map((q) => q.name).join('\n');
      fill(body, datalist,
        el('label', {}, 'Primary', primary),
        el('label', {}, 'Aliases', aliases));
      return () => ({
        primary: primary.value.trim(),
        aliases: aliases.value.split('\n').map((a) => a.trim()).filter(Boolean),
      });
    },
  });
  if (!result) return;
  try {
    await api.put(`library/categories/${sub.id}/qbit`, result);
    toast('ok', 'qBittorrent names saved');
    await refresh();
  } catch (err) {
    reportError(err, 'Could not save qBittorrent names');
  }
}

async function deleteCategory(category) {
  const isSub = category.parent !== 0;
  if (!isSub && category.children.length) {
    toast('warn', `${category.name} still has subcategories`,
      'Move or delete them first; a category is only a container for them.');
    return;
  }
  const targets = subcategories().filter((s) => s.id !== category.id && s.kind === category.kind);
  const result = await openDialog({
    title: `Delete ${category.name}`,
    confirmLabel: 'Delete',
    danger: true,
    hint: isSub && category.works
      ? `It holds ${category.works} works. Nothing is dropped: they move where you choose.`
      : '',
    build: (body) => {
      if (!(isSub && category.works)) {
        fill(body, el('p', {}, 'It is empty, so nothing else changes.'));
        return () => ({ move_to: '' });
      }
      const select = el('select', {},
        el('option', { value: 'unsorted' }, 'Unsorted — to be filed again'),
        targets.map((s) => el('option', { value: String(s.id) }, `${s.parentName} › ${s.name}`)));
      fill(body,
        el('label', {}, 'Move its works to', select),
        el('p', { class: 'hint' },
          `Only ${category.kind} subcategories are offered: their titles are recognised the same way. `
          + 'A work whose title already exists there is merged into it.'));
      return () => ({ move_to: select.value });
    },
  });
  if (!result) return;
  try {
    await api.del(`library/categories/${category.id}`, result.move_to ? { move_to: result.move_to } : undefined);
    toast('ok', `${category.name} deleted`);
    await refresh();
  } catch (err) {
    reportError(err, 'Could not delete category');
  }
}

// ── TMDB ──────────────────────────────────────────────────────────────────

/** The key is write-only: the form never shows it, and saving an empty
 *  field keeps the stored one. */
function renderTmdb(cfg) {
  const key = el('input', {
    type: 'password', autocomplete: 'off', class: 'mono',
    placeholder: cfg.api_key_set ? 'stored — leave empty to keep' : 'API key (v3) or read access token (v4)',
  });
  const language = el('input', { type: 'text', value: cfg.language || 'fr-FR', class: 'lib-lang' });
  const enabled = el('input', { type: 'checkbox', checked: cfg.configured ? cfg.enabled : true });
  const b = cfg.backlog || {};

  const save = async (e) => {
    e.preventDefault();
    try {
      await api.put('library/tmdb', { api_key: key.value.trim(), language: language.value.trim(), enabled: enabled.checked });
      toast('ok', 'TMDB saved', 'Lookups start in the background.');
      await refresh();
    } catch (err) {
      reportError(err, 'Could not save TMDB');
    }
  };
  const remove = async () => {
    try {
      await api.del('library/tmdb');
      toast('ok', 'TMDB key removed');
      await refresh();
    } catch (err) {
      reportError(err, 'Could not remove the key');
    }
  };
  const runNow = async () => {
    try {
      await api.post('library/tmdb/run', {});
      toast('ok', 'Lookup pass started');
    } catch (err) {
      reportError(err, 'Could not start a lookup');
    }
  };

  fill($('#tmdb-settings'),
    el('p', { class: 'hint' },
      'Movies and series are looked up on TMDB in the background, for a canonical title, an '
      + 'overview and a poster. Only a confident match is applied; the rest wait for you on the '
      + 'title\'s page. Posters are fetched through tm and cached beside the database, so the '
      + 'browser never calls TMDB.'),
    cfg.undecryptable
      ? el('p', {}, el('span', { class: 'badge danger' }, 'the stored key cannot be decrypted'), ' — enter it again.')
      : null,
    cfg.error
      ? el('p', {}, el('span', { class: 'badge danger' }, cfg.error.replace(/^tmdb: /, '')),
        ' — lookups wait ten minutes, or until the key is saved again.')
      : null,
    el('p', {},
      `${b.matched || 0} matched · ${b.ambiguous || 0} to pick · ${b.none || 0} not found · `
      + `${b.pending || 0} not looked up yet`),
    el('form', { class: 'field-row', onSubmit: save },
      el('label', {}, 'Key', key),
      el('label', {}, 'Language', language),
      el('label', { class: 'checkbox' }, enabled, el('span', {}, 'Look titles up')),
      el('div', { class: 'card-actions' },
        el('button', { class: 'primary small', type: 'submit' }, 'Save'),
        cfg.configured ? el('button', { class: 'small', type: 'button', onClick: runNow }, 'Look up now') : null,
        cfg.configured ? el('button', { class: 'small danger', type: 'button', onClick: remove }, 'Remove key') : null)));
}
