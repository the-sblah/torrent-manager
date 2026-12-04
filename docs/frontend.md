# Frontend

No Node.js. No bundler. No transpiler. No `package.json`. The files in `tm/web/` are
served to the browser byte-for-byte as they are committed, shipped inside the wheel as
package data.

This is a hard constraint, not a preference to be traded away later: a contributor with
only the project's own toolchain must be able to edit the UI, and an installed copy must
need nothing beside it. Everything below follows from it.

## What that costs, and why it's affordable

Modern browsers make the usual reasons for a build step optional:

- **ES modules** load natively — `<script type="module">` and real `import`.
- **CSS custom properties, nesting, `:has()`, container queries** cover what a
  preprocessor was for.
- **`fetch`, `EventSource`, `AbortController`, `URLSearchParams`, `Intl`** cover what a
  utility library was for.
- **`<template>` and `<dialog>`** cover a surprising amount of what a component framework
  was for.

What is genuinely lost: no TypeScript checking, no tree-shaking, no minification, no npm
ecosystem. The mitigations are a deliberately small dependency-free codebase, gzip —
which gets hand-written JS small enough that minification is noise — and a parse check
that needs no JavaScript toolchain at all:

```console
$ make jscheck
```

`jscheck` walks the module graph from `main.js` and parses every file with
[tree-sitter](https://tree-sitter.github.io/), which is a real parser available as a
Python wheel — so this needs no JavaScript runtime either. It reports syntax errors,
imports that resolve to nothing, bare specifiers that would 404 without an import map,
and modules nothing reaches. Those are the mistakes that are otherwise invisible until
the browser silently stops rendering. It does not type-check, and it is not a build
step: the committed files are still what ships.

**Target:** current Firefox, Chrome and Safari. No transpilation for older engines, no
polyfills, no IE-era fallbacks.

## Layout

```
web/
  index.html              app shell: header, filter bar, table skeleton, dialogs
  login.html              standalone, no modules, posts to /api/v1/auth/login
  css/
    tokens.css            colour/space/type custom properties, light + dark
    base.css              reset, typography, form controls
    layout.css            app shell grid, sidebar, responsive breakpoints
    table.css             the torrent table, including virtual-scroll geometry
    components.css        dialogs, toasts, badges, menus, progress bars
  css/
    viz.css               chart palette and marks — see § Data visualisation
  js/
    main.js               entry point: wiring, lifecycle, applying a route
    router.js             URLs, history, link interception
    library.js            the library: categories, titles, one title, Unsorted
    library-admin.js      Settings → Library categories, qBittorrent names, TMDB
    content.js            content groups: who holds a release, who is missing it
    upload.js             preparing one upload
    overview.js           the homepage: tiles, distributions, throughput
    viz.js                chart primitives: tiles, meters, bars, time series
    api.js               fetch wrapper: base path, CSRF, error envelope → Error
    store.js              in-memory torrent map, filter state, subscriber notify
    stream.js             EventSource lifecycle, revision tracking, resync
    table.js              virtualised renderer, sorting, selection
    filters.js            filter bar ↔ URL query string
    actions.js            action dispatch, confirmation dialogs, optimistic marks
    search.js             Prowlarr search view and grab dialog
    settings.js           instances, Prowlarr, account, audit; the tabs
    trackers.js           the Trackers page: stats, read-only
    tracker-settings.js   Settings → Trackers: the list, and one page per tracker
    detail.js             per-torrent drawer incl. history sparklines
    format.js             bytes, durations, ratios, relative times
    dom.js                tiny helpers: el(), on(), frag() — ~60 lines, not a framework
  assets/                 favicon, inline SVG sprite
```

No third-party JavaScript is vendored. If something ever must be, it goes in
`web/vendor/` with its licence and an upstream version note, and a sentence in the PR
explaining why hand-rolling it was worse.

## State and rendering

`store.js` holds a `Map` keyed by `"<instance>:<hash>"` — the same identity the API uses.
Three inputs mutate it, and nothing else:

1. A full page fetch (`GET /api/v1/torrents`) on load, filter change, or `resync`.
2. SSE `torrents` deltas, applied field-by-field onto existing entries.
3. Optimistic marks from `actions.js`, which set a `pending` flag and never touch real
   fields — the flag clears when a delta for that torrent arrives, or after a timeout
   that triggers a refetch.

Rendering is **row-diffed, not re-rendered**. A delta touching 12 torrents updates the
text nodes of at most 12 rows; it does not rebuild the table. Each visible row keeps a
reference to its cell nodes, so applying a delta is a handful of `textContent`
assignments and a class toggle. With 5k visible-candidate rows and a 3-second poll this
stays comfortably under a millisecond of main-thread work per delta.

**Virtual scrolling** renders only the visible window plus a small overscan. The table
body is a fixed-height spacer with absolutely-positioned rows; row height is uniform and
declared in CSS so the geometry needs no measurement pass. This is what makes a 100k-row
result set scroll at all without a framework.

Two details of that make the difference between a table that lines up and one that does
not, and both are asserted by tests in `tests/test_frontend.py`:

- **Columns are one grid track list**, `--table-cols` in `tokens.css`, applied to the
  header row and to every body row. A separate width list per row is how a header drifts
  out of alignment with its content; one list cannot disagree with itself.
- **The table parts are laid out as blocks, not as table parts.** `position` on a
  `table-row-group` is undefined and browsers ignore it, so an absolutely-positioned row
  inside a `tbody` resolves `width` against the nearest *actually* positioned ancestor —
  the scroll container, whose padding box includes the vertical scrollbar that the header
  does not span. The symptom is a header offset from its rows by exactly a scrollbar's
  width. Making the `tbody` a block gives the rows a real containing block.

Because overriding `display` on table elements removes their semantics from the
accessibility tree, the markup spells out `role="table"`, `rowgroup`, `row`,
`columnheader` and `cell`.

**One content column.** `--content-max` (1400px) and `--content-gutter` centre the
header, the filter bar, the table and the padded views in the same column, with their
backgrounds still running full width. The table also carries a `--table-min`: below that
it scrolls horizontally inside its own container rather than squashing columns into
unreadability, and `scrollbar-gutter: stable both-edges` keeps its centre line matching
the bars above it, which have no scrollbar of their own.

**Sorting and filtering happen on the server.** The client sends the query; it does not
sort 100k rows in JS. The only client-side sort is within the already-fetched page when
the user clicks a column header and the result set is small enough to be complete.

## The stream

`stream.js` owns exactly one `EventSource`:

```js
const es = new EventSource(`${base}/api/v1/events?${filterParams}`);
es.addEventListener('torrents', e => store.applyDelta(JSON.parse(e.data)));
es.addEventListener('resync',   () => store.refetch());
es.addEventListener('instance', e => ui.setInstanceState(JSON.parse(e.data)));
```

`EventSource` reconnects on its own and replays `Last-Event-ID` after a dropped
connection, waiting the ten seconds the server's `retry:` field asks for. What the client
does own:

- **A `shutdown` event closes the stream** rather than leaving it reconnecting into a
  socket that is going away — which is also what lets the server stop at once. The header
  shows *restarting*; `/api/v1/healthz` is polled every ten seconds, and when the next
  server answers, the reference data and the torrent list are refetched and the stream
  reopens. The next process has none of the last one's history, so nothing is replayed.
  The same wait starts if the browser gives up reconnecting on its own, as it does after
  a proxy's 502.

- **Filter changes reopen the stream** with new subscription parameters, after the
  matching `GET /torrents` resolves — never before, or a delta could land for a torrent
  the store has not yet heard of.
- **A `resync` event** triggers a full refetch and a store swap.
- **Connection state is visible.** A dot in the header: live, reconnecting, restarting,
  offline. A
  UI that has silently stopped updating while looking perfectly normal is worse than one
  that says so.
- **`visibilitychange`** closes the stream after a hidden tab has been backgrounded for
  five minutes and reopens with a refetch on return. Ten idle tabs should not each hold a
  connection and a delta feed.

## Interaction rules

- **The URL is the state**, split by what each half means — see § Routing below.
- **Selection is explicit.** Checkbox per row, shift-click ranges, a select-all that says
  *"all 412 matching"* versus *"the 50 loaded"* and never quietly means the other one.
- **Destructive actions name their blast radius.** The delete dialog states the count,
  the instances involved, the total size, and whether files will be erased; it requires
  the files-too checkbox to be ticked deliberately. No `confirm()`.
- **Every action reports.** A toast per action, with per-instance partial results spelled
  out when the response is a 207.
- **Keyboard first.** `/` focuses search, `j`/`k` move the row cursor, `x` toggles
  selection, `Enter` opens the detail drawer, `?` lists bindings, `Esc` closes.
- **Dark mode follows `prefers-color-scheme`**, with a manual override stored in
  `localStorage`. Both palettes are defined in `tokens.css`; no colour is hard-coded
  anywhere else.

## Copying to the clipboard

The prepared description has a copy button, and it deliberately does not rely on
`navigator.clipboard`: that API only exists in a secure context, and this app is commonly
reached over plain HTTP on a LAN address, where it is simply absent. The button falls
back to a hidden textarea and `document.execCommand('copy')`, and says so if even that
fails rather than appearing to work.

The `.torrent` download is a real `<a download>` rather than a click handler, so the
browser handles the attachment itself.

## Routing

Every page has a real URL — `/overview`, `/trackers`, `/content/<group key>`,
`/library/video/movies`, `/library/work/<id>`, `/settings/prowlarr` — and Back and Forward
work the way a reader expects. A Settings tab is a page in this sense: each concern
(instances, trackers, library categories, TMDB, Prowlarr, account, recent actions) has
its own URL and loads only its own data, and `/settings` alone shows the first. One
tracker's page is `/settings/trackers/<slug>`, within the Trackers tab, in tabs of its
own — `/account`, `/policy`, `/library`, `/upload` after the slug, the tracker itself with
none; switching among them fetches nothing, and a save reloads on the tab it was made
from; the `/trackers`
page only reports, and each name on it links there. A library title has tabs the same
way, `/library/work/<id>/<tab>`; switching among them re-renders nothing and fetches
nothing, and BBCode descriptions go through `bbcode.js`, which builds nodes rather than
HTML.

**The path is the page; the query is what you are looking at within it.** That split is
the whole design:

| | Example | History |
| --- | --- | --- |
| Path | `/torrents`, `/content/9f2c…` | pushed — this is navigation |
| Query | `?risk=breached&sort=-size&open=1:3f2a…` | replaced — this is not |

Pushing a filter change would make Back step backwards through someone's keystrokes
instead of returning them to the page they came from. `router.js` owns the path;
`filters.js` owns the query and knows nothing about paths.

**One function applies a route.** `applyRoute` in `main.js` is reached identically by a
nav click, a deep link, Back and Forward, so there is one description of what a URL means
rather than one per entry point. Everything that changes what is on screen goes through
the router first and reacts to the result — nothing updates the view and the URL
separately, which is the arrangement that lets the two drift apart.

**The base URL comes from `import.meta.url`.** `router.js` resolves its own module URL to
find the application root, so a reverse proxy serving the app under a subpath needs no
configuration here and nothing has to be templated into the HTML — which matters, because
these files are served byte-for-byte as committed. The API base is resolved the same way:
document-relative would break the moment a page has a path of its own, since
`/content/<key>` would ask for `/content/api/v1/…`.

**Assets requested from beneath a page are redirected to the root.** `index.html` loads
`js/main.js` and its stylesheets by relative URL, so a page opened directly at
`/library/video/movies` asks for `/library/video/js/main.js`. That used to get the app
shell back as its script — a blank page on every reload or bookmark, since the Go build,
though never while navigating inside the app. Serving the file there instead is not the
fix: `main.js` would then believe the app lived at `/library/video/`. The static handler
answers such a request with a redirect to the real asset, keeping the configured base
path.

**Module state is declared before `init()` runs.** `init()` routes synchronously, so the
first `applyRoute` of a page load runs during module evaluation; a module-level `let`
declared below the `init()` call is still in its temporal dead zone then, and every page
load threw on it. A test fails on any module-level `let` after the call.

**Nav entries are real links.** The router intercepts ordinary clicks, so middle-click,
ctrl-click and "copy link address" all behave, and the status bar shows where a link
goes. Their `href` is set at startup because only the router knows the base.

**The server serves the shell from an allowlist, not a catch-all.** `appRoutes` in
`tm/api/static.py` lists the pages; anything else is a 404. A catch-all would make a
typo render a working-looking page and return a mistyped asset as HTML with a 200, which
is a confusing way to find out a deploy is broken. A test keeps that list and
`router.js`'s in step.

An unauthenticated deep link redirects to the login page carrying `?next=`, so signing in
returns you to the page you asked for.

## Why the Content view is not in the torrent table

Groups expand to show their members, which means variable row heights. The torrent
table's virtualiser assumes every row is exactly `--row-height` tall — the scroll height
is `count × height`, rows are positioned with `translateY(i × height)`, and
`scrollTo` divides by it. A group header would break all three at once, and
`TestColumnCountsAgree` pins its column count in three more places.

So groups live in their own plain, paginated table, reusing the expand-on-demand pattern
from `settings.js`. Groups number in the hundreds; they do not need virtualising. The two
views are joined by a `content_key` filter instead, which is how "show these in the
torrent table" works.

## Data visualisation

The homepage leads with a hero figure, a KPI row, two distribution bars and one
time-series chart. All of it is hand-written inline SVG — consistent with having no
build step, and cheaper than the charting library it would otherwise pull in.

**The palette is computed, not chosen.** The categorical slots and the status scale were
run through the six checks against this app's own surfaces (`#ffffff` light,
`#1c2028` dark) rather than against a reference surface, because contrast and band
results only mean anything against the surface the chart actually renders on:

| Check | Light | Dark |
| --- | --- | --- |
| Worst adjacent CVD ΔE (≥ 8) | 9.1 | 8.4 |
| Worst adjacent normal-vision ΔE (≥ 15) | 19.6 | 19.3 |
| Contrast vs surface (≥ 3:1) | 3 slots below | all pass |

That run produced two obligations, and both are enforced by tests in `tests/test_frontend.py`:

- **Relief for the sub-3:1 light slots.** Aqua (2.82:1), yellow (2.17:1) and magenta
  (2.69:1) sit under 3:1 on white. Every distribution bar therefore ships visible direct
  labels *and* a table-view twin, so no value depends on telling those fills apart.
- **Status colours never travel alone.** Warning and serious are sub-3:1 on light by
  design; every status slice and chip carries a glyph and a text label.

The rest of the rules the layer follows:

- **Identity and state are different channels.** The state breakdown is identity — what
  torrents are doing — so it wears categorical slots, *including* for "errored". The
  obligation breakdown means good-to-critical, so it wears status tokens throughout. A
  chart never mixes the two: a status colour among series impersonates a state, and the
  reverse impersonates a series.
- **One axis, always.** Live upload and download speeds are two stat tiles, never one
  plot with two y-scales. Two measures of different magnitude on one plot invent a
  correlation that is not in the data. Hourly upload and download volumes share one
  chart because they share one byte axis.
- **Dark is selected, not flipped.** The dark steps are their own values, stepped for
  the dark surface and validated as a set, declared under both the media query and the
  `data-theme` scope so the in-app toggle wins in either direction.
- **Marks stay thin and chrome stays recessive.** ≤24px bars with 4px rounded outer
  data-ends, 2px lines, ≥8px end markers with a 2px surface ring, solid hairline
  gridlines, and a 2px *surface gap* between stacked fills rather than a stroke around
  them.
- **Labels are placed only where they fit.** An in-bar label is measured first; one that
  would not fit is dropped to the legend and the table rather than clipped.
- **The hover layer ships with the chart.** The time series has a crosshair that snaps
  to the nearest hour, a tooltip where the value leads and the label follows, and the
  same detail on keyboard focus with arrow keys. Every value it shows is also in the
  table view, so the tooltip enhances and never gates.
- **Filters sit in one row above everything they scope.** The range control re-renders
  the chart and the deltas together, and a refetch holds the previous render at reduced
  opacity rather than flashing a skeleton.

## Accessibility and degradation

- The table is a real `<table>` with proper headers, `aria-sort`, and a live region
  announcing action results. Virtual scrolling sets `aria-rowcount`/`aria-rowindex` so
  the total is honest even though the DOM is partial.
- Dialogs use `<dialog>`, which brings focus trapping and `Esc` for free.
- Login works without JavaScript — a plain form post, so a broken bundle cannot lock you
  out of a service you are trying to debug.
- Anything that moves respects `prefers-reduced-motion`.
- Announce URLs are rendered with the passkey masked, always. See
  [configuration.md](configuration.md#what-is-redacted).
