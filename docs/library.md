# The library

The library organises content the way a tracker does: a home page of categories, a
list per category with one row per *title*, and a page per title showing what you hold,
where it is, and where it is missing. It replaces the old Content page; content groups
are still there, one level down, as the "identical copies" of a release.

```
category ─┬─ subcategory (has a kind)
          │
          └─ work           "Furiosa (2024)", "House of the Dragon"   ← one list row
               └─ release   one specific upload: name, size, files, texts
                    ├─ hashes     every infohash known for it
                    └─ presence   where it exists: held torrents (live), imports (dated)
```

## Categories

Two levels, no more. A **top-level category** is a container: it holds subcategories
and nothing else. A **subcategory** holds content, and has a **kind** that decides what
one row of its list is:

| Kind | One row is | Kept on the release |
| --- | --- | --- |
| `movie` | a title and its year | — |
| `series` | a show | season, episode or episode range, season pack |
| `music` | an artist and an album | — |
| `book` | a series | volume or volume range |
| `generic` | the cleaned release name | — |

Content hangs off a subcategory or off nothing — **Unsorted** — never off a top-level
category. The store refuses it with a sentence saying why, and triggers in the schema
refuse the same write when it comes from anywhere else.

The starting taxonomy comes from `categories.txt` and is edited in **Settings → Library
categories**: create, rename, reorder, move a subcategory to another parent, change a
kind, delete. Nothing is dropped silently:

- a subcategory holding works is deleted only with somewhere to put them — another
  subcategory of the same kind (a title that exists in both is merged), or Unsorted;
- a top-level category is deleted only once it has no subcategories;
- the kind of a subcategory holding works cannot change, since its titles were
  recognised under the old one — move them out first.

## Releases and filing

Every torrent tm holds belongs to exactly one **release**, found by infohash, or — when
the infohash differs but the files do not, as with a re-upload carrying its own source
flag — by the content's `layout_key` (see [content.md](content.md)). A `LibrarySync`
worker keeps this true every minute, and releases found by a later scan to hold the
same files are merged. A release is never deleted because its torrent disappeared: an
instance briefly missing must not cost the filings made against it.

A release is **Unsorted** until it is filed into a work. Filing parses its name for the
subcategory's kind — [guessit](https://github.com/guessit-io/guessit) for movies and
series, small heuristics for `Artist - Album` and `Series - Tome N` — and puts it in the
work with the same key, creating one if needed. Keys ignore case, accents and
punctuation, so `Amélie.2001` and `Amelie 2001` are one title.

Who filed a release decides who may move it:

```
manual  >  legacy (an import)  >  qbit (the category mapping)  >  Unsorted
```

Nothing automatic ever moves a release someone filed by hand.

**Unsorted** (`/library/unsorted`) is where held releases wait. Filter by name,
qBittorrent category, tracker or instance, then file a selection — or everything the
filter matches — into a subcategory.

### Works keep their names

Rename a work, correct its year, move it, or merge another into it, and it is *locked*:
never re-derived from release names again. A work also keeps answering to every key it
has had (`work_aliases`), so a release parsed to an old or merged-away title still finds
it rather than recreating it.

## The qBittorrent mapping

Each subcategory maps to one **primary** qBittorrent category — the name tm writes — and
any number of **aliases**, recognised when reading (`video-films`, `video-films.cross`,
`video-films-dl`). A name belongs to one subcategory. Settings lists the names in use on
your instances that no subcategory claims yet.

The mapping works both ways:

- **qBittorrent → tm.** An Unsorted release whose torrents carry a mapped category is
  filed there automatically. Copies that disagree — mapped to two subcategories on two
  instances — are left for you.
- **tm → qBittorrent.** Filing can also set each torrent's category to the
  subcategory's primary name, through the action dispatcher, so it is audited and fans
  out per instance. The category is created on an instance that lacks it. A release
  whose copy disagrees is marked *category differs*, and `apply-mapping` fixes them in
  bulk.

**Torrents under automatic management are left alone.** For those, qBittorrent moves
the files when the category changes, and a cross-seed sharing its data with other
torrents would take that data out from under them. They are skipped, and counted as
skipped in the result.

## WITH / IGNORED / WITHOUT

Every row — a work, a season, an episode, a release — carries three numbers, shown as
`3/1/4`. What counts is set **per tracker**: on its page in **Settings → Trackers**, each
subcategory is

| | For content in that subcategory |
| --- | --- |
| **allowed** | the tracker takes it: where the content is not there, it counts as *without* |
| **ignored** | the tracker does not take it, or you do not use it for this: *ignored* |
| **unset** | no answer yet: not counted at all |

A group's **All** buttons set every subcategory of a top-level category at once. For one
row, each tracker is in at most one bucket:

| | Means |
| --- | --- |
| **with** | a release of this row is on it — held (live) or imported (dated), whatever the tracker's setting |
| **ignored** | not on it, and ignored — by the tracker for this subcategory, or for this title only |
| **without** | not on it, and allowed: somewhere this could be uploaded |

A tracker that is unset for the subcategory and does not have the content is in none, so
a new tracker changes no count until you say what it takes. Presence wins over an ignore,
so nothing is counted twice. A title can override its tracker's answer from its own page,
in either direction: ignore a tracker the subcategory allows, or count one it ignores or
leaves unset.

The title page lists every tracker and says why it is where it is: *held*, *imported, as
of 2026-05-10* with a link, *set on the tracker*, *set for this title*, or *not counted*.

Before migration 0008 ignores were set per category. They carried over as *ignored* on
each tracker — a top-level category's copied to each of its subcategories — and nothing
became *allowed*: the *without* counts are empty until you allow subcategories.

## Importing the Sharewood catalogue

```console
$ tm library import-sharewood ./sync-sharewood --dry-run    # where everything goes
$ tm library import-sharewood ./sync-sharewood
```

Reads the sync-sharewood checkout: its `webserver.sqlite3` **read-only** and
immutable, and nothing else — in particular never its `.envrc`, which holds tracker
credentials. Each of its ~117,000 rows becomes a release:

| From | Becomes |
| --- | --- |
| the row | a release, origin `sharewood`, with its size and La Cale's edited title as a parsing hint |
| category / subcategory | one of your subcategories (the table is `SUBCATEGORIES` in `tm/library/sharewood.py`); one with no counterpart is **created**, never dropped |
| sharewood / calewood / lacale hashes | the release's infohashes — so a torrent you hold joins its catalogue entry |
| url_sharewood / url_torr9 / url_lacale | presence on those trackers, dated by the sync; the trackers are created if no host matches |
| `la-cale-pres/<id>/` | the descriptions — `lacale.txt`, the Calewood one written for the re-upload, and `sharewood.txt`, the original — and the NFO (UTF-8, or CP437) |
| `torrents-lacale/<hash>.torrent` | file count and layout, so a re-upload of the same files joins the release |
| lacale_tmdb_id (MOVIE, TV) | the work's TMDB id, so looking it up is one request |

`content_hash` is left out: it is never one of a row's infohashes and never matches a
torrent — Calewood's own fingerprint.

A `la-cale-pres/<id>/` folder can outlive its row, when the row leaves Calewood's list.
Its texts are then attached through its `.torrent` files: to the release with one of
their infohashes, or else to the one release with the same files. A folder matching
nothing, or several releases, is reported and left alone.

It is **idempotent** (a second run fills gaps and changes nothing it knew) and
**resumable** (stop it and run it again). Name parsing runs on every core; on a copy of
the real database the whole import took under four minutes and filed 117,539 releases
into 61,595 titles.

Sharewood appears on every imported row. Where it is present it counts as *with*
whatever its setting; leaving its subcategories unset keeps it out of *without*.

## The library on disk

The library above knows what the instances hold. The disk scan adds what your media
library holds that **no live torrent** does any more — a season imported from a tracker
since closed, a film whose torrent you removed.

```yaml
disk:
  roots: [/media/Films=video/movies, /media/Series=video/series, /media/Musique=audios/musics]
  path_map: [/data=/media]        # qBittorrent's /data is this process's /media
```

Mount the library **read-only** where tm can see it. Each root is a folder and the
subcategory its content is filed in. `path_map` translates the save paths qBittorrent
reports into paths tm can read, when the two see the library under different names.

The scan runs on `disk.interval`, from **Scan now** on the library's home page, or
`tm library disk scan`. It only calls `stat`: no file is opened.

1. **Live inodes.** Every torrent that is *live* — not paused or errored, and on a tracker
   that is not retired — has its content walked, and the inode of each file recorded.
2. **The library.** Each root is walked for media files (`disk.extensions`), grouped into
   **items** by the subcategory's kind: one folder per film, one per season
   (`Show/Season 1`), one per album (`Artist/Album`).
3. **Matching.** A file whose inode is in the live set is seeded: the *arr import and
   cross-seed both hardlink, so a file still seeded is the same inode as a file of a
   torrent. A copy, rather than a hardlink, reads as unseeded.

An item with unseeded files gets a release of origin `disk`, filed into its root's
subcategory like an import (`Show - Season 1`, with the show as the title hint), so it
joins the work of the same title. It counts as *without* on every tracker that allows
the subcategory: somewhere it could go. The release is **derived**: it goes when its
files are seeded again or leave the disk, whoever filed it.

**On disk, not seeded** (`/library/unseeded`) lists those works, largest first; any list
shows a work's unseeded size under its title.

A root that is missing or empty fails the scan rather than reading as an empty library:
an unmounted share must not drop every disk release.

### Retired trackers

A tracker that is gone for good is **retired** from its page in Settings, or with
`tm tracker retire`. Its torrents no longer count as a live copy, and it leaves WITH /
IGNORED / WITHOUT entirely: holding a torrent on a dead tracker is not having it.

## A title's page

`/library/work/<id>` opens on its **Description**; each tab has its own URL
(`/library/work/<id>/screenshots`, and so on), and switching tabs fetches nothing.

| Tab | Holds |
| --- | --- |
| **Description** | the TMDB synopsis, and the release's description rendered from its BBCode: the Calewood one first, then Sharewood's, with a picker when there are several releases or both. **View NFO** shows the NFO. |
| **Screenshots** | every picture in the descriptions, and screenshots pasted when preparing an upload; banners and icons (under 120 px either way) are left out. A thumbnail links to the full size it was wrapped in. |
| **Releases** | the seasons and episodes (or volumes), and the releases with where each is held. |
| **Trackers** | every tracker's state for this title, and the per-title override. |
| **Actions** | rename, move, merge, and the TMDB match. |

The BBCode is turned into page elements, never into HTML: a tag it does not know stays
as text — release names are full of `[BDX]` and `[FR]` — and only an http(s) URL becomes
a link or an image.

### Image sites

A description embeds images hosted elsewhere, and loading one tells that site you are
looking. So images are only loaded from sites you allowed, in **Settings → Images**:

- a site not decided yet has its images **held back** — nothing is requested from it —
  and the Description and Screenshots tabs show a notice with **Allow** and **Block**;
- **allowed** shows its images from then on, sent no referrer;
- **blocked** leaves them out and the notice stops asking.

A decision from the notice is about the whole site: allowing `images2.imgbox.com` records
`imgbox.com`, which covers `thumbs2.imgbox.com` too. Settings can also record an exact
host; the most specific entry wins. From the command line:

```console
$ tm library images list
$ tm library images allow images2.imgbox.com      # imgbox.com
$ tm library images block ads.imgbox.com --exact
$ tm library images forget imgbox.com
```

## TMDB

Optional: set a key in **Settings → Library categories → TMDB** — a v3 API key or a v4
read access token. Movies and series are then looked up in the background, paced:

- a work with a known id (from the import) needs one request;
- any other is searched by title and year, and a match is **applied only when it is
  confident**: exactly one result whose title or original title is the work's, in the
  same year where there is one;
- anything less waits on the title's page as candidates, with a search box.

A match brings a canonical title, an overview and a poster. A work you edited keeps its
title — unless you pick the match yourself. Either way it keeps answering to its old
names.

The key is sealed like the Prowlarr key and never returned by the API. Posters are
fetched through tm and cached beside the database (`tm.db` → `tm-posters/`), so the
browser never calls TMDB and a page does not depend on it being reachable; the image CDN
is sent no credential. TMDB leaves adult titles out, which is why XXX Movies is
`generic`.

## Command line

```console
$ tm library category list
$ tm library category add Animes --parent video --kind series
$ tm library category edit video/sports --kind series
$ tm library category remove video/sports --move-to unsorted
$ tm library category map video/movies video-films        # primary
$ tm library category map video/movies video-films.cross --alias
$ tm library category unmap video-films.cross
$ tm library qbit                                        # names in use, and their mapping
$ tm library sync                                        # what `tm serve` does every minute
$ tm library unsorted --qbit - --tracker calewood
$ tm library assign ebooks/bds 12 13 14
$ tm library assign video/movies --qbit video-films --no-write-back
$ tm library unsort 12
$ tm library apply-mapping [video/movies]
$ tm library work rename 381 "Furiosa: A Mad Max Saga" --year 2024
$ tm library work move 381 video/documentaries
$ tm library work merge 381 402 417
$ tm library import-sharewood ./sync-sharewood [--dry-run] [--workers N]
```

What a tracker takes is set from the tracker's side:

```console
$ tm tracker subcategories list hd-forever
$ tm tracker subcategories set hd-forever allowed video          # every subcategory of video
$ tm tracker subcategories set hd-forever ignored video/xxx-movies
$ tm tracker subcategories set hd-forever unset audios/podcasts
```

A category is named by its path — `video` or `video/movies` — or by id.

## Known limits

- The disk scan matches by inode: a file copied rather than hardlinked reads as unseeded,
  and a torrent whose content sits on a file system tm cannot see counts as missing.
- Parsing is good on scene names and poor on free-form ones: XXX names in particular
  stay one title per release. A rename or a merge fixes a title for good.
- Collection numbering stays in a title (`1-Pirates of the Caribbean…`). Stripping a
  leading number would also strip *28 Days Later*.
- A parser improvement does not re-file works already filed; they keep the title they
  were given until renamed.
