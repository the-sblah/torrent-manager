// In-memory torrent state. Three inputs mutate it and nothing else:
// a full page fetch, an SSE delta, and an optimistic mark from an action.

import { api } from './api.js';

/** Identity of a torrent, matching the API's own key. */
export const keyOf = (t) => `${t.instance}:${t.hash}`;

class Store {
  constructor() {
    this.items = new Map();     // key -> torrent
    this.order = [];            // keys, in server-provided sort order
    this.filter = {};           // current filter, owned by filters.js
    this.total = 0;
    this.revision = 0;
    this.nextCursor = '';
    this.selection = new Set();
    this.cursorKey = null;      // keyboard row cursor
    this.pending = new Map();   // key -> timeout id for optimistic marks
    this.listeners = new Set();
    this.loading = false;
  }

  /** Subscribe to changes. Returns an unsubscribe function. */
  subscribe(fn) {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  emit(change) {
    for (const fn of this.listeners) fn(change);
  }

  get(key) { return this.items.get(key); }

  list() {
    const out = [];
    for (const key of this.order) {
      const item = this.items.get(key);
      if (item) out.push(item);
    }
    return out;
  }

  /** Replace everything with a fresh page-one fetch. */
  async load(filter) {
    if (filter) this.filter = filter;
    this.loading = true;
    this.emit({ type: 'loading' });
    try {
      const page = await api.get('torrents', this.queryParams());
      this.items.clear();
      this.order = [];
      for (const t of page.items) {
        this.items.set(keyOf(t), t);
        this.order.push(keyOf(t));
      }
      this.total = page.total;
      this.revision = page.revision;
      this.nextCursor = page.next_cursor || '';
      // Selection survives a refilter only where the row still matches.
      for (const key of Array.from(this.selection)) {
        if (!this.items.has(key)) this.selection.delete(key);
      }
      this.emit({ type: 'loaded' });
      return page;
    } finally {
      this.loading = false;
    }
  }

  /** Append the next page. */
  async loadMore() {
    if (!this.nextCursor || this.loading) return;
    this.loading = true;
    try {
      const page = await api.get('torrents', { ...this.queryParams(), cursor: this.nextCursor });
      for (const t of page.items) {
        const key = keyOf(t);
        if (!this.items.has(key)) this.order.push(key);
        this.items.set(key, t);
      }
      this.total = page.total;
      this.nextCursor = page.next_cursor || '';
      this.emit({ type: 'appended' });
    } finally {
      this.loading = false;
    }
  }

  /** Refetch under the current filter, used on a resync event. */
  refetch() { return this.load(); }

  /** Apply an SSE delta: partial fields per torrent, plus removals. */
  applyDelta(delta) {
    const changedKeys = [];
    let structural = false;

    for (const entry of delta.changed || []) {
      const key = `${entry.instance}:${entry.hash}`;
      const existing = this.items.get(key);
      if (!existing) {
        // A torrent that newly matches the filter. Its full row arrives
        // with the next fetch; adding a partial here would render a row
        // with missing columns.
        structural = true;
        continue;
      }
      Object.assign(existing, entry);
      if (this.settles(existing._pending, entry)) this.clearPending(key);
      changedKeys.push(key);
    }

    for (const ref of delta.removed || []) {
      const key = `${ref.instance}:${ref.hash}`;
      if (this.items.delete(key)) {
        this.order = this.order.filter((k) => k !== key);
        this.selection.delete(key);
        this.total = Math.max(0, this.total - 1);
        structural = true;
      }
    }

    if (changedKeys.length) this.emit({ type: 'changed', keys: changedKeys });
    if (structural) this.emit({ type: 'structural' });
  }

  /** Mark rows as awaiting confirmation from their instance. The flag
      never touches real fields: it clears when a delta carries *field*, the
      one the action changes, or after 15 seconds. */
  markPending(keys, field) {
    for (const key of keys) {
      const item = this.items.get(key);
      if (!item) continue;
      item._pending = field || true;
      clearTimeout(this.pending.get(key));
      this.pending.set(key, setTimeout(() => {
        this.clearPending(key);
        this.emit({ type: 'changed', keys: [key] });
      }, 15000));
    }
    this.emit({ type: 'changed', keys: [...keys] });
  }

  /** Whether a delta shows the outcome of an action. Most say only that the
      seeding time moved. An action that changes no field shown has nothing
      better to wait for. */
  settles(pending, entry) {
    return pending === true || pending in entry;
  }

  clearPending(key) {
    const item = this.items.get(key);
    if (item && item._pending) delete item._pending;
    const timer = this.pending.get(key);
    if (timer) { clearTimeout(timer); this.pending.delete(key); }
  }

  // ── Selection ──────────────────────────────────────────────────────────

  toggle(key, selected) {
    const next = selected === undefined ? !this.selection.has(key) : selected;
    if (next) this.selection.add(key); else this.selection.delete(key);
    this.emit({ type: 'selection' });
  }

  selectRange(fromKey, toKey) {
    const a = this.order.indexOf(fromKey);
    const b = this.order.indexOf(toKey);
    if (a < 0 || b < 0) return;
    for (let i = Math.min(a, b); i <= Math.max(a, b); i += 1) {
      this.selection.add(this.order[i]);
    }
    this.emit({ type: 'selection' });
  }

  selectLoaded(selected) {
    if (selected) for (const key of this.order) this.selection.add(key);
    else this.selection.clear();
    this.emit({ type: 'selection' });
  }

  clearSelection() {
    this.selection.clear();
    this.emit({ type: 'selection' });
  }

  /** Selected rows as API targets. Selection is always resolved to
      explicit hashes: a filter that shifts between rendering and
      submitting would act on the wrong torrents. */
  targets() {
    const out = [];
    for (const key of this.selection) {
      const item = this.items.get(key);
      if (item) out.push({ instance: item.instance, hash: item.hash });
    }
    return out;
  }

  /** Every target matching the current filter, not just the loaded page. */
  async allMatchingTargets() {
    const targets = [];
    let cursor = '';
    for (let page = 0; page < 200; page += 1) {
      const res = await api.get('torrents', { ...this.queryParams(), limit: 1000, cursor });
      for (const t of res.items) targets.push({ instance: t.instance, hash: t.hash });
      if (!res.next_cursor) break;
      cursor = res.next_cursor;
    }
    return targets;
  }

  setCursor(key) {
    this.cursorKey = key;
    this.emit({ type: 'cursor' });
  }

  moveCursor(step) {
    if (!this.order.length) return;
    const i = this.cursorKey ? this.order.indexOf(this.cursorKey) : -1;
    const next = Math.max(0, Math.min(this.order.length - 1, i + step));
    this.setCursor(this.order[next]);
    return this.order[next];
  }

  /** Filter converted to query parameters, shared by the fetch and the
      SSE subscription so both see the same set. */
  queryParams() {
    const f = this.filter || {};
    const params = {};
    if (f.q) params.q = f.q;
    if (f.instance) params.instance = f.instance;
    if (f.tracker) params.tracker = f.tracker;
    if (f.group) params.group = f.group;
    if (f.risk) params.risk = f.risk;
    if (f.unregistered) params.unregistered = 'true';
    if (f.cross_seed) params.cross_seed = 'true';
    if (f.stale) params.stale = 'true';
    if (f.public_trackers) params.public_trackers = 'true';
    if (f.single_tracker) params.single_tracker = 'true';
    if (f.content_key) params.content_key = f.content_key;
    if (f.sort) params.sort = f.sort;
    params.limit = f.limit || 300;
    return params;
  }
}

export const store = new Store();
