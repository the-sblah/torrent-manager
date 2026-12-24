# Trackers & policies

Torrents belong to instances; obligations belong to trackers. Every tracker has its own
rules — seed for 72 hours, keep a 1.0 ratio, don't drop a freeleech grab — and breaking
them costs warnings, ratio, or the account. qBittorrent knows none of this. This is the
half of the problem that no single-instance UI can see.

## Tracker identity

A tracker is identified by its **announce hosts**, not by a URL, a name, or a Prowlarr id.
`tracker_hosts` maps host → tracker, and one tracker may own many hosts. Hosts arrive from
three places:

1. Prowlarr indexer sync (site URLs and known announce URLs).
2. Observed announce URLs on real torrents, matched by registrable domain.
3. Manual assignment in Settings, for anything the first two miss.

Trackers can also exist without Prowlarr — created by hand, with hosts assigned from the
unattributed list. Everything below works the same way for them, minus search and
categories.

## Policy fields

One policy row per tracker. Every field is optional; an empty policy means "no obligations
tracked", and that is the default, because guessing a tracker's rules wrong is worse than
not guessing.

| Field | Meaning |
| --- | --- |
| `min_seed_time_s` | Seeding time required before a torrent may be removed |
| `min_ratio` | Ratio that, once reached, satisfies the obligation regardless of time |
| `hnr_window_s` | Grace period after adding, within which failing to seed counts as a hit-and-run |
| `target_ratio` | Aspiration used for reporting and sorting. Never blocks anything |
| `max_active` | Soft cap on simultaneously active torrents; informational warning |
| `notes` | Free text — the rule in the tracker's own words, and a link to their FAQ |

Most trackers express the obligation as *"seed to 1.0 **or** for 72 hours, whichever comes
first"*. That is `min_ratio: 1.0` plus `min_seed_time_s: 259200`, and the evaluator treats
them as alternatives — satisfying either clears the obligation. A tracker that genuinely
requires both is the rare case; the UI has an explicit `require_both` toggle for it rather
than silently assuming one reading.

## Risk states

`internal/policy` computes one of four states per torrent, stored on the row and
recomputed when the torrent changes, when the policy changes, or hourly (because time
passing alone can change the answer).

| State | Meaning | Rendered |
| --- | --- | --- |
| `none` | No obligation, or obligation satisfied | no badge |
| `watch` | Obligation still open and on track | grey |
| `at_risk` | Obligation open and unlikely to be met — under 25% of the window left with insufficient progress, or not seeding at all | amber |
| `breached` | The window expired unsatisfied, or the torrent was removed inside it | red |

The rules:

```
satisfied  = (min_ratio     != nil && ratio        >= min_ratio)
          || (min_seed_time != nil && seeding_time >= min_seed_time)
open       = !satisfied && (min_ratio != nil || min_seed_time != nil)
breached   = open && now > added_on + hnr_window
at_risk    = open && !breached && (state is paused/errored/stalled with no peers
                                   || remaining_window < 25% && projected_ratio < min_ratio)
```

`projected_ratio` extrapolates from the torrent's recent upload rate over the samples in
`torrent_samples`, which is why history is kept at 5-minute resolution rather than only
as hourly rollups: a 72-hour window needs a believable slope, not two endpoints.

A torrent on an unreachable instance keeps its last computed risk and is marked stale.
Its badge stays visible — an obligation does not pause because monitoring did.

## What the UI does with this

- **A risk filter** on the main table: `risk=at_risk,breached` is the "what needs
  attention right now" view, and it is the first thing worth bookmarking.
- **Delete guard.** Deleting a torrent whose obligation is still open raises a distinct
  confirmation naming the tracker, the time or ratio remaining, and the consequence.
  It does not block the action — sometimes you really do need the disk — but it will not
  let it happen by accident.
- **Per-tracker dashboard.** Torrent count, total size, aggregate ratio, upload over the
  selected range, counts by risk state, and `max_active` usage.
- **Unregistered detection.** Tracker messages matching the usual phrasings
  (`unregistered torrent`, `torrent not found`, `not registered with this tracker`) flag
  the torrent, since these are the rows that are safe to clean up and are otherwise
  invisible until you open each torrent's tracker tab. The matched message is shown
  verbatim next to the flag, because the phrasing varies by tracker software and the
  heuristic can be wrong.
- **Not announced.** A running torrent none of whose trackers has answered for 30 minutes
  is flagged, counted on the homepage and per tracker: it looks healthy in qBittorrent,
  but no peer can find it. Many at once on every tracker points at your own network or
  VPN; on one tracker, at that tracker. Paused and queued torrents never count, nor do
  unregistered ones. qBittorrent versions that list every torrent's trackers in one
  request are read every five minutes; on older ones the poller goes through the torrents
  40 a minute, so a large instance takes longer to show it.

## Your account on the site

Give tm your account on a tracker's website and it reads your own stats there, once a
day and on **Refresh now**: ratio, required ratio, uploaded, downloaded, buffer, bonus
points, seeding and leeching counts, and hit-and-run warnings — each where the site shows
it; a figure the site does not show is left empty, never zero. Every reading is kept, and
the latest shows on the Trackers page and on the tracker's own page in **Settings →
Trackers**, next to its account.

The ratio is charted over time on the tracker's page (its **Site account** tab, which
also holds the account itself), with the ratio the site requires as a dashed line where it
says. The homepage charts every tracker with readings on one chart, over the last 90 days,
on a log scale — ratios run from below 1 into the hundreds, and a linear axis would
flatten most of them. Five lines at most are coloured, the categorical slots being never
cycled: at first the five with the lowest ratio now, the ones worth watching; click a
tracker in the legend to colour it instead. The legend gives each one's ratio now, and
says "▲ needs 0.6" where it is below what the site requires. A ratio of 0 cannot sit on a
log scale and is left out of the line, said below the chart.

You pick the site's **engine**, which decides how tm logs in and where it reads:

| Engine | Log in with | Reads |
| --- | --- | --- |
| **Gazelle** (Orpheus, Redacted…) | an **API key** from your profile (best: no password stored), or **username and password** | `ajax.php?action=index` and `action=user`: upload, download, ratio, required ratio, class, bonus points where the fork reports them, seeding and leeching unless your paranoia hides them |
| **UNIT3D** | **username and password**, or a **session cookie** pasted from your browser | the ratio bar on every logged-in page: upload, download, ratio, buffer, bonus points, seeding, leeching; active warnings from your profile |
| **XBTIT** (xbtitFM) | **username and password**, or a **session cookie** | the labelled figures of the home page's user block and the control panel (`index.php?page=usercp`, whose figures win): upload, download, ratio, bonus, seeding, leeching |
| **MyAnonamouse** | its **mam_id** cookie | `jsonLoad.php?snatch_summary`: upload, download, ratio, class, seed bonus, seeding, leeching, and torrents in the hit-and-run window you no longer seed |

MyAnonamouse has no login for programs. In its **Preferences → Security**, create a
session for the IP this server reaches MAM from — or for its ASN, if that IP changes —
and paste its `mam_id`, alone or as `mam_id=…`; MAM refuses it from anywhere else, and
the error says so. Each answer sets a fresh `mam_id`: tm keeps it and sends it next
time, and goes back to the pasted one when it is refused. Seeding counts satisfied,
unsatisfied and in-window torrents; a ratio of ∞ (nothing downloaded) is no ratio.

XBTIT has neither an API nor one layout, so its reader goes by the pages' text: a label —
in English, French or Italian (*Uploaded*, *UL*, *Envoyé*, *Reçu*, *Ratio*, *Seedbonus*,
*En seed*…) — followed within a cell or two by its value, in bytes or octets (*1,5 To*).
A label with no value after it, like a *Download* menu entry, is no figure, and a
site-wide total (*Total uploaded*) is never taken for yours. Logging in fills in whichever
form on the login page has a password field, whatever its fields are called; a login
with a security code needs a cookie instead. A theme that puts the figures elsewhere is
reported as such — `--save-pages` shows what the pages had.

A password login keeps the session it gets and logs in again only when the site ends
it. It fills the login form in as a browser does — every field, including the ones CSS
hides, which UNIT3D's invisible captcha requires back empty — and leaves it three
seconds before sending it back, as a person would:
UNIT3D's anti-bot check refuses a form returned faster, silently, by showing the login
page again. When a login is refused, the error quotes the site's own reason ("These
credentials do not match our records", "Too many login attempts…"); a form sent back
with no reason is reported as such, not as a wrong password, and a 419 as a session
cookie that did not come back — usually a site address that differs from the browser's
(https, www). A login that needs a person — a captcha, a two-factor or two-step code — is not
attempted, and the error says what to use instead: an API key on Gazelle, a cookie on
UNIT3D. A cookie lasts as long as that browser session; when it ends, the error asks for
a fresh one. A failure waits for the next day like a success does, rather than retrying
a refused password every few minutes.

Buffer is what can still be downloaded before the ratio falls below the required one:
UNIT3D shows it; for Gazelle it is worked out from the required ratio.

**Browser identity.** Every request to a tracker site carries tm's own User-Agent
(`torrent-manager/<version>`) unless you set another in **Settings → Trackers → Browser
identity** — the **Use this browser's** buttons copy the User-Agent and languages of the
browser you are using. Some login checks bind their token to the browser that loaded
the form, or distrust an unusual client; `tm tracker browser set --user-agent …
--accept-language …` does the same from the command line.

Presenting as a browser (a `Mozilla/…` User-Agent), tm also sends the headers that
browser sends when it loads a page itself, and in its order: Firefox's
`Upgrade-Insecure-Requests`, `Sec-Fetch-*` and `Priority`; Chrome's and Edge's with their
`sec-ch-ua` client hints, brand, version and platform taken from the User-Agent;
Safari's shorter set. It browses as a browser would: the first page is opened directly
(`Sec-Fetch-Site: none`), each next one carries the last as its `Referer`
(`same-origin` or `cross-site`), and a login form posts with its `Origin`. Web firewalls
in front of trackers refuse a "browser" without them. `Accept-Encoding` stays
`gzip, deflate`, what tm can read: a browser also claims `br` and `zstd`.

**Per tracker.** The identity in Settings → Trackers is the common one. A tracker's
**Site account** tab can give it **its own** instead — tm's own name for a site that
dislikes pretending, a Chrome for one that wants Chrome, the browser you made its cookie
in — with its own languages and extra headers (`tm tracker account identity <slug>
--preset chrome`, `--own` for tm's own name, `--common` to go back). Changing it drops
the saved session, which a site may tie to the browser that made it. The **Firefox** and
**Chrome** presets are current releases on Windows; **Use this browser's** copies yours.
Through FlareSolverr, its browser presents itself, and the identity applies only to a
torrent fetched directly.

**Extra headers**, one `Name: value` per line (`tm tracker browser set -H "DNT: 1"`,
repeatable), come last and replace any header of the same name the identity would send.
`Host`, `Cookie`, `Content-Length`, `Content-Type`, `Transfer-Encoding`, `Connection` and
`Authorization` are tm's own and refused. **Headers sent** under the card, and
`tm tracker browser show`, list what the first request to a site carries. Headers get
past rules that look at headers; a bot check that also looks at the connection itself —
its TLS handshake — tells tm from a browser whatever they say, and needs FlareSolverr. A refusal names who refused: a Cloudflare or
DDoS-Guard bot check cannot be passed by a program, and the error says so, with what can
still work — a session cookie copied from your browser (Cloudflare's `cf_clearance`
included), with the identity set to that browser, which holds while tm reaches the site
from the same address as the browser. Anything else quotes the page's title.

**FlareSolverr.** A site behind a bot check tm cannot pass (Cloudflare) can be read
through [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr), the headless browser
Prowlarr uses for such indexers. Set its address in **Settings → Trackers → FlareSolverr**
(checked before it is kept), then tick **Go through FlareSolverr** in that tracker's Site
account. Every request for that site — the login form, the login, the pages read — is
then made by FlareSolverr's browser, in one session per reading, and comes back as the
site's answer; the engines read it as they read any page. Each request takes seconds, so
only trackers that need it should use it. It fetches pages, not files: a tracker going
through it cannot use the Download tab. Before turning it on, read the tracker's rules:
some forbid automated access, and a bot check is the site saying so.

The key, password or cookie, and the cookies a login returns, are encrypted at rest
exactly like an instance password, and never returned by the API. `tm secret rotate`
re-encrypts them with every other credential.

The readers are written against each engine's stock pages. A site with a heavily changed
theme may put its figures elsewhere; the error then says the page did not have them
where the engine keeps them.

```console
$ tm tracker account set orpheus --engine gazelle --auth api_key          # asks for the key
$ tm tracker account set blutopia --engine unit3d --auth password -u me   # asks for the password
$ tm tracker account set blutopia --engine unit3d --auth cookie < cookie.txt
$ tm tracker account show blutopia
$ tm tracker account refresh blutopia
$ tm tracker account refresh blutopia --save-pages ./pages   # every page it saw, to see why
$ tm tracker stats blutopia -n 30
$ tm tracker account remove blutopia                                      # readings stay
```

## Custom trackers: recipes

A tracker on none of those engines — TBDev, a home-grown site, a fork its theme made
unrecognisable — is read with a **recipe**: how to log in, which pages to read, and where
each figure is. Choose **Custom (recipe)** as its engine, and build the recipe in the
workbench that appears, trying each part on the site as you go:

1. **Log in.** Give the login page (`/login.php`) and **Load** it: tm lists its forms,
   picks the one with a password field and guesses which field is the username. **Try
   login** says whether it took — or quotes why not — and keeps that session for the pages
   below. With a pasted cookie there is no login step. The *logged-in text* is something
   only a logged-in page shows ("logout" by default).
2. **Pages.** Give each page to read and **Load** it: tm shows where it landed, whether it
   is logged in, and every "label: value" pair on it — *Uploaded 1.21 TB*, *Share ratio
   3.103* — with a guess at which figure each is. Pick **Use as** to take one. A page can
   **capture** a value for a later page's address — your id from `userdetails\.php\?id=(\d+)`
   — used as `{user_id}`; `{username}` is always there.
3. **Figures.** One row per figure: which page, and either the **label** it follows or a
   **regex** over the page's text whose first group is the value. **Test the recipe** runs
   it all afresh — logging in, reading each page — and says what each page and figure did.

**Save** keeps it with the account; the daily reading runs it from then on. A rule that
finds nothing leaves its figure empty; one with no upload, download or ratio at all is an
error naming the rules that missed. Long tokens — passkeys, RSS keys — are masked in
everything the workbench shows. It goes through FlareSolverr when the tracker does.

When Gazelle, UNIT3D or XBTIT cannot find the figures on a site, the Site account card
offers **Build a recipe from this site**, starting from where that engine looked.

## Downloading from the site

A tracker with a site account can download a torrent by its id — the number in
`https://tracker.example/torrents/<id>` — and add it to an instance, from its **Download**
tab (`/settings/trackers/<slug>/download`) or the command line. UNIT3D sites for now;
Gazelle says it is not supported yet.

**Look up** downloads the `.torrent` with your account (the saved session, or a fresh
login) and shows its name, size, file count, whether it is private, and which instances
already hold it. You pick the instance, the category (read from that instance's
qBittorrent), tags, and whether to add it stopped; **Add** sends it. The `.torrent` never
reaches the browser — its announce URL carries your passkey — it waits on the server, for
fifteen minutes, for the Add that uses it up. A page instead of a file (rules to accept
first, a download ban) is reported with what it said. The add is audited with where it
came from (`tracker:<slug>#<id>`), and a torrent already on the instance is reported as
such rather than sent again.

```console
$ tm tracker download blutopia https://blutopia.cc/torrents/123 -i seedbox -c films [--paused]
```

## Cross-seeding

Two distinct things share the name, and the UI keeps them separate:

**Same infohash, several instances.** Detected directly: `COUNT(*) > 1` grouped by
infohash. Shown as a badge with the instance list. This is usually deliberate — the same
torrent seeded from two boxes — and the `cross_seed` action creates it on purpose,
adding the torrent to a second instance pointed at existing data, optionally skipping the
hash check.

**Same content, several trackers.** Different infohash, same files. This is what the
[Content view](content.md) is for: torrents are grouped by their file layout, and a
group is *verified* when its members share piece hashes, which proves the bytes are
identical without reading a single file. A group names the trackers that hold the content
and the ones that are missing it.

The same weaker heuristic — normalised release name and exact total size — still
annotates Prowlarr search results, where there is no local `.torrent` to compare against.

Neither is ever acted on automatically. Getting it wrong means a torrent that fails its
hash check and re-downloads terabytes, so the tool suggests and the operator decides.
The piece-hash proof makes the suggestion much stronger; it does not change who
decides.

## Health

Every `health.interval` (5 minutes), tm asks each tracker's site (`site_url`) and each
announce host its torrents use for the **root page** — `https://host/`, never the announce
path, so no passkey is ever sent — without following redirects. Any answer below HTTP 500
is **up**: a login page, a 404 from an announce host or a Cloudflare challenge all prove
the host is there. A 5xx (Cloudflare's 52x included), a timeout, a TLS or DNS failure is
**down**.

The **Health** card on the Trackers page shows, per address: the state now, the uptime
over 24 hours, 7 and 30 days, the last week hour by hour (green: every probe answered,
amber: some did, red: none), and the answer time. Probes are kept `health.retain` (90
days). They go out from where tm runs, not through a client's VPN.

The site and the announce hosts are probed apart because they fail apart: a tracker whose
site is down for maintenance usually still tracks, and one whose announce host is gone
seeds nothing whatever its site shows.

## Aggregation

Per-tracker rollups come from `rollup_hourly` with `scope = 'tracker'`, written by the
maintenance pass. Because attribution is cached on the torrent row, "total upload to
Example HD across all five instances over the last 30 days" is one indexed query, not a
fan-out.

What this explicitly does **not** include: your ratio, bonus points or upload credit *as
the tracker sees them*. Those live on the tracker's website and are not in any API this
tool talks to. What is shown is what your instances uploaded, which is closely related but
not identical — trackers count differently, and stale announces drift. The UI labels these
numbers as locally-observed for exactly that reason.

## Readings typed in by hand

For a site tm cannot read, Settings → Trackers → the tracker → Site account takes a reading by
hand (`POST /api/v1/trackers/{slug}/stats`): the ratio, or uploaded and downloaded, at a date.
Given both volumes, tm estimates the ratio from then on: the reading plus the traffic it saw on
the tracker's torrents since, from the hourly rollups (only the rises are counted, so a removed
torrent subtracts nothing). The estimate is shown as `≈1.23`. Freeleech, bonuses and torrents
outside qBittorrent make it drift; a new reading resets it.
