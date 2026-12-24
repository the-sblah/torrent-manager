// The torrent table: virtualised, and updated by row diffing rather than
// re-rendering. A delta touching twelve torrents rewrites at most twelve
// rows' text nodes; it never rebuilds the table.

import { el, setAttr, setText } from './dom.js';
import { store, keyOf } from './store.js';
import * as fmt from './format.js';

const OVERSCAN = 8;

// Cell classes, in column order. Widths live in the --table-cols grid
// track list in tokens.css, shared with the header; these classes only
// carry alignment and per-cell styling.
const COLUMNS = [
  { cls: 'col-select' },
  { cls: 'col-name' },
  { cls: 'col-instance' },
  { cls: 'col-tracker' },
  { cls: 'col-size num' },
  { cls: 'col-progress' },
  { cls: 'col-state' },
  { cls: 'col-ratio num' },
  { cls: 'col-up num' },
  { cls: 'col-down num' },
  { cls: 'col-seed num' },
  { cls: 'col-risk' },
];

export class TorrentTable {
  constructor({ wrap, body, onOpen, onSelectionChange }) {
    this.wrap = wrap;
    this.body = body;
    this.onOpen = onOpen;
    this.onSelectionChange = onSelectionChange;
    this.rowHeight = readRowHeight();
    this.rows = new Map();     // key -> {tr, cells}
    this.pool = [];
    this.lastAnchor = null;    // for shift-click ranges
    this.spacer = el('tr', { class: 'spacer-row', role: 'presentation', 'aria-hidden': 'true' });
    this.body.appendChild(this.spacer);

    this.wrap.addEventListener('scroll', () => this.render(), { passive: true });
    window.addEventListener('resize', () => this.render());

    this.body.addEventListener('click', (e) => this.onClick(e));
    this.body.addEventListener('change', (e) => this.onChange(e));
  }

  /** Full re-layout: the row set or its order changed. */
  refresh() {
    const items = store.list();
    this.items = items;
    this.spacer.style.height = `${items.length * this.rowHeight}px`;
    setAttr(this.body.parentElement, 'aria-rowcount', store.total || items.length);
    this.render();
  }

  /** Update only the given keys in place. */
  update(keys) {
    for (const key of keys) {
      const row = this.rows.get(key);
      const item = store.get(key);
      if (row && item) this.paint(row, item);
    }
  }

  /** Repaint selection and cursor state without touching values. */
  decorate() {
    for (const [key, row] of this.rows) {
      const selected = store.selection.has(key);
      setAttr(row.tr, 'data-selected', selected ? 'true' : null);
      setAttr(row.tr, 'data-cursor', store.cursorKey === key ? 'true' : null);
      if (row.cells.checkbox.checked !== selected) row.cells.checkbox.checked = selected;
    }
  }

  render() {
    const items = this.items || [];
    const viewport = this.wrap.clientHeight || 600;
    const first = Math.max(0, Math.floor(this.wrap.scrollTop / this.rowHeight) - OVERSCAN);
    const visible = Math.ceil(viewport / this.rowHeight) + OVERSCAN * 2;
    const last = Math.min(items.length, first + visible);

    const wanted = new Set();
    for (let i = first; i < last; i += 1) {
      const item = items[i];
      if (!item) continue;
      const key = keyOf(item);
      wanted.add(key);
      let row = this.rows.get(key);
      if (!row) {
        row = this.acquire();
        this.rows.set(key, row);
      }
      row.tr.style.transform = `translateY(${i * this.rowHeight}px)`;
      setAttr(row.tr, 'aria-rowindex', i + 1);
      this.paint(row, item);
    }

    for (const [key, row] of this.rows) {
      if (!wanted.has(key)) {
        this.release(row);
        this.rows.delete(key);
      }
    }
    this.decorate();
  }

  acquire() {
    const row = this.pool.pop() || buildRow();
    row.tr.hidden = false;
    this.body.appendChild(row.tr);
    return row;
  }

  release(row) {
    row.tr.remove();
    if (this.pool.length < 120) this.pool.push(row);
  }

  /** Write one torrent's values into an existing row. */
  paint(row, t) {
    const c = row.cells;
    row.tr.dataset.key = keyOf(t);
    setAttr(row.tr, 'data-stale', t.stale ? 'true' : null);
    setAttr(row.tr, 'data-pending', t._pending ? 'true' : null);

    setText(c.name, t.name);
    setAttr(c.nameCell, 'title', t.name);
    setText(c.instance, t.instance_name);
    setText(c.tracker, t.tracker ? (t.tracker.name || t.tracker.slug) : '—');
    setText(c.size, fmt.bytes(t.size));

    const pct = Math.max(0, Math.min(1, t.progress || 0));
    c.progressFill.style.width = `${pct * 100}%`;
    c.progressBar.classList.toggle('complete', pct >= 1);
    setAttr(c.progressCell, 'title', fmt.percent(pct));

    setText(c.state, fmt.stateLabel(t.state));
    c.stateDot.className = `state-dot ${t.state_group || ''}`;
    setText(c.ratio, fmt.ratio(t.ratio));
    setText(c.up, fmt.speed(t.up_speed));
    setText(c.down, fmt.speed(t.dl_speed));
    setText(c.seed, fmt.duration(t.seeding_time));

    // Flags that change what the operator should do about a row.
    const badges = [];
    if (t.risk && t.risk !== 'none') {
      badges.push({ cls: `badge risk-${t.risk}`, text: fmt.riskLabel(t.risk), title: t.risk_reason || '' });
    }
    if (t.unregistered) {
      badges.push({
        cls: 'badge danger', text: 'unregistered',
        title: t.tracker && t.tracker.message ? t.tracker.message : 'tracker reports this torrent is gone',
      });
    }
    if (t.public_trackers) {
      badges.push({
        cls: 'badge warn', text: 'public trackers',
        title: 'also announces to trackers that are none of yours',
      });
    }
    if (t.not_announced) {
      badges.push({
        cls: 'badge danger', text: 'not announced',
        title: t.tracker && t.tracker.message ? t.tracker.message : 'none of its trackers has answered for over 30 minutes',
      });
    }
    paintBadges(c.risk, badges);

    const marks = [];
    if (t.cross_seed_count > 1) {
      marks.push({ cls: 'badge info', text: `×${t.cross_seed_count}`, title: 'same infohash on more than one instance' });
    }
    if (t.stale) marks.push({ cls: 'badge muted', text: 'stale', title: 'instance unreachable; last known values' });
    paintBadges(c.nameMarks, marks);
  }

  onClick(e) {
    const tr = e.target.closest('tr[data-key]');
    if (!tr) return;
    const key = tr.dataset.key;

    if (e.target.matches('input[type="checkbox"]')) return; // handled by change
    if (e.shiftKey && this.lastAnchor) {
      store.selectRange(this.lastAnchor, key);
      this.onSelectionChange();
      return;
    }
    store.setCursor(key);
    this.lastAnchor = key;
    if (e.detail >= 2) this.onOpen(key);
    this.decorate();
  }

  onChange(e) {
    if (!e.target.matches('input[type="checkbox"]')) return;
    const tr = e.target.closest('tr[data-key]');
    if (!tr) return;
    store.toggle(tr.dataset.key, e.target.checked);
    this.lastAnchor = tr.dataset.key;
    this.onSelectionChange();
  }

  /** Scroll a key into view, for keyboard navigation. */
  scrollTo(key) {
    const index = (this.items || []).findIndex((t) => keyOf(t) === key);
    if (index < 0) return;
    const top = index * this.rowHeight;
    const bottom = top + this.rowHeight;
    if (top < this.wrap.scrollTop) this.wrap.scrollTop = top;
    else if (bottom > this.wrap.scrollTop + this.wrap.clientHeight) {
      this.wrap.scrollTop = bottom - this.wrap.clientHeight;
    }
  }
}

function buildRow() {
  const cells = {};
  const tds = COLUMNS.map((col) => el('td', { class: col.cls, role: 'cell' }));

  cells.checkbox = el('input', { type: 'checkbox', 'aria-label': 'Select torrent' });
  tds[0].appendChild(cells.checkbox);

  cells.name = el('span', { class: 'label' });
  cells.nameMarks = el('span', { class: 'tag-list' });
  cells.nameCell = el('div', { class: 'name-cell' }, cells.name, cells.nameMarks);
  tds[1].appendChild(cells.nameCell);

  cells.instance = tds[2];
  cells.tracker = tds[3];
  cells.size = tds[4];

  cells.progressFill = el('span');
  cells.progressBar = el('div', { class: 'progress' }, cells.progressFill);
  cells.progressCell = tds[5];
  tds[5].appendChild(cells.progressBar);

  cells.stateDot = el('span', { class: 'state-dot' });
  cells.state = el('span');
  tds[6].append(cells.stateDot, cells.state);

  cells.ratio = tds[7];
  cells.up = tds[8];
  cells.down = tds[9];
  cells.seed = tds[10];
  cells.risk = tds[11];

  const tr = el('tr', { role: 'row' }, tds);
  return { tr, cells };
}

function paintBadges(container, badges) {
  const signature = badges.map((b) => `${b.cls}|${b.text}`).join(',');
  if (container.dataset.sig === signature) return;
  container.dataset.sig = signature;
  container.replaceChildren();
  for (const badge of badges) {
    container.appendChild(el('span', { class: badge.cls, title: badge.title || null }, badge.text));
  }
}

/** Row height comes from CSS so the geometry needs no measurement pass. */
function readRowHeight() {
  const raw = getComputedStyle(document.documentElement).getPropertyValue('--row-height');
  const n = parseInt(raw, 10);
  return Number.isFinite(n) && n > 0 ? n : 34;
}

/** Bind the sortable header cells. */
export function bindSorting(onSort) {
  for (const th of document.querySelectorAll('th.sortable')) {
    th.addEventListener('click', () => onSort(th.dataset.sort));
    th.setAttribute('tabindex', '0');
    th.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onSort(th.dataset.sort); }
    });
  }
}

/** Reflect the active sort in the header, for sighted and AT users alike. */
export function renderSortState(sort) {
  const desc = sort.startsWith('-');
  const field = desc ? sort.slice(1) : sort;
  for (const th of document.querySelectorAll('th.sortable')) {
    if (th.dataset.sort === field) th.setAttribute('aria-sort', desc ? 'descending' : 'ascending');
    else th.removeAttribute('aria-sort');
  }
}
