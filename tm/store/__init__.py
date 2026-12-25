"""The SQLite database: the only package in the project that contains SQL.

``Store`` is composed from one mixin per subject area rather than being one
very long class, which keeps each file about the size of the Go file it
replaces. Every mixin derives from :class:`~tm.store.base.StoreBase`, so the
connection pool, the transaction helper and the revision counter are shared.
"""

from __future__ import annotations

from tm.store.accounts import AccountQueries, normalise_site_url
from tm.store.audit import AuditQueries, AuditSummary
from tm.store.auth import AuthQueries, Session, User
from tm.store.base import (
    DuplicateError,
    InvalidError,
    Migration,
    NotFoundError,
    SchemaStatus,
    StoreBase,
    StoreError,
    is_unique_violation,
    load_migrations,
    now,
    placeholders,
    split_tags,
)
from tm.store.browse import SORTS as WORK_SORTS
from tm.store.browse import BrowseQueries, Universe, WorkFilter, WorkPage
from tm.store.content import (
    ContentGroupDetail,
    ContentQueries,
    GroupFilter,
    GroupPage,
    ScanCandidate,
    ScanProgress,
)
from tm.store.crossseed import CrossSeedQueries, RunSource, SourceTorrent
from tm.store.deferred import DeferredWrites
from tm.store.disk import DiskQueries
from tm.store.filter import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    SORT_COLUMNS,
    Cursor,
    Filter,
    decode_cursor,
    encode_cursor,
)
from tm.store.health import HealthQueries
from tm.store.history import SAMPLE_BUCKET, HistoryQueries, RollupPoint, Stats
from tm.store.hosts import host_from_announce, is_unregistered, normalise_host, registrable_domain
from tm.store.images import ImageDomainQueries
from tm.store.instances import InstanceQueries
from tm.store.library import UNSORTED, LibraryQueries, slugify
from tm.store.prowlarr import ProwlarrConfig, ProwlarrQueries
from tm.store.releases import (
    PLACEMENTS,
    AssignReport,
    CatalogueItem,
    ImportCounts,
    ReleaseQueries,
    SyncReport,
    UnsortedFilter,
    UnsortedPage,
    WriteBack,
)
from tm.store.tmdb import TMDB_KINDS, TmdbCandidate, TmdbConfig, TmdbQueries, TmdbTarget
from tm.store.torrents import TorrentPage, TorrentQueries
from tm.store.trackers import (
    CategoryUsage,
    RiskUpdate,
    TagUsage,
    TrackerQueries,
    UnattributedHost,
)
from tm.store.upload import UploadQueries


class Store(
    TorrentQueries,
    InstanceQueries,
    TrackerQueries,
    AuthQueries,
    HistoryQueries,
    AuditQueries,
    ContentQueries,
    UploadQueries,
    ProwlarrQueries,
    LibraryQueries,
    ReleaseQueries,
    BrowseQueries,
    TmdbQueries,
    ImageDomainQueries,
    AccountQueries,
    CrossSeedQueries,
    DiskQueries,
    HealthQueries,
    DeferredWrites,
):
    """The database handle. See :class:`~tm.store.base.StoreBase`."""


__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "PLACEMENTS",
    "SAMPLE_BUCKET",
    "SORT_COLUMNS",
    "TMDB_KINDS",
    "UNSORTED",
    "WORK_SORTS",
    "AccountQueries",
    "AssignReport",
    "AuditSummary",
    "BrowseQueries",
    "CatalogueItem",
    "CategoryUsage",
    "ContentGroupDetail",
    "CrossSeedQueries",
    "Cursor",
    "DiskQueries",
    "DuplicateError",
    "Filter",
    "GroupFilter",
    "GroupPage",
    "HealthQueries",
    "ImportCounts",
    "InvalidError",
    "LibraryQueries",
    "Migration",
    "NotFoundError",
    "ProwlarrConfig",
    "ReleaseQueries",
    "RiskUpdate",
    "RollupPoint",
    "RunSource",
    "ScanCandidate",
    "ScanProgress",
    "SchemaStatus",
    "Session",
    "SourceTorrent",
    "Stats",
    "Store",
    "StoreBase",
    "StoreError",
    "SyncReport",
    "TagUsage",
    "TmdbCandidate",
    "TmdbConfig",
    "TmdbQueries",
    "TmdbTarget",
    "TorrentPage",
    "UnattributedHost",
    "Universe",
    "UnsortedFilter",
    "UnsortedPage",
    "User",
    "WorkFilter",
    "WorkPage",
    "WriteBack",
    "decode_cursor",
    "encode_cursor",
    "host_from_announce",
    "is_unique_violation",
    "is_unregistered",
    "load_migrations",
    "normalise_host",
    "normalise_site_url",
    "now",
    "placeholders",
    "registrable_domain",
    "slugify",
    "split_tags",
]
