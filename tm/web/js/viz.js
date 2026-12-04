// Chart primitives: hand-written inline SVG, no charting library.
//
// The palette, mark specs and interaction rules these follow are recorded
// in web/css/viz.css. Two obligations from validating the palette against
// this app's surfaces shape the API here: every distribution bar returns a
// table-view twin alongside the bar, and status colours always travel with
// a glyph and a label.

import { el, fill } from './dom.js';

const SVG = 'http://www.w3.org/2000/svg';

let uid = 0;
const nextID = (prefix) => `${prefix}-${(uid += 1)}`;

/** Create an SVG element with attributes. */
export function svg(tag, attrs = {}, ...children) {
  const node = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    node.setAttribute(key, String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

/** Rough text width, for deciding whether a direct label fits at all.
    Deliberately conservative: a label that would not fit is dropped to the
    legend and the table view rather than clipped. */
export function approxTextWidth(text, fontSize) {
  return String(text).length * fontSize * 0.58;
}

// ── Axis ticks ────────────────────────────────────────────────────────────

const UNITS = [
  { div: 1024 ** 4, unit: 'TiB' },
  { div: 1024 ** 3, unit: 'GiB' },
  { div: 1024 ** 2, unit: 'MiB' },
  { div: 1024, unit: 'KiB' },
  { div: 1, unit: 'B' },
];
const STEPS = [1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000];

/** Byte-axis ticks rounded to clean numbers in a single unit, so the axis
    carries the values that are not directly labelled. */
export function byteAxis(max, targetLines = 4) {
  if (!Number.isFinite(max) || max <= 0) {
    return { ticks: [0, 1], unit: 'B', div: 1, top: 1, label: (v) => `${v} B` };
  }
  const chosen = UNITS.find((u) => max / u.div >= 1) || UNITS[UNITS.length - 1];
  const scaled = max / chosen.div;
  const step = STEPS.find((s) => scaled / s <= targetLines) || STEPS[STEPS.length - 1];

  const ticks = [];
  for (let v = 0; v <= scaled + step * 0.001; v += step) ticks.push(v);
  if (ticks[ticks.length - 1] < scaled) ticks.push(ticks[ticks.length - 1] + step);

  return {
    ticks,
    unit: chosen.unit,
    div: chosen.div,
    top: ticks[ticks.length - 1],
    label: (v) => `${Number.isInteger(v) ? v : v.toFixed(1)} ${chosen.unit}`,
  };
}

// ── Sparkline ─────────────────────────────────────────────────────────────

/** A 12-point sparkline for a stat tile: de-emphasis hue, current period
    in the accent. No axes, no labels — the tile's value is the number. */
export function sparkline(values, { width = 160, height = 28 } = {}) {
  const points = values.slice(-12);
  if (points.length < 2) return null;

  const max = Math.max(...points, 1);
  const stepX = width / (points.length - 1);
  const y = (v) => height - 3 - (v / max) * (height - 6);
  const coords = points.map((v, i) => [i * stepX, y(v)]);
  const d = coords.map(([x, yy], i) => `${i ? 'L' : 'M'}${x.toFixed(1)},${yy.toFixed(1)}`).join(' ');
  const [lastX, lastY] = coords[coords.length - 1];

  return svg('svg', {
    viewBox: `0 0 ${width} ${height}`, preserveAspectRatio: 'none',
    'aria-hidden': 'true', focusable: 'false',
  },
    svg('path', { d, fill: 'none', stroke: 'var(--viz-deemph)', 'stroke-width': 2, 'stroke-linecap': 'round' }),
    svg('circle', { cx: lastX, cy: lastY, r: 2.5, fill: 'var(--seq-450)' }));
}

// ── Stat tile ─────────────────────────────────────────────────────────────

/** A stat tile: label, value, optional delta and trend. */
export function tile({ label, value, delta, deltaDirection, trend, meter }) {
  return el('div', { class: 'tile' },
    el('div', { class: 'tile-label' }, label),
    el('div', { class: 'tile-value' }, value),
    delta ? el('div', { class: `tile-delta ${deltaDirection || ''}` }, delta) : null,
    meter || null,
    trend && trend.length >= 2 ? sparkline(trend) : null);
}

/** A meter: one ratio against a limit. The fill carries severity and the
    track is a lighter step of the same ramp, so state reads across the
    whole bar rather than only where it is filled. */
export function meter(fraction, state) {
  const pct = Math.max(0, Math.min(1, fraction)) * 100;
  return el('div', { class: 'meter', dataset: { state: state || 'ok' } },
    el('div', { class: 'track' }, el('div', { class: 'fill', style: `width:${pct.toFixed(1)}%` })));
}

// ── Distribution bar ──────────────────────────────────────────────────────

/** One stacked bar for part-to-whole, plus the legend and the table view
    that make it readable without relying on colour.
    `slices` is [{ key, label, value, color, glyph }] in fixed order. */
export function distribution(slices, { total, valueLabel = (v) => String(v), width = 720, height = 24 } = {}) {
  const present = slices.filter((s) => s.value > 0);
  const sum = total !== undefined ? total : present.reduce((n, s) => n + s.value, 0);

  const bar = svg('svg', {
    viewBox: `0 0 ${width} ${height}`, preserveAspectRatio: 'none',
    role: 'img', 'aria-label': present.map((s) => `${s.label}: ${s.value}`).join(', ') || 'no data',
  });

  if (sum > 0) {
    // A rounded clip on the whole bar gives the outer data-ends their 4px
    // radius while internal joins stay square, without stroking anything.
    const clip = nextID('dist-clip');
    bar.appendChild(svg('defs', {},
      svg('clipPath', { id: clip }, svg('rect', { x: 0, y: 0, width, height, rx: 4 }))));

    const group = svg('g', { 'clip-path': `url(#${clip})` });
    let x = 0;
    present.forEach((slice, i) => {
      const w = (slice.value / sum) * width;
      // A 2px surface gap separates touching fills. The last segment keeps
      // its full width so the bar ends flush.
      const drawn = i === present.length - 1 ? w : Math.max(0, w - 2);
      group.appendChild(svg('rect', {
        x, y: 0, width: drawn, height, fill: slice.color,
      }));

      // Direct labels are mandatory relief for the sub-3:1 light slots, but
      // only where the text actually fits with padding: a clipped label is
      // worse than none, and the table view keeps every value reachable.
      const text = valueLabel(slice.value);
      if (drawn >= approxTextWidth(text, 11) + 16) {
        group.appendChild(svg('text', {
          x: x + drawn / 2, y: height / 2 + 4,
          'text-anchor': 'middle', 'font-size': 11, 'font-weight': 600,
          fill: readableInk(slice.color),
        }, text));
      }
      x += w;
    });
    bar.appendChild(group);
  }

  const legend = el('div', { class: 'dist-legend' },
    slices.map((slice) => el('div', { class: 'item' },
      // Status slices carry a glyph as well as the swatch, so colour is
      // never the only channel.
      slice.glyph ? el('span', { class: 'glyph', style: `color:${slice.color}`, 'aria-hidden': 'true' }, slice.glyph) : null,
      el('span', { class: 'swatch', style: `background:${slice.color}` }),
      el('span', {}, slice.label),
      el('span', { class: 'count' }, valueLabel(slice.value)))));

  return el('div', { class: 'dist' },
    bar,
    legend,
    tableView('Show as a table', ['Class', 'Count', 'Share'],
      slices.map((s) => [
        s.label,
        valueLabel(s.value),
        sum > 0 ? `${((s.value / sum) * 100).toFixed(1)}%` : '—',
      ])));
}

/** White or ink, by the fill's luminance, for a label set inside a fill. */
function readableInk(color) {
  const probe = document.createElement('span');
  probe.style.color = color;
  document.body.appendChild(probe);
  const rgb = getComputedStyle(probe).color.match(/\d+/g) || [0, 0, 0];
  probe.remove();
  const [r, g, b] = rgb.map(Number).map((c) => {
    const s = c / 255;
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.45 ? '#0b0b0b' : '#ffffff';
}

/** The table-view twin every chart ships, so no value is gated behind a
    hover. */
export function tableView(summary, headers, rows) {
  return el('details', { class: 'table-view' },
    el('summary', {}, summary),
    el('table', { class: 'grid' },
      el('thead', {}, el('tr', {}, headers.map((h, i) =>
        el('th', { class: i ? 'num' : null }, h)))),
      el('tbody', {}, rows.map((row) => el('tr', {}, row.map((cell, i) =>
        el('td', { class: i ? 'num' : null }, cell)))))));
}

// ── Time-series chart ─────────────────────────────────────────────────────

const M = { top: 12, right: 60, bottom: 22, left: 52 };

/** An area+line chart of one or more series on one shared axis, with a
    crosshair, a tooltip, endpoint labels and a table view.
    Series share the axis, so they must share a unit. One series draws an
    area and needs no legend; several draw lines only, in categorical
    slots, with a legend.
    `series` is [{ key, label, points: [{ t, value }] }] with t in unix
    seconds; every series carries the same timestamps. */
export function timeSeries(series, { height = 190, title, valueLabel, timeLabel, tableLabel = 'Show as a table' } = {}) {
  const root = el('div', { class: 'chart' });
  const tooltip = el('div', { class: 'chart-tooltip', hidden: true });
  const points = series[0].points;
  const single = series.length === 1;
  const colourOf = (i) => (single ? 'var(--seq-450)' : `var(--series-${i + 1})`);

  if (points.length < 2) {
    return el('div', {},
      el('p', { class: 'hint' },
        'Not enough history yet. The hourly rollup runs on the hour, so this fills in as the instance keeps polling.'));
  }

  const draw = (width) => {
    const plotW = Math.max(120, width - M.left - M.right);
    const plotH = height - M.top - M.bottom;
    const max = Math.max(...series.flatMap((s) => s.points.map((p) => p.value)));
    const axis = byteAxis(max);
    const top = axis.top * axis.div;

    const x = (i) => M.left + (points.length === 1 ? 0 : (i / (points.length - 1)) * plotW);
    const y = (v) => M.top + plotH - (top > 0 ? (v / top) * plotH : 0);
    const base = M.top + plotH;

    const drawn = series.map((s, n) => {
      const coords = s.points.map((p, i) => [x(i), y(p.value)]);
      const line = coords.map(([px, py], i) => `${i ? 'L' : 'M'}${px.toFixed(1)},${py.toFixed(1)}`).join(' ');
      const area = `M${coords[0][0].toFixed(1)},${base} ${line.slice(1)} L${coords[coords.length - 1][0].toFixed(1)},${base} Z`;
      return { s, n, coords, line, area, colour: colourOf(n) };
    });

    // End labels sit at their line's last value, pushed apart when two
    // would overlap.
    const ends = drawn
      .map((d) => ({ d, y: d.coords[d.coords.length - 1][1] }))
      .sort((a, b) => a.y - b.y);
    for (let i = 1; i < ends.length; i += 1) {
      ends[i].y = Math.max(ends[i].y, ends[i - 1].y + 12);
    }

    const grid = svg('g', { class: 'grid' },
      axis.ticks.map((t) => svg('line', {
        x1: M.left, x2: M.left + plotW,
        y1: y(t * axis.div), y2: y(t * axis.div),
      })));
    const yTicks = svg('g', {},
      axis.ticks.map((t) => svg('text', {
        class: 'tick', x: M.left - 6, y: y(t * axis.div) + 3, 'text-anchor': 'end',
      }, axis.label(t))));

    // First, middle and last only: an x label per hour would collide.
    const xIndexes = [0, Math.floor((points.length - 1) / 2), points.length - 1];
    const xTicks = svg('g', {},
      xIndexes.map((i, n) => svg('text', {
        class: 'tick', x: x(i), y: height - 6,
        'text-anchor': n === 0 ? 'start' : n === 2 ? 'end' : 'middle',
      }, timeLabel(points[i].t))));

    const crosshair = svg('line', { class: 'crosshair', y1: M.top, y2: base, x1: 0, x2: 0, opacity: 0 });
    const cursors = drawn.map((d) => svg('circle', {
      class: 'end-dot', r: 4, cx: 0, cy: 0, opacity: 0, style: `fill: ${d.colour}`,
    }));

    const summary = series.map((s) => {
      const peak = Math.max(...s.points.map((p) => p.value));
      return `${s.label}: peak ${valueLabel(peak)}, latest ${valueLabel(s.points[s.points.length - 1].value)}`;
    }).join('; ');

    const chart = svg('svg', {
      viewBox: `0 0 ${width} ${height}`, width: '100%', height,
      role: 'img',
      'aria-label': `${title}. ${summary}.`,
    },
      grid, yTicks, xTicks,
      svg('g', { class: 'axis' }, svg('line', { x1: M.left, x2: M.left + plotW, y1: base, y2: base })),
      single ? svg('path', { class: 'area', d: drawn[0].area }) : null,
      drawn.map((d) => svg('path', { class: 'line', d: d.line, style: `stroke: ${d.colour}` })),
      crosshair,
      // The endpoints are the direct labels; the axis carries the rest.
      drawn.map((d) => {
        const [endX, endY] = d.coords[d.coords.length - 1];
        return svg('circle', { class: 'end-dot', cx: endX, cy: endY, r: 4, style: `fill: ${d.colour}` });
      }),
      ends.map(({ d, y: labelY }) => svg('text', {
        class: 'end-label', x: d.coords[d.coords.length - 1][0] + 8, y: labelY + 4,
      }, valueLabel(d.s.points[d.s.points.length - 1].value))),
      cursors,
      svg('rect', {
        class: 'hit', x: M.left, y: M.top, width: plotW, height: plotH,
      }));

    // The crosshair finds the X: readers aim at an hour, never at a 2px
    // line, so the pointer only has to be closest.
    const nearest = (clientX) => {
      const box = chart.getBoundingClientRect();
      const ratio = (clientX - box.left) / box.width;
      const px = ratio * width;
      let best = 0;
      let bestDist = Infinity;
      drawn[0].coords.forEach(([cx], i) => {
        const d = Math.abs(cx - px);
        if (d < bestDist) { bestDist = d; best = i; }
      });
      return best;
    };

    const show = (i) => {
      const cx = drawn[0].coords[i][0];
      crosshair.setAttribute('x1', cx);
      crosshair.setAttribute('x2', cx);
      crosshair.setAttribute('opacity', 1);
      drawn.forEach((d, n) => {
        cursors[n].setAttribute('cx', cx);
        cursors[n].setAttribute('cy', d.coords[i][1]);
        cursors[n].setAttribute('opacity', 1);
      });

      if (single) {
        fill(tooltip,
          el('div', { class: 'value' }, valueLabel(points[i].value)),
          el('div', { class: 'when' },
            el('span', { class: 'key', 'aria-hidden': 'true' }), timeLabel(points[i].t, true)));
      } else {
        fill(tooltip,
          drawn.map((d) => el('div', { class: 'row' },
            el('span', { class: 'swatch', style: `background: ${d.colour}`, 'aria-hidden': 'true' }),
            d.s.label,
            el('b', {}, valueLabel(d.s.points[i].value)))),
          el('div', { class: 'when' }, timeLabel(points[i].t, true)));
      }
      tooltip.hidden = false;

      const topY = Math.min(...drawn.map((d) => d.coords[i][1]));
      const box = chart.getBoundingClientRect();
      const left = (cx / width) * box.width;
      tooltip.style.left = `${Math.min(Math.max(left + 12, 0), box.width - 160)}px`;
      tooltip.style.top = `${Math.max((topY / height) * box.height - 12, 0)}px`;
      root.dataset.index = String(i);
    };
    const hide = () => {
      crosshair.setAttribute('opacity', 0);
      cursors.forEach((c) => c.setAttribute('opacity', 0));
      tooltip.hidden = true;
    };

    chart.addEventListener('pointermove', (e) => show(nearest(e.clientX)));
    chart.addEventListener('pointerleave', hide);
    // Keyboard focus shows the same detail as hover.
    root.addEventListener('focus', () => show(points.length - 1));
    root.addEventListener('blur', hide);
    root.addEventListener('keydown', (e) => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      const current = Number(root.dataset.index || points.length - 1);
      show(Math.max(0, Math.min(points.length - 1, current + (e.key === 'ArrowRight' ? 1 : -1))));
    });

    return chart;
  };

  root.tabIndex = 0;
  root.appendChild(draw(720));
  root.appendChild(tooltip);

  // Re-render at the real width rather than stretching text with a
  // non-uniform viewBox.
  const observer = new ResizeObserver((entries) => {
    const width = Math.round(entries[0].contentRect.width);
    if (width < 80 || width === root.dataset.width) return;
    root.dataset.width = String(width);
    const next = draw(width);
    root.replaceChildren(next, tooltip);
  });
  observer.observe(root);

  const legend = single ? null : el('div', { class: 'series-legend' },
    series.map((s, n) => el('span', { class: 'series-key' },
      el('span', { class: 'swatch', style: `background: ${colourOf(n)}`, 'aria-hidden': 'true' }),
      s.label)));

  return el('div', {}, legend, root,
    tableView(tableLabel, ['Hour', ...series.map((s) => s.label)],
      points.map((p, i) => [timeLabel(p.t, true), ...series.map((s) => valueLabel(s.points[i].value))]).reverse()));
}

// ── Stacked bars over time ────────────────────────────────────────────────

/** One bar per hour, stacked by series, for part-to-whole over time.
    `series` is [{ label, colour, points: [{ t, value }] }], every series
    aligned on the same hours, bottom series first. */
export function stackedBars(series, { height = 190, title, valueLabel, timeLabel, tableLabel = 'Show as a table' } = {}) {
  const root = el('div', { class: 'chart' });
  const tooltip = el('div', { class: 'chart-tooltip', hidden: true });
  const hours = series.length ? series[0].points.map((p) => p.t) : [];

  if (hours.length < 2) {
    return el('div', {},
      el('p', { class: 'hint' },
        'Not enough history yet. The hourly rollup runs on the hour, so this fills in as the instance keeps polling.'));
  }

  const totals = hours.map((_, i) => series.reduce((n, s) => n + s.points[i].value, 0));

  const draw = (width) => {
    const plotW = Math.max(120, width - M.left - M.right);
    const plotH = height - M.top - M.bottom;
    const axis = byteAxis(Math.max(...totals));
    const top = axis.top * axis.div;
    const y = (v) => M.top + plotH - (top > 0 ? (v / top) * plotH : 0);
    const base = M.top + plotH;

    const slot = plotW / hours.length;
    // A 1px gap between bars while they are wide enough to keep one.
    const barW = slot > 4 ? slot - 1 : slot;
    const x = (i) => M.left + i * slot;

    const grid = svg('g', { class: 'grid' },
      axis.ticks.map((t) => svg('line', {
        x1: M.left, x2: M.left + plotW,
        y1: y(t * axis.div), y2: y(t * axis.div),
      })));
    const yTicks = svg('g', {},
      axis.ticks.map((t) => svg('text', {
        class: 'tick', x: M.left - 6, y: y(t * axis.div) + 3, 'text-anchor': 'end',
      }, axis.label(t))));

    const xIndexes = [0, Math.floor((hours.length - 1) / 2), hours.length - 1];
    const xTicks = svg('g', {},
      xIndexes.map((i, n) => svg('text', {
        class: 'tick', x: x(i) + barW / 2, y: height - 6,
        'text-anchor': n === 0 ? 'start' : n === 2 ? 'end' : 'middle',
      }, timeLabel(hours[i]))));

    const bars = hours.map((_, i) => {
      let acc = 0;
      return svg('g', { class: 'stack' }, series.map((s) => {
        const v = s.points[i].value;
        if (v <= 0) return null;
        const y0 = y(acc);
        acc += v;
        return svg('rect', {
          x: x(i), y: y(acc), width: barW, height: Math.max(0, y0 - y(acc)), fill: s.colour,
        });
      }));
    });

    const highlight = svg('rect', {
      class: 'stack-highlight', x: 0, y: M.top, width: barW, height: plotH, opacity: 0,
    });

    const chart = svg('svg', {
      viewBox: `0 0 ${width} ${height}`, width: '100%', height,
      role: 'img',
      'aria-label': `${title}. ${series.map((s) => `${s.label}: ${valueLabel(s.points.reduce((n, p) => n + p.value, 0))}`).join('; ')}.`,
    },
      grid, yTicks, xTicks, highlight, bars,
      svg('g', { class: 'axis' }, svg('line', { x1: M.left, x2: M.left + plotW, y1: base, y2: base })),
      svg('rect', { class: 'hit', x: M.left, y: M.top, width: plotW, height: plotH }));

    const nearest = (clientX) => {
      const box = chart.getBoundingClientRect();
      const px = ((clientX - box.left) / box.width) * width;
      return Math.max(0, Math.min(hours.length - 1, Math.floor((px - M.left) / slot)));
    };

    const show = (i) => {
      highlight.setAttribute('x', x(i));
      highlight.setAttribute('opacity', 1);
      // Top of the stack first, matching the order the eye reads the bar.
      const rows = series.slice().reverse().filter((s) => s.points[i].value > 0);
      fill(tooltip,
        rows.map((s) => el('div', { class: 'row' },
          el('span', { class: 'swatch', style: `background: ${s.colour}`, 'aria-hidden': 'true' }),
          s.label,
          el('b', {}, valueLabel(s.points[i].value)))),
        el('div', { class: 'row total' }, 'Total', el('b', {}, valueLabel(totals[i]))),
        el('div', { class: 'when' }, timeLabel(hours[i], true)));
      tooltip.hidden = false;

      const box = chart.getBoundingClientRect();
      const left = ((x(i) + barW) / width) * box.width;
      tooltip.style.left = `${Math.min(Math.max(left + 12, 0), box.width - 200)}px`;
      tooltip.style.top = `${Math.max((y(totals[i]) / height) * box.height - 12, 0)}px`;
      root.dataset.index = String(i);
    };
    const hide = () => {
      highlight.setAttribute('opacity', 0);
      tooltip.hidden = true;
    };

    chart.addEventListener('pointermove', (e) => show(nearest(e.clientX)));
    chart.addEventListener('pointerleave', hide);
    root.addEventListener('focus', () => show(hours.length - 1));
    root.addEventListener('blur', hide);
    root.addEventListener('keydown', (e) => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      const current = Number(root.dataset.index || hours.length - 1);
      show(Math.max(0, Math.min(hours.length - 1, current + (e.key === 'ArrowRight' ? 1 : -1))));
    });

    return chart;
  };

  root.tabIndex = 0;
  root.appendChild(draw(720));
  root.appendChild(tooltip);

  const observer = new ResizeObserver((entries) => {
    const width = Math.round(entries[0].contentRect.width);
    if (width < 80 || String(width) === root.dataset.width) return;
    root.dataset.width = String(width);
    root.replaceChildren(draw(width), tooltip);
  });
  observer.observe(root);

  const legend = el('div', { class: 'series-legend' },
    series.map((s) => el('span', { class: 'series-key' },
      el('span', { class: 'swatch', style: `background: ${s.colour}`, 'aria-hidden': 'true' }),
      s.label)));

  return el('div', {}, legend, root,
    tableView(tableLabel, ['Hour', ...series.map((s) => s.label), 'Total'],
      hours.map((t, i) => [
        timeLabel(t, true),
        ...series.map((s) => valueLabel(s.points[i].value)),
        valueLabel(totals[i]),
      ]).reverse()));
}

// ── Ratio over time ───────────────────────────────────────────────────────

const RATIO_STEPS = [0.05, 0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000];

/** Linear ticks from 0 to a clean value above ``max``. */
export function ratioAxis(max, targetLines = 4) {
  const top = Math.max(max, 0.1);
  const step = RATIO_STEPS.find((s) => top / s <= targetLines) || RATIO_STEPS[RATIO_STEPS.length - 1];
  const ticks = [];
  for (let v = 0; v <= top + step * 0.001; v += step) ticks.push(Number(v.toFixed(4)));
  if (ticks[ticks.length - 1] < top) ticks.push(Number((ticks[ticks.length - 1] + step).toFixed(4)));
  const digits = step < 0.1 ? 2 : step < 1 ? 1 : 0;
  return { ticks, top: ticks[ticks.length - 1], label: (v) => v.toFixed(digits) };
}

/** One tracker's ratio over time, as its site reported it: a line on a
    real time axis (readings are daily, and a missed day is a gap in time,
    not a skipped step), with the required ratio as a dashed reference.
    `points` is [{ t, value, required }] with t in unix seconds, oldest
    first. `compact` is the small-multiple form: shorter, fewer ticks. */
export function ratioChart(points, {
  height = 190, compact = false, timeLabel, name = 'Ratio', tableLabel = 'Show as a table',
} = {}) {
  const data = points.filter((p) => p.value !== null && p.value !== undefined);
  if (data.length < 2) {
    return el('p', { class: 'hint' }, data.length
      ? `One reading so far (${data[0].value.toFixed(2)}): the line starts with the next one.`
      : 'No reading with a ratio yet.');
  }
  const required = [...data].reverse().find((p) => p.required)?.required || 0;
  const margin = compact
    ? { top: 8, right: 44, bottom: 16, left: 34 }
    : { top: 12, right: 60, bottom: 22, left: 44 };
  const root = el('div', { class: 'chart' });
  const tooltip = el('div', { class: 'chart-tooltip', hidden: true });

  const draw = (width) => {
    const plotW = Math.max(80, width - margin.left - margin.right);
    const plotH = height - margin.top - margin.bottom;
    const axis = ratioAxis(Math.max(...data.map((p) => p.value), required) * 1.05, compact ? 2 : 4);
    const t0 = data[0].t;
    const span = Math.max(1, data[data.length - 1].t - t0);
    const x = (t) => margin.left + ((t - t0) / span) * plotW;
    const y = (v) => margin.top + plotH - (v / axis.top) * plotH;
    const base = margin.top + plotH;

    const coords = data.map((p) => [x(p.t), y(p.value)]);
    const line = coords.map(([px, py], i) => `${i ? 'L' : 'M'}${px.toFixed(1)},${py.toFixed(1)}`).join(' ');
    const area = `M${coords[0][0].toFixed(1)},${base} ${line.slice(1)} L${coords[coords.length - 1][0].toFixed(1)},${base} Z`;
    const [endX, endY] = coords[coords.length - 1];
    const latest = data[data.length - 1].value;
    const below = required && latest < required;

    const xIndexes = compact ? [0, data.length - 1] : [0, Math.floor((data.length - 1) / 2), data.length - 1];
    const crosshair = svg('line', { class: 'crosshair', y1: margin.top, y2: base, x1: 0, x2: 0, opacity: 0 });
    const cursor = svg('circle', { class: 'end-dot', r: 4, cx: 0, cy: 0, opacity: 0 });
    const chart = svg('svg', {
      viewBox: `0 0 ${width} ${height}`, width: '100%', height,
      role: 'img',
      'aria-label': `${name}: ${latest.toFixed(2)} now, from ${data[0].value.toFixed(2)} `
        + `${timeLabel(data[0].t, true)}${required ? `; ${required} required` : ''}.`,
    },
      svg('g', { class: 'grid' }, axis.ticks.map((t) => svg('line', {
        x1: margin.left, x2: margin.left + plotW, y1: y(t), y2: y(t),
      }))),
      svg('g', {}, axis.ticks.map((t) => svg('text', {
        class: 'tick', x: margin.left - 6, y: y(t) + 3, 'text-anchor': 'end',
      }, axis.label(t)))),
      svg('g', {}, [...new Set(xIndexes)].map((i, n, all) => svg('text', {
        class: 'tick', x: coords[i][0], y: height - 4,
        'text-anchor': n === 0 ? 'start' : n === all.length - 1 ? 'end' : 'middle',
      }, timeLabel(data[i].t)))),
      svg('g', { class: 'axis' }, svg('line', { x1: margin.left, x2: margin.left + plotW, y1: base, y2: base })),
      required
        ? svg('g', { class: 'reference' },
          svg('line', { x1: margin.left, x2: margin.left + plotW, y1: y(required), y2: y(required) }),
          compact ? null : svg('text', { x: margin.left + 4, y: y(required) - 4 }, `required ${required}`))
        : null,
      svg('path', { class: 'area', d: area }),
      svg('path', { class: 'line', d: line }),
      crosshair,
      svg('circle', { class: below ? 'end-dot below' : 'end-dot', cx: endX, cy: endY, r: 4 }),
      svg('text', { class: 'end-label', x: endX + 8, y: endY + 4 }, latest.toFixed(2)),
      cursor,
      svg('rect', { class: 'hit', x: margin.left, y: margin.top, width: plotW, height: plotH }));

    const nearest = (clientX) => {
      const box = chart.getBoundingClientRect();
      const px = ((clientX - box.left) / box.width) * width;
      let best = 0;
      coords.forEach(([cx], i) => { if (Math.abs(cx - px) < Math.abs(coords[best][0] - px)) best = i; });
      return best;
    };
    const show = (i) => {
      const [cx, cy] = coords[i];
      for (const [k, v] of [['x1', cx], ['x2', cx], ['opacity', 1]]) crosshair.setAttribute(k, v);
      for (const [k, v] of [['cx', cx], ['cy', cy], ['opacity', 1]]) cursor.setAttribute(k, v);
      fill(tooltip,
        el('div', { class: 'value' }, data[i].value.toFixed(2)),
        el('div', { class: 'when' }, timeLabel(data[i].t, true)));
      tooltip.hidden = false;
      const box = chart.getBoundingClientRect();
      tooltip.style.left = `${Math.min(Math.max((cx / width) * box.width + 12, 0), box.width - 140)}px`;
      tooltip.style.top = `${Math.max((cy / height) * box.height - 12, 0)}px`;
      root.dataset.index = String(i);
    };
    const hide = () => {
      crosshair.setAttribute('opacity', 0);
      cursor.setAttribute('opacity', 0);
      tooltip.hidden = true;
    };
    chart.addEventListener('pointermove', (e) => show(nearest(e.clientX)));
    chart.addEventListener('pointerleave', hide);
    root.onfocus = () => show(data.length - 1);
    root.onblur = hide;
    root.onkeydown = (e) => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      const current = Number(root.dataset.index || data.length - 1);
      show(Math.max(0, Math.min(data.length - 1, current + (e.key === 'ArrowRight' ? 1 : -1))));
    };
    return chart;
  };

  root.tabIndex = 0;
  root.appendChild(draw(compact ? 320 : 720));
  root.appendChild(tooltip);
  const observer = new ResizeObserver((entries) => {
    const width = Math.round(entries[0].contentRect.width);
    if (width < 80 || String(width) === root.dataset.width) return;
    root.dataset.width = String(width);
    root.replaceChildren(draw(width), tooltip);
  });
  observer.observe(root);

  return el('div', { class: 'viz' }, root,
    tableView(tableLabel, ['Read', 'Ratio', 'Required'],
      data.slice().reverse().map((p) => [timeLabel(p.t, true), p.value.toFixed(2), p.required ? String(p.required) : '—'])));
}

// ── Ratios of every tracker, on one log scale ─────────────────────────────

const SLOTS = 5;
const LOG_STEPS = [1, 2, 5];

/** Log ticks — 0.1, 0.2, 0.5, 1, 2, 5… — spanning [lo, hi], thinned to
    powers of ten (and 1) when the span is wide. */
export function logAxis(lo, hi) {
  const ticks = [];
  for (let exp = Math.floor(Math.log10(lo)) - 1; exp <= Math.ceil(Math.log10(hi)) + 1; exp += 1) {
    for (const m of LOG_STEPS) {
      const v = Number((m * 10 ** exp).toPrecision(3));
      if (v >= lo && v <= hi) ticks.push(v);
    }
  }
  const shown = ticks.length > 7 ? ticks.filter((v) => Math.log10(v) % 1 === 0) : ticks;
  return shown.length ? shown : [lo, hi];
}

const ratioLabel = (v) => (v >= 10 ? v.toFixed(0) : v >= 1 ? v.toFixed(1).replace(/\.0$/, '') : String(v));

/** Every tracker's ratio over time, one line each, on a log scale: ratios
    run from below 1 to the hundreds, and a linear axis would flatten most
    of them against the floor.

    `series` is [{ key, name, required, points: [{ t, value }] }], points
    oldest first, each drawn as a dot. Points of different series meant to
    be read together share their t: the tooltip gives the ones at the
    nearest t. At most five lines are coloured — the categorical slots
    are never cycled — the rest drawn in the de-emphasis grey: by default
    the five with the lowest ratio now, the ones worth watching; the legend
    picks others. A ratio of 0 has no place on a log scale and is left out
    of the line. */
export function ratioLines(series, { height = 240, timeLabel, tableLabel = 'Show as a table' } = {}) {
  const lines = series
    .map((s) => ({ ...s, data: s.points.filter((p) => p.value > 0) }))
    .filter((s) => s.data.length);
  if (!lines.length) return el('p', { class: 'hint' }, 'No reading with a ratio yet.');
  const latest = (s) => s.data[s.data.length - 1].value;
  const below = (s) => s.required && latest(s) < s.required;

  // The picked lines, in the order they were picked: a sixth releases the
  // first.
  let picked = lines.slice().sort((a, b) => latest(a) - latest(b)).slice(0, SLOTS).map((s) => s.key);
  let hovered = null;

  const root = el('div', { class: 'viz ratio-lines' });
  const chartBox = el('div', { class: 'chart', tabIndex: 0 });
  const tooltip = el('div', { class: 'chart-tooltip', hidden: true });
  const legend = el('div', { class: 'ratio-legend', role: 'group', 'aria-label': 'Trackers' });
  const margin = { top: 12, right: 16, bottom: 22, left: 40 };

  const values = lines.flatMap((s) => s.data.map((p) => p.value));
  const lo = Math.max(0.01, Math.min(...values) / 1.3);
  const hi = Math.max(lo * 10, Math.max(...values) * 1.3);
  const t0 = Math.min(...lines.map((s) => s.data[0].t));
  const t1 = Math.max(...lines.map((s) => s.data[s.data.length - 1].t));
  const ticks = logAxis(lo, hi);

  const colourOf = (s) => {
    const slot = picked.indexOf(s.key);
    return slot >= 0 ? `var(--series-${slot + 1})` : 'var(--viz-deemph)';
  };

  let width = 720;
  const draw = () => {
    const plotW = Math.max(120, width - margin.left - margin.right);
    const plotH = height - margin.top - margin.bottom;
    const x = (t) => margin.left + (t1 > t0 ? ((t - t0) / (t1 - t0)) * plotW : plotW);
    const y = (v) => margin.top + plotH * (1 - (Math.log(v) - Math.log(lo)) / (Math.log(hi) - Math.log(lo)));
    const base = margin.top + plotH;
    // Grey first, coloured on top, the hovered one last.
    const order = lines.slice().sort((a, b) => {
      const rank = (s) => (s.key === hovered ? 2 : picked.includes(s.key) ? 1 : 0);
      return rank(a) - rank(b);
    });
    const crosshair = svg('line', { class: 'crosshair', y1: margin.top, y2: base, x1: 0, x2: 0, opacity: 0 });
    const chart = svg('svg', {
      viewBox: `0 0 ${width} ${height}`, width: '100%', height, role: 'img',
      'aria-label': `Ratio of ${lines.length} trackers on their sites, on a log scale: `
        + lines.map((s) => `${s.name} ${latest(s).toFixed(2)}`).join(', ') + '.',
    },
      svg('g', { class: 'grid' }, ticks.map((v) => svg('line', {
        x1: margin.left, x2: margin.left + plotW, y1: y(v), y2: y(v),
        class: v === 1 ? 'unity' : null,
      }))),
      svg('g', {}, ticks.map((v) => svg('text', {
        class: 'tick', x: margin.left - 6, y: y(v) + 3, 'text-anchor': 'end',
      }, ratioLabel(v)))),
      svg('g', {}, [t0, t1].map((t, i) => svg('text', {
        class: 'tick', x: x(t), y: height - 4, 'text-anchor': i ? 'end' : 'start',
      }, timeLabel(t)))),
      svg('g', { class: 'axis' }, svg('line', { x1: margin.left, x2: margin.left + plotW, y1: base, y2: base })),
      order.map((s) => {
        const d = s.data.map((p, i) => `${i ? 'L' : 'M'}${x(p.t).toFixed(1)},${y(p.value).toFixed(1)}`).join(' ');
        const strong = picked.includes(s.key) || s.key === hovered;
        const last = s.data.length - 1;
        return svg('g', { 'data-series': s.key, class: strong ? 'series strong' : 'series' },
          svg('path', { class: 'multi-line', d, style: `stroke: ${colourOf(s)}` }),
          s.data.map((p, i) => svg('circle', {
            class: i === last ? 'multi-dot' : 'multi-point',
            cx: x(p.t).toFixed(1),
            cy: y(p.value).toFixed(1),
            r: i === last ? (strong ? 3.5 : 2.5) : (strong ? 2 : 1.5),
            'data-t': p.t,
            style: `fill: ${colourOf(s)}`,
          })));
      }),
      crosshair,
      svg('rect', { class: 'hit', x: margin.left, y: margin.top, width: plotW, height: plotH }));

    // Every t a point is at, to snap the pointer to.
    const times = [...new Set(lines.flatMap((s) => s.data.map((p) => p.t)))].sort((a, b) => a - b);
    const at = (t) => lines
      .map((s) => {
        const p = s.data.find((q) => q.t === t);
        return p ? { s, v: p.value } : null;
      })
      .filter(Boolean)
      .sort((a, b) => b.v - a.v);
    const marked = [];
    const mark = (t) => {
      marked.splice(0).forEach((dot) => dot.classList.remove('at'));
      if (t === null) return;
      chart.querySelectorAll(`circle[data-t="${t}"]`).forEach((dot) => {
        dot.classList.add('at');
        marked.push(dot);
      });
    };
    const show = (clientX) => {
      const box = chart.getBoundingClientRect();
      const px = ((clientX - box.left) / box.width) * width;
      const pointer = t0 + ((px - margin.left) / plotW) * (t1 - t0);
      let t = times[0];
      for (const u of times) if (Math.abs(u - pointer) < Math.abs(t - pointer)) t = u;
      crosshair.setAttribute('x1', x(t));
      crosshair.setAttribute('x2', x(t));
      crosshair.setAttribute('opacity', 1);
      mark(t);
      const rows = at(t).slice(0, 10);
      fill(tooltip,
        el('div', { class: 'when' }, timeLabel(t)),
        rows.map(({ s, v }) => el('div', { class: 'row' },
          el('span', { class: 'swatch', style: `background: ${colourOf(s)}` }),
          el('span', {}, s.name), el('b', {}, v.toFixed(2)))));
      tooltip.hidden = !rows.length;
      tooltip.style.left = `${Math.min(Math.max((x(t) / width) * box.width + 12, 0), box.width - 200)}px`;
      tooltip.style.top = '8px';
    };
    chart.addEventListener('pointermove', (e) => show(e.clientX));
    chart.addEventListener('pointerleave', () => {
      crosshair.setAttribute('opacity', 0);
      mark(null);
      tooltip.hidden = true;
    });
    return chart;
  };

  const drawLegend = () => {
    fill(legend, lines.slice().sort((a, b) => a.name.localeCompare(b.name)).map((s) => {
      const on = picked.includes(s.key);
      const item = el('button', {
        type: 'button', class: 'ratio-key', 'aria-pressed': on ? 'true' : 'false', 'data-series': s.key,
        title: on ? 'Coloured on the chart' : 'Colour it on the chart',
      },
        el('span', { class: 'swatch', style: `background: ${colourOf(s)}` }),
        el('span', { class: 'name' }, s.name),
        el('b', {}, latest(s).toFixed(2)),
        below(s) ? el('span', { class: 'needs' }, `▲ needs ${s.required}`) : null);
      item.addEventListener('click', () => {
        picked = on ? picked.filter((k) => k !== s.key) : [...picked, s.key].slice(-SLOTS);
        render();
      });
      // Highlighted in place: redrawing under a moving pointer would drop
      // the events it is about to send the chart.
      item.addEventListener('pointerenter', () => highlight(s.key));
      item.addEventListener('pointerleave', () => highlight(null));
      return item;
    }));
  };

  const highlight = (key) => {
    hovered = key;
    for (const group of chartBox.querySelectorAll('g.series')) {
      group.classList.toggle('hovered', group.dataset.series === key);
      // On top of the others while highlighted.
      if (group.dataset.series === key) group.parentNode.appendChild(group);
    }
  };

  const render = (withLegend = true) => {
    chartBox.replaceChildren(draw(), tooltip);
    if (withLegend) drawLegend();
  };
  render();
  const observer = new ResizeObserver((entries) => {
    const next = Math.round(entries[0].contentRect.width);
    if (next < 80 || next === width) return;
    width = next;
    render(false);
  });
  observer.observe(chartBox);

  const zeros = series.filter((s) => s.points.some((p) => p.value === 0)).map((s) => s.name);
  // append() writes a null as "null": only what there is.
  root.append(...[chartBox, legend,
    zeros.length
      ? el('p', { class: 'hint' }, `A ratio of 0 cannot sit on a log scale; left out for ${zeros.join(', ')}.`)
      : null].filter(Boolean),
    tableView(tableLabel, ['Tracker', 'Now', 'Lowest', 'Highest', 'Required'],
      lines.slice().sort((a, b) => a.name.localeCompare(b.name)).map((s) => {
        const vs = s.data.map((p) => p.value);
        return [s.name, latest(s).toFixed(2), Math.min(...vs).toFixed(2), Math.max(...vs).toFixed(2),
          s.required ? String(s.required) : '—'];
      })));
  return root;
}
