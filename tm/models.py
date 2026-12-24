"""The plain data structures shared between layers.

This module imports nothing else from the project, on purpose: everything
may depend on it, and it may depend on nothing.

The JSON field names are load-bearing. The frontend is carried over from
the Go build unchanged, so every name and every omission here has to match
what it already reads. That is why :class:`APIModel` reimplements Go's
``omitempty`` rather than reaching for ``exclude_none``: Go omits *zero*
values, not just nulls, and a field that used to vanish must still vanish.
"""

from __future__ import annotations

import re
from typing import Any, Literal, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    computed_field,
    model_serializer,
)
from pydantic.json_schema import JsonDict

# ── Enumerations ─────────────────────────────────────────────────────────

InstanceState = Literal["unknown", "ok", "unreachable", "unauthorised"]

INSTANCE_UNKNOWN: InstanceState = "unknown"
INSTANCE_OK: InstanceState = "ok"
INSTANCE_UNREACHABLE: InstanceState = "unreachable"
INSTANCE_UNAUTHORISED: InstanceState = "unauthorised"

RiskState = Literal["none", "watch", "at_risk", "breached"]

RISK_NONE: RiskState = "none"
RISK_WATCH: RiskState = "watch"
RISK_AT_RISK: RiskState = "at_risk"
RISK_BREACHED: RiskState = "breached"

ContentStatus = Literal["ok", "retry", "unsupported"]

#: The identity was computed.
CONTENT_OK: ContentStatus = "ok"
#: A transient failure; try again later.
CONTENT_RETRY: ContentStatus = "retry"
#: Nothing retryable — a torrent with no file list, or no piece hashes to
#: digest. Retrying cannot change it.
CONTENT_UNSUPPORTED: ContentStatus = "unsupported"


# ── Serialisation ────────────────────────────────────────────────────────


def _is_empty(value: Any, *, nullable: bool) -> bool:
    """Whether Go's ``omitempty`` would have dropped this value.

    The distinction that matters is *pointer versus value*. Go omits the
    zero value of a plain type — false, 0, "", an empty slice — but for a
    pointer it omits only nil, so ``*float64`` pointing at 0 still
    serialises as ``0``.

    That is load-bearing for Policy: ``min_ratio: 0`` means "zero is
    enough" and an absent key means "not tracked". Collapsing the two turns
    a declared obligation into no obligation at all, silently.

    Optional fields here are exactly the ones Go declared as pointers, so
    nullability is the signal — no per-field annotation needed.
    """
    if value is None:
        return True
    if nullable:
        return False
    if value is False:
        return True
    if isinstance(value, str | list | dict | tuple | set | bytes):
        return len(value) == 0
    if isinstance(value, int | float):
        return value == 0
    return False


def _nullable(field: Any) -> bool:
    """Whether a field accepts None — i.e. whether Go declared it a pointer."""
    return type(None) in get_args(field.annotation)


_OMIT: JsonDict = {"omitempty": True}


def omit_empty(default: Any = None, *, factory: Any = None) -> Any:
    """Declare a field the way Go's ``,omitempty`` declared one.

    The default is explicit at every use because Pydantic treats a bare
    ``Field()`` as *required*, which is the opposite of what a zero-valued
    Go field meant.
    """
    if factory is not None:
        return Field(default_factory=factory, json_schema_extra=_OMIT)
    return Field(default=default, json_schema_extra=_OMIT)


class APIModel(BaseModel):
    """Base for anything that crosses the HTTP boundary.

    ``extra="forbid"`` is the Pydantic spelling of the Go decoder's
    ``DisallowUnknownFields``: a request body with a misspelled key is a
    client bug, and reporting it beats silently ignoring it.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @model_serializer(mode="wrap")
    def _omitempty(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        for name, field in type(self).model_fields.items():
            extra = field.json_schema_extra
            if not isinstance(extra, dict) or not extra.get("omitempty"):
                continue
            key = field.alias or name
            if key in data and _is_empty(data[key], nullable=_nullable(field)):
                del data[key]
        return data


# ── Instances ────────────────────────────────────────────────────────────


class Instance(APIModel):
    """One qBittorrent server."""

    id: int = 0
    name: str = ""
    base_url: str = ""
    username: str = ""
    # Never serialised: it is replayed to qBittorrent, not shown.
    password: str = Field(default="", exclude=True)
    enabled: bool = True
    # Seconds. Excluded because the API exposes the effective interval, not
    # the raw override.
    poll_interval: int = Field(default=0, exclude=True)
    allowed_paths: list[str] = Field(default_factory=list)
    tls_skip_verify: bool = False

    # Runtime status, owned by the poller.
    state: InstanceState = INSTANCE_UNKNOWN
    last_error: str = omit_empty("")
    last_ok_at: int = omit_empty(0)
    api_version: str = omit_empty("")
    app_version: str = omit_empty("")

    # Aggregates, filled by list queries.
    torrents: int = 0
    size_bytes: int = 0
    up_speed: int = 0
    dl_speed: int = 0

    # A secret that failed to decrypt leaves the instance usable in the UI
    # but unpollable; see docs/configuration.md.
    undecryptable: bool = omit_empty(False)

    def poll_every(self, default: int) -> int:
        """The effective poll interval in seconds, falling back to *default*."""
        return self.poll_interval if self.poll_interval > 0 else default


# ── Torrents ─────────────────────────────────────────────────────────────


class TorrentRef(APIModel):
    """Identifies a torrent.

    The pair is the identity: the same infohash on two instances is a
    cross-seed, not a duplicate.
    """

    instance: int
    hash: str

    def __hash__(self) -> int:
        return hash((self.instance, self.hash))


class TrackerRef(APIModel):
    """The tracker summary embedded in a torrent row."""

    slug: str = ""
    name: str = ""
    message: str = omit_empty("")


class Torrent(APIModel):
    """A torrent as it exists on one instance."""

    instance: int = 0
    instance_name: str = ""
    hash: str = ""
    hash_v2: str = omit_empty("")
    name: str = ""
    size: int = 0
    progress: float = 0.0
    state: str = ""
    state_group: str = ""
    dl_speed: int = 0
    up_speed: int = 0
    downloaded: int = 0
    uploaded: int = 0
    ratio: float = 0.0
    eta: int = omit_empty(0)
    added_on: int = 0
    completion_on: int = omit_empty(0)
    seeding_time: int = 0
    category: str = ""
    tags: list[str] = Field(default_factory=list)
    save_path: str = ""
    tracker: TrackerRef | None = omit_empty(None)
    risk: RiskState = RISK_NONE
    risk_reason: str = omit_empty("")
    unregistered: bool = False
    cross_seed_count: int = 0
    # Groups torrents that carry the same content. Empty until the content
    # scan has looked at this torrent.
    content_key: str = omit_empty("")
    stale: bool = False
    # Attributed to one of your trackers, yet also announcing to a host
    # that belongs to none of them.
    public_trackers: bool = False
    # Running, yet none of its trackers has answered for a while.
    not_announced: bool = False
    note: str = omit_empty("")

    @property
    def ref(self) -> TorrentRef:
        return TorrentRef(instance=self.instance, hash=self.hash)


class TorrentTracker(APIModel):
    """One announce entry of a torrent."""

    # Passkey-stripped before it leaves the process.
    url: str = ""
    host: str = ""
    status: int = 0
    message: str = omit_empty("")


# ── Trackers and policy ──────────────────────────────────────────────────


class Policy(APIModel):
    """A tracker's locally-declared obligations.

    Every field is optional; ``None`` means "no obligation tracked", which
    is different from zero.
    """

    min_seed_time: int | None = omit_empty(None)  # seconds
    min_ratio: float | None = omit_empty(None)
    hnr_window: int | None = omit_empty(None)  # seconds
    target_ratio: float | None = omit_empty(None)
    max_active: int | None = omit_empty(None)
    require_both: bool = False
    notes: str = omit_empty("")

    @property
    def tracked(self) -> bool:
        """Whether the policy declares any obligation at all."""
        return self.min_seed_time is not None or self.min_ratio is not None


ENGINE_GAZELLE = "gazelle"
ENGINE_UNIT3D = "unit3d"
ENGINE_XBTIT = "xbtit"
ENGINE_CUSTOM = "custom"
ENGINE_MAM = "mam"
AUTH_API_KEY = "api_key"
AUTH_PASSWORD = "password"
AUTH_COOKIE = "cookie"
#: The site engines tm can log into, and how each can be authenticated,
#: best first.
ENGINE_AUTHS = {
    ENGINE_GAZELLE: (AUTH_API_KEY, AUTH_PASSWORD),
    ENGINE_UNIT3D: (AUTH_PASSWORD, AUTH_COOKIE),
    ENGINE_XBTIT: (AUTH_PASSWORD, AUTH_COOKIE),
    ENGINE_CUSTOM: (AUTH_PASSWORD, AUTH_COOKIE),
    ENGINE_MAM: (AUTH_COOKIE,),
}

RULE_LABEL = "label"
RULE_REGEX = "regex"
RULE_KINDS = (RULE_LABEL, RULE_REGEX)

#: Every figure a reading has, and the kind of value each is.
FIGURES = {
    "uploaded": "size",
    "downloaded": "size",
    "ratio": "ratio",
    "required_ratio": "ratio",
    "buffer": "size",
    "bonus": "number",
    "seeding": "count",
    "leeching": "count",
    "hit_and_runs": "count",
}


class RecipeLogin(APIModel):
    """Which form on which page logs in, and its two fields."""

    url: str = ""
    #: Among the page's forms, in page order.
    form: int = 0
    username_field: str = ""
    password_field: str = ""


class RecipeStep(APIModel):
    """A page to read. Its URL may name {username} and anything an earlier
    step captured; its captures are regexes over its raw HTML, the first
    group kept."""

    url: str = ""
    captures: dict[str, str] = Field(default_factory=dict)


class RecipeRule(APIModel):
    """Where one figure is: on which step's page, and how — the value after
    a label, or the first group of a regex over the page's text."""

    step: int = 0
    kind: str = RULE_LABEL
    pattern: str = ""


class Recipe(APIModel):
    """How to read a tracker on no known software: log in, read pages, pick
    each figure out. Built in the workbench; it holds no secret."""

    #: None logs in with a pasted cookie instead.
    login: RecipeLogin | None = None
    #: Text only a logged-in page has.
    logged_in: str = "logout"
    steps: list[RecipeStep] = Field(default_factory=list)
    fields: dict[str, RecipeRule] = Field(default_factory=dict)


#: Headers the connection or the login sets, which a setting must not.
MANAGED_HEADERS = frozenset(
    {
        "host",
        "cookie",
        "content-length",
        "content-type",
        "transfer-encoding",
        "connection",
        "authorization",
    }
)
_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")


def header_lines(text: str) -> list[tuple[str, str]]:
    """Headers written one "Name: value" per line; blank lines are skipped.
    A line that is not a header, or names one tm sets itself, is a
    ValueError saying which."""
    out: list[tuple[str, str]] = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        name, colon, value = line.partition(":")
        name, value = name.strip(), value.strip()
        if not colon or not _HEADER_NAME.match(name) or not value or "\0" in value:
            raise ValueError(f"line {number} is not a header: write it Name: value")
        if name.lower() in MANAGED_HEADERS:
            raise ValueError(f"line {number}: {name} is set by tm itself, and cannot be")
        out.append((name, value))
    return out


class SiteIdentity(APIModel):
    """How tm presents itself to tracker sites. Empty is tm's own
    User-Agent, and no Accept-Language."""

    user_agent: str = ""
    accept_language: str = ""
    # Added after the rest, one "Name: value" per line; one may replace a
    # header the identity would send.
    extra_headers: str = ""


class TrackerAccount(APIModel):
    """Your account on a tracker's site. The secret — API key, password or
    cookie — and the session a login returned never leave the store."""

    engine: str = ""
    base_url: str = ""
    auth: str = ""
    username: str = ""
    secret: str = Field(default="", exclude=True)
    session: dict[str, str] = Field(default_factory=dict, exclude=True)
    has_secret: bool = False
    undecryptable: bool = omit_empty(False)
    enabled: bool = True
    # Through FlareSolverr's browser, for a site behind a bot check.
    via_flaresolverr: bool = False
    # The custom engine's recipe.
    recipe: Recipe | None = omit_empty(None)
    # Its own browser identity; None uses the common one.
    identity: SiteIdentity | None = None
    last_attempt_at: int = omit_empty(0)
    last_success_at: int = omit_empty(0)
    last_error: str = omit_empty("")


class TrackerStats(APIModel):
    """One reading of your stats on a tracker's site. A figure the site does
    not show is None, not 0."""

    at: int = 0
    uploaded: int | None = None
    downloaded: int | None = None
    ratio: float | None = None
    required_ratio: float | None = None
    # How much more can be downloaded before the ratio falls below the
    # required one; None where there is no requirement or it is not shown.
    buffer: int | None = None
    bonus: float | None = None
    seeding: int | None = None
    leeching: int | None = None
    hit_and_runs: int | None = None
    user_class: str = ""
    # Typed in by hand, not read from the site.
    manual: bool = omit_empty(False)


class RatioEstimate(APIModel):
    """The ratio now, projected from a hand-typed reading and the traffic
    tm saw on this tracker's torrents since. Freeleech, bonuses and
    torrents outside qBittorrent make it drift; a new reading resets it."""

    base_at: int = 0
    ratio: float | None = None
    uploaded: int = 0
    downloaded: int = 0
    gained_uploaded: int = 0
    gained_downloaded: int = 0


class Tracker(APIModel):
    """A site, identified by its announce hosts. Distinct from an announce URL."""

    id: int = Field(default=0, exclude=True)
    slug: str = ""
    name: str = ""
    site_url: str = omit_empty("")
    prowlarr_id: int = omit_empty(0)
    prowlarr_synced: bool = False
    hosts: list[str] = omit_empty(factory=list)
    policy: Policy | None = omit_empty(None)
    # When Prowlarr first saw its indexer fail; 0 while healthy.
    failing_since: int = omit_empty(0)
    # Gone for good: its torrents are no live copy, and the library leaves
    # it out of WITH / IGNORED / WITHOUT.
    retired: bool = False

    # Aggregates.
    torrents: int = 0
    size_bytes: int = 0
    uploaded: int = 0
    at_risk: int = 0
    breached: int = 0
    not_announced: int = 0
    # How many library subcategories it has an answer for.
    allowed_subcategories: int = 0
    ignored_subcategories: int = 0
    # Your account on its site, and the latest reading from it.
    account: TrackerAccount | None = omit_empty(None)
    site_stats: TrackerStats | None = omit_empty(None)
    ratio_estimate: RatioEstimate | None = omit_empty(None)


class Category(APIModel):
    """One entry of a tracker's taxonomy, from Prowlarr."""

    id: int = 0
    newznab: int = omit_empty(0)
    name: str = ""
    parent: int = omit_empty(0)


# ── History and audit ────────────────────────────────────────────────────


class Sample(APIModel):
    """One point of a torrent's history."""

    # Serialises as "t" because the chart code reads that; the Python
    # name stays `bucket` so call sites say what they mean.
    bucket: int = Field(default=0, serialization_alias="t")
    uploaded: int = 0
    downloaded: int = 0
    ratio: float = 0.0
    up_speed: int = 0


class AuditEntry(APIModel):
    """One write action, as recorded for the audit log."""

    id: int = 0
    at: int = 0
    actor: str = ""
    action: str = ""
    instance: int = omit_empty(0)
    targets: list[TorrentRef] = Field(default_factory=list)
    params: str = omit_empty("")
    outcome: str = ""
    detail: str = omit_empty("")
    duration_ms: int = 0


class Delta(APIModel):
    """What the poller produces and the SSE hub forwards.

    Changed entries carry only the fields that moved, plus the key.
    """

    changed: list[dict[str, Any]] = omit_empty(factory=list)
    removed: list[TorrentRef] = omit_empty(factory=list)

    @property
    def empty(self) -> bool:
        """Whether the delta would tell a client nothing."""
        return not self.changed and not self.removed


# ── Content identity ─────────────────────────────────────────────────────


class Content(APIModel):
    """One torrent's content identity, keyed by infohash because that is
    what it is a property of."""

    infohash: str = ""
    status: ContentStatus = CONTENT_OK
    algo: int = 0
    layout_key: str = omit_empty("")
    loose_key: str = omit_empty("")
    piece_digest: str = omit_empty("")
    piece_length: int = omit_empty(0)
    file_count: int = 0
    content_size: int = 0
    private: bool = False
    base_name: str = omit_empty("")
    attempts: int = omit_empty(0)
    last_error: str = omit_empty("")
    scanned_at: int = omit_empty(0)


class ContentGroup(APIModel):
    """A set of torrents that carry the same content."""

    key: str = ""
    sample_name: str = ""
    content_size: int = 0
    file_count: int = 0

    # members counts (instance, infohash) pairs; hashes counts distinct
    # infohashes. They differ when the same torrent sits on two instances.
    members: int = 0
    hashes: int = 0

    # How many distinct piece digests the group holds. One means every
    # member is proven byte-identical. More than one means at least one
    # member could not be *proven* identical — usually a different piece
    # length — which is not the same as being different.
    variants: int = 0
    verified: bool = False

    # Counts members whose announce list has not been fetched yet. While it
    # is non-zero the tracker sets below are incomplete, and callers must
    # not present "missing from" as an answer.
    unattributed: int = 0

    on: list[TrackerRef] = Field(default_factory=list)
    missing_from: list[TrackerRef] = Field(default_factory=list)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def attribution_pending(self) -> bool:
        """Whether the tracker sets are still incomplete, in which case
        "missing from" would be confidently wrong.

        A computed field, not a plain property: the group panel reads it off
        the JSON, and a property alone never serialises.
        """
        return self.unattributed > 0


class ContentMember(Torrent):
    """One torrent inside a group."""

    piece_digest: str = omit_empty("")
    # Indexes the distinct piece digests within the group, so the UI can
    # say which members agree with which.
    variant: int = 0
    # Shares a piece digest with at least one other member, which proves
    # their content is byte-identical.
    verified: bool = False


class ScanState(APIModel):
    """The content scan's persisted progress."""

    paused: bool = False
    sweep: int = 0
    sweep_started: int = omit_empty(0)
    last_run_at: int = omit_empty(0)
    scanned_total: int = 0
    cursor: str = Field(default="", exclude=True)


# ── The library ──────────────────────────────────────────────────────────

#: How a subcategory recognises a title. See docs/library.md.
KIND_MOVIE = "movie"
KIND_SERIES = "series"
KIND_MUSIC = "music"
KIND_BOOK = "book"
KIND_GENERIC = "generic"
KINDS = (KIND_MOVIE, KIND_SERIES, KIND_MUSIC, KIND_BOOK, KIND_GENERIC)


class QbitMapping(APIModel):
    """One qBittorrent category name mapped onto a subcategory."""

    name: str = ""
    # The name tm writes when it sets a torrent's category. The others are
    # aliases, recognised when reading.
    primary: bool = False


class LibraryCategory(APIModel):
    """A category or subcategory, with what it holds.

    Top-level categories are containers: ``parent`` is 0, ``kind`` is empty,
    and ``qbit`` is always empty because only subcategories hold content.
    """

    id: int = 0
    parent: int = 0
    name: str = ""
    slug: str = ""
    # "video/movies": the URL segment pair and the CLI's way to name one.
    path: str = ""
    position: int = 0
    kind: str = ""
    works: int = 0
    releases: int = 0
    qbit: list[QbitMapping] = Field(default_factory=list)
    children: list[LibraryCategory] = Field(default_factory=list)


#: A tracker's answer for one subcategory. "unset" is the absence of one.
TRACKER_ALLOWED = "allowed"
TRACKER_IGNORED = "ignored"
TRACKER_UNSET = "unset"
TRACKER_STATES = (TRACKER_ALLOWED, TRACKER_IGNORED, TRACKER_UNSET)


class TrackerSubcategory(APIModel):
    """Whether a tracker takes one subcategory: allowed (counted as WITHOUT
    where missing), ignored (IGNORED), or unset (not counted)."""

    id: int = 0
    name: str = ""
    path: str = ""
    kind: str = ""
    category: str = ""
    state: str = TRACKER_UNSET


class QbitCategoryUse(APIModel):
    """A qBittorrent category name in use on the instances."""

    name: str = ""
    torrents: int = 0
    # The subcategory it maps to; 0 and empty when it is not mapped yet.
    subcategory: int = 0
    path: str = ""


class HeldCopy(APIModel):
    """One torrent tm holds for a release, on one instance."""

    instance: int = 0
    instance_name: str = ""
    hash: str = ""
    # The torrent's qBittorrent category, as the instance reports it.
    category: str = ""
    # The tracker it is attributed to; empty when unattributed.
    tracker: str = ""


class TrackerCounts(APIModel):
    """WITH / IGNORED / WITHOUT for one row, over the trackers that count:
    those you hold torrents on or have a policy for, plus any an import
    recorded presence on. Each tracker is in exactly one of the three."""

    present: int = 0
    ignored: int = 0
    missing: int = 0


class ReleasePresence(APIModel):
    """Presence on a tracker known from an import rather than a held
    torrent: a snapshot, dated."""

    tracker: str = ""
    url: str = omit_empty("")
    source: str = ""
    seen_at: int = 0


IMAGE_ALLOWED = "allowed"
IMAGE_BLOCKED = "blocked"
IMAGE_STATES = (IMAGE_ALLOWED, IMAGE_BLOCKED)


class ImageDomain(APIModel):
    """A site a presentation's images may, or may not, be loaded from."""

    domain: str = ""
    state: str = ""
    decided_at: int = 0


class WorkText(APIModel):
    """One text attached to a work's release: an imported description
    (``sharewood``, ``lacale``) or NFO (``nfo``), or the screenshots pasted
    while preparing an upload of it (``screenshots``)."""

    release: int = 0
    kind: str = ""
    body: str = ""


class LibraryRelease(APIModel):
    """One specific upload, and where it has been filed."""

    id: int = 0
    name: str = ""
    size: int = 0
    # 0 when unknown: a catalogue entry imported without its .torrent.
    file_count: int = 0
    origin: str = ""
    # manual | legacy | qbit, or empty while Unsorted.
    placed_by: str = ""
    # 0 while Unsorted.
    work: int = 0
    season: int | None = None
    season_to: int | None = None
    episode_from: int | None = None
    episode_to: int | None = None
    held: list[HeldCopy] = Field(default_factory=list)
    # A held torrent whose qBittorrent category is not one of its
    # subcategory's names, while that subcategory has a primary to apply.
    qbit_mismatch: bool = False
    # Filled in by the work view only.
    presence: list[ReleasePresence] = Field(default_factory=list)
    texts: list[str] = Field(default_factory=list)
    trackers: TrackerCounts | None = None


class WorkRow(APIModel):
    """One row of a library list: a title and what it adds up to."""

    id: int = 0
    title: str = ""
    year: int = 0
    kind: str = ""
    subcategory: int = 0
    subcategory_name: str = ""
    path: str = ""
    releases: int = 0
    # Of the primary release — held first, then the largest — except for a
    # series, where it is the total over its releases.
    size: int = 0
    file_count: int = 0
    held: bool = False
    # Series and books: how many seasons, and how many distinct positions
    # (episodes, volumes) the releases cover.
    seasons: int = 0
    episodes: int = 0
    trackers: TrackerCounts = Field(default_factory=TrackerCounts)
    locked: bool = False
    # Bytes of its files on disk that no live torrent holds.
    unseeded_size: int = 0


class DiskStatus(APIModel):
    """The last disk scan, and what it found unseeded."""

    enabled: bool = False
    running: bool = False
    started_at: int = 0
    finished_at: int = 0
    items: int = 0
    torrents: int = 0
    missing: int = 0
    error: str = ""
    unseeded_items: int = 0
    unseeded_size: int = 0


class HealthBucket(APIModel):
    """One hour of probes of one target."""

    start: int = 0
    probes: int = 0
    ok: int = 0
    # Mean answer time of the probes that got an answer, in milliseconds.
    ms: int = 0


class HealthTarget(APIModel):
    """One probed address of a tracker: its site, or an announce host."""

    kind: str = ""
    target: str = ""
    up: bool = False
    last_at: int = 0
    last_status: int = 0
    last_ms: int = 0
    last_error: str = ""
    # Share of probes that got an answer, None without any in the window.
    uptime_24h: float | None = None
    uptime_7d: float | None = None
    uptime_30d: float | None = None
    hours: list[HealthBucket] = Field(default_factory=list)


class TrackerHealth(APIModel):
    slug: str = ""
    name: str = ""
    retired: bool = False
    targets: list[HealthTarget] = Field(default_factory=list)


class TrackerState(APIModel):
    """Where one tracker stands for a work, and why."""

    slug: str = ""
    name: str = ""
    # present | ignored | missing
    state: str = ""
    # present: held | imported. ignored: category | parent | work.
    via: str = ""
    url: str = omit_empty("")
    seen_at: int = omit_empty(0)
    # Whether a per-work override is set, and which way.
    override: bool | None = None


class PositionEntry(APIModel):
    """One episode, episode range, season pack or volume, and the
    releases covering it."""

    label: str = ""
    episode_from: int | None = None
    episode_to: int | None = None
    releases: list[int] = Field(default_factory=list)
    trackers: TrackerCounts = Field(default_factory=TrackerCounts)


class PositionGroup(APIModel):
    """A season (or, for a book, its volumes) and what it holds."""

    label: str = ""
    season: int | None = None
    season_to: int | None = None
    entries: list[PositionEntry] = Field(default_factory=list)
    trackers: TrackerCounts = Field(default_factory=TrackerCounts)


class WorkDetail(APIModel):
    work: WorkRow = Field(default_factory=WorkRow)
    overview: str = ""
    tmdb_id: int = 0
    tmdb_type: str = ""
    tmdb_state: str = ""
    trackers: list[TrackerState] = Field(default_factory=list)
    releases: list[LibraryRelease] = Field(default_factory=list)
    groups: list[PositionGroup] = Field(default_factory=list)


# ── Preparing an upload ──────────────────────────────────────────────────


class UploadTemplate(APIModel):
    """One tracker's upload rules.

    It is data, not code: each tracker's requirements differ, and encoding
    them as a form an operator fills in once means a new tracker never
    needs a release. Nothing here logs into anything — the tool prepares an
    upload and hands it over.
    """

    tracker: str = Field(default="", alias="tracker")
    enabled: bool = True

    title_format: str = ""
    description: str = ""

    source_flag: str = ""
    set_private: bool = True

    # Carries a passkey, so it is encrypted at rest and never serialised.
    # announce_set says whether one is stored.
    announce_url: str = Field(default="", exclude=True)
    announce_set: bool = False
    undecryptable: bool = omit_empty(False)

    min_description: int = 0
    default_category: int = omit_empty(0)
    upload_url: str = omit_empty("")
    rules: str = omit_empty("")
    updated_at: int = omit_empty(0)


class ContentDraft(APIModel):
    """What was typed about a release last time.

    Keyed by content, not by tracker: mediainfo and screenshots describe
    the release itself, so the second upload of the same release elsewhere
    should not ask for them again.
    """

    layout_key: str = ""
    title: str = ""
    mediainfo: str = ""
    nfo: str = ""
    screenshots: str = ""
    notes: str = ""
    updated_at: int = omit_empty(0)

    @property
    def empty(self) -> bool:
        """Whether the draft holds nothing worth remembering."""
        return not (self.title or self.mediainfo or self.nfo or self.screenshots or self.notes)


# ── State classification ─────────────────────────────────────────────────

_STATE_GROUPS: dict[str, str] = {
    state: group
    for group, states in {
        "downloading": (
            "downloading",
            "metaDL",
            "forcedDL",
            "allocating",
            "queuedDL",
            "stalledDL",
            "forcedMetaDL",
        ),
        "seeding": ("uploading", "forcedUP", "stalledUP", "queuedUP"),
        "paused": ("pausedDL", "pausedUP", "stoppedDL", "stoppedUP"),
        "checking": ("checkingDL", "checkingUP", "checkingResumeData", "moving"),
        "errored": ("error", "missingFiles", "unknown"),
    }.items()
    for state in states
}


def state_group(state: str) -> str:
    """Map a qBittorrent state string to the coarse bucket used for
    filtering and metrics. The raw state is always kept alongside it.

    An unrecognised state groups as ``errored`` rather than being dropped:
    a state this build has never heard of is exactly the thing an operator
    should be shown, not hidden.
    """
    return _STATE_GROUPS.get(state, "errored")


def active(state: str) -> bool:
    """Whether a state means the torrent is doing something a tracker sees."""
    return state_group(state) in ("downloading", "seeding")


# ── Cross-seed ───────────────────────────────────────────────────────────

#: How a release found on another tracker compares with what is held.
#: proven: the same piece hashes — byte-identical, nothing to check.
#: exact: the same files at the same sizes; a recheck decides.
#: partial: most of it, small files missing or extra; needs hardlinks.
MATCH_PROVEN = "proven"
MATCH_EXACT = "exact"
MATCH_PARTIAL = "partial"
MATCH_NONE = "none"

MATCH_PENDING = "pending"
MATCH_APPROVED = "approved"
MATCH_REJECTED = "rejected"
MATCH_INJECTING = "injecting"
MATCH_CHECKING = "checking"
MATCH_SEEDING = "seeding"
MATCH_FAILED = "failed"
MATCH_NO_MATCH = "no_match"
MATCH_STATES = (
    MATCH_PENDING,
    MATCH_APPROVED,
    MATCH_REJECTED,
    MATCH_INJECTING,
    MATCH_CHECKING,
    MATCH_SEEDING,
    MATCH_FAILED,
    MATCH_NO_MATCH,
)

RUN_RUNNING = "running"
RUN_PAUSED = "paused"
RUN_CANCELLED = "cancelled"
RUN_DONE = "done"
RUN_FAILED = "failed"

LABELS = ("none", "tag", "category", "both")


class CrossSeedSettings(APIModel):
    """How cross-seed runs search, what they add on their own, and how what
    they add is labelled in qBittorrent."""

    auto_proven: bool = True
    partial: bool = False
    partial_threshold: float = 0.98
    small_file_bytes: int = 1024 * 1024
    size_tolerance: float = 0.02
    delay_s: int = 30
    research_days: int = 7
    min_size_bytes: int = 50 * 1024 * 1024
    label: str = "tag"
    tag: str = "cross-seed"
    category: str = "cross-seed"


class CrossSeedFilters(APIModel):
    """What a run looks at: torrents (of these instances and categories;
    empty is every one), and the data folders of instances with SSH."""

    instances: list[int] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    torrents: bool = True
    data: bool = False


class CrossSeedRun(APIModel):
    id: int = 0
    state: str = RUN_RUNNING
    trackers: list[int] = Field(default_factory=list)
    filters: CrossSeedFilters = Field(default_factory=CrossSeedFilters)
    again: bool = False
    position: int = 0
    total: int = 0
    searched: int = 0
    skipped: int = 0
    found: int = 0
    error: str = omit_empty("")
    started_at: int = 0
    finished_at: int = omit_empty(0)


class CrossSeedMatch(APIModel):
    """A release on another tracker, and how it compares with what is held.
    Its .torrent never leaves the store."""

    id: int = 0
    run_id: int = omit_empty(0)
    source_key: str = ""
    instance: int = 0
    instance_name: str = omit_empty("")
    source_hash: str = omit_empty("")
    source_name: str = ""
    save_path: str = ""
    tracker: TrackerRef | None = omit_empty(None)
    title: str = ""
    size: int = 0
    infohash: str = omit_empty("")
    kind: str = MATCH_NONE
    renamed: bool = False
    state: str = MATCH_PENDING
    evidence: dict[str, Any] = Field(default_factory=dict)
    error: str = omit_empty("")
    created_at: int = 0
    updated_at: int = 0


class InstanceSSH(APIModel):
    """How tm reaches an instance's storage over SSH. Paths are written as
    qBittorrent sees them; ``mappings`` says where that is on the host."""

    host: str = ""
    port: int = 22
    user: str = ""
    #: One "qBittorrent path => host path" per line.
    mappings: str = ""
    #: Folders whose entries are looked for on other trackers, one a line.
    data_roots: str = ""
    #: Where hardlinks for partial matches go: on the data's filesystem.
    link_dir: str = ""
    #: The host key recorded on the first successful test; read-only.
    host_key: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.host and self.user)
