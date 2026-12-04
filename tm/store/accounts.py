"""Your accounts on trackers' sites, and the stats read from them.

The secret — an API key, a password, or a pasted session cookie — and the
cookies a login returned are sealed like an instance password: bound to the
tracker, never served. See docs/trackers.md.
"""

from __future__ import annotations

import json
import re
from itertools import pairwise
from typing import Any
from urllib.parse import urlsplit

from tm import secret
from tm.models import (
    AUTH_PASSWORD,
    ENGINE_AUTHS,
    ENGINE_CUSTOM,
    FIGURES,
    RULE_KINDS,
    RULE_REGEX,
    RatioEstimate,
    Recipe,
    SiteIdentity,
    TrackerAccount,
    TrackerStats,
    header_lines,
)
from tm.store.base import InvalidError, NotFoundError, StoreBase, now

__all__ = ["AccountQueries", "normalise_site_url"]

_COLUMNS = """engine, base_url, auth, username, secret_enc, session_enc, enabled,
              last_attempt_at, last_success_at, last_error, via_flaresolverr, recipe,
              identity"""
_STATS = """at, uploaded, downloaded, ratio, required_ratio, buffer, bonus, seeding,
            leeching, hit_and_runs, user_class, manual"""


def normalise_site_url(url: str) -> str:
    """The site's root: scheme and host, and a path prefix if it has one."""
    value = url.strip().rstrip("/")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise InvalidError(f"{url!r} is not a site address (https://tracker.example)")
    if parts.query or parts.fragment:
        raise InvalidError("the site address takes no query or fragment")
    return value


def clean_identity(identity: SiteIdentity) -> SiteIdentity:
    """An identity as it is kept: trimmed, blank header lines dropped. A
    header value cannot hold a line break: one would let a stored setting
    write headers of its own."""
    clean = SiteIdentity(
        user_agent=identity.user_agent.strip(),
        accept_language=identity.accept_language.strip(),
        extra_headers="\n".join(
            line.strip() for line in identity.extra_headers.splitlines() if line.strip()
        ),
    )
    try:
        header_lines(clean.extra_headers)
    except ValueError as err:
        raise InvalidError(f"extra headers: {err}") from err
    if len(clean.extra_headers) > 4000:
        raise InvalidError("extra headers: at most 4000 characters")
    for label, value in (
        ("User-Agent", clean.user_agent),
        ("Accept-Language", clean.accept_language),
    ):
        if any(c in value for c in "\r\n\0") or len(value) > 512:
            raise InvalidError(f"the {label} must be one line, at most 512 characters")
    return clean


def _check_recipe(recipe: Recipe | None, auth: str) -> None:
    """A recipe the reader can run, or a sentence saying what is wrong."""
    if recipe is None or not recipe.steps or not recipe.fields:
        raise InvalidError("a custom tracker needs a recipe: at least one page and one figure")
    if auth == AUTH_PASSWORD:
        login = recipe.login
        if login is None or not login.url or not login.username_field or not login.password_field:
            raise InvalidError(
                "logging in with a password, the recipe needs the login page and its fields"
            )
        # A path is taken on the site; a full address must be a web one.
        if "://" in login.url:
            normalise_site_url(login.url)
    for number, step in enumerate(recipe.steps, 1):
        if not step.url.strip():
            raise InvalidError(f"page {number} has no address")
        for name, pattern in step.captures.items():
            if not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
                raise InvalidError(f"page {number}: {name!r} is not a name (lowercase, _, digits)")
            _compiles(pattern, name)
    for figure, rule in recipe.fields.items():
        if figure not in FIGURES:
            raise InvalidError(f"no figure {figure!r}; expected one of {', '.join(FIGURES)}")
        if rule.kind not in RULE_KINDS:
            raise InvalidError(f"{figure}: a rule is a {' or a '.join(RULE_KINDS)}")
        if not 0 <= rule.step < len(recipe.steps):
            raise InvalidError(f"{figure}: there is no page {rule.step + 1}")
        if not rule.pattern.strip():
            raise InvalidError(f"{figure}: the rule is empty")
        if rule.kind == RULE_REGEX:
            _compiles(rule.pattern, figure)


def _compiles(pattern: str, what: str) -> None:
    try:
        compiled = re.compile(pattern)
    except re.error as err:
        raise InvalidError(f"{what}: the regex does not compile: {err}") from err
    if compiled.groups < 1:
        raise InvalidError(f"{what}: the regex needs a group, (…), around the value")


def _stats(row: Any) -> TrackerStats:
    return TrackerStats(
        at=row[0],
        uploaded=row[1],
        downloaded=row[2],
        ratio=row[3],
        required_ratio=row[4],
        buffer=row[5],
        bonus=row[6],
        seeding=row[7],
        leeching=row[8],
        hit_and_runs=row[9],
        user_class=row[10] or "",
        manual=bool(row[11]),
    )


class AccountQueries(StoreBase):
    """Mixed into :class:`tm.store.Store`."""

    def _account(self, tracker_id: int, row: Any, *, open_secrets: bool) -> TrackerAccount:
        account = TrackerAccount(
            engine=row[0],
            base_url=row[1],
            auth=row[2],
            username=row[3],
            has_secret=row[4] is not None,
            enabled=bool(row[6]),
            last_attempt_at=row[7] or 0,
            last_success_at=row[8] or 0,
            last_error=row[9] or "",
            via_flaresolverr=bool(row[10]),
            recipe=Recipe.model_validate_json(row[11]) if row[11] else None,
            identity=SiteIdentity.model_validate_json(row[12]) if row[12] else None,
        )
        if open_secrets and self.box is not None:
            try:
                if row[4] is not None:
                    account.secret = self.box.open(row[4], secret.ad("tracker-account", tracker_id))
                if row[5] is not None:
                    account.session = json.loads(
                        self.box.open(row[5], secret.ad("tracker-session", tracker_id))
                    )
            except secret.UndecryptableError:
                account.undecryptable = True
                account.secret, account.session = "", {}
        return account

    async def get_tracker_account(
        self, tracker_id: int, *, open_secrets: bool = False
    ) -> TrackerAccount:
        row = await self.fetch_one(
            f"SELECT {_COLUMNS} FROM tracker_accounts WHERE tracker_id = ?", (tracker_id,)
        )
        if row is None:
            raise NotFoundError("no account is set for this tracker")
        return self._account(tracker_id, row, open_secrets=open_secrets)

    async def set_tracker_account(
        self,
        tracker_id: int,
        *,
        engine: str,
        base_url: str,
        auth: str,
        username: str = "",
        secret_value: str | None = None,
        enabled: bool = True,
        via_flaresolverr: bool = False,
        recipe: Recipe | None = None,
    ) -> TrackerAccount:
        """Create or change the account. ``secret_value`` None keeps the
        stored one — possible only while the way of logging in is the same.
        Any change to where or how tm logs in drops the saved session."""
        if engine not in ENGINE_AUTHS:
            raise InvalidError(
                f"unknown engine {engine!r}; expected one of {', '.join(ENGINE_AUTHS)}"
            )
        if auth not in ENGINE_AUTHS[engine]:
            raise InvalidError(
                f"{engine} logs in with {' or '.join(ENGINE_AUTHS[engine])}, not {auth!r}"
            )
        base_url = normalise_site_url(base_url)
        username = username.strip()
        if engine == ENGINE_CUSTOM:
            _check_recipe(recipe, auth)
        else:
            recipe = None
        if auth == "password" and not username:
            raise InvalidError("a password login needs the username")
        if self.box is None:
            raise InvalidError("no encryption key: credentials cannot be stored")

        async with self.transaction() as conn:
            async with conn.execute(
                """SELECT engine, base_url, auth, username, via_flaresolverr
                   FROM tracker_accounts WHERE tracker_id = ?""",
                (tracker_id,),
            ) as cursor:
                before = await cursor.fetchone()
            # A session belongs to where and how it was made: FlareSolverr's
            # browser holds cookies of its own.
            same_login = before is not None and tuple(before) == (
                engine,
                base_url,
                auth,
                username,
                int(via_flaresolverr),
            )
            if secret_value is None or not secret_value.strip():
                if before is None or before[2] != auth:
                    raise InvalidError(f"the {auth.replace('_', ' ')} is needed")
                sealed_secret = None
            else:
                sealed_secret = self.box.seal(
                    secret_value.strip(), secret.ad("tracker-account", tracker_id)
                )
            if before is None:
                await conn.execute(
                    """INSERT INTO tracker_accounts
                         (tracker_id, engine, base_url, auth, username, secret_enc, enabled,
                          via_flaresolverr, recipe)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        tracker_id,
                        engine,
                        base_url,
                        auth,
                        username,
                        sealed_secret,
                        enabled,
                        via_flaresolverr,
                        recipe.model_dump_json() if recipe else "",
                    ),
                )
            else:
                await conn.execute(
                    """UPDATE tracker_accounts SET engine = ?, base_url = ?, auth = ?,
                         username = ?, enabled = ?, via_flaresolverr = ?, recipe = ?,
                         secret_enc = COALESCE(?, secret_enc),
                         session_enc = CASE WHEN ? THEN session_enc ELSE NULL END,
                         last_error = CASE WHEN ? THEN last_error ELSE '' END
                       WHERE tracker_id = ?""",
                    (
                        engine,
                        base_url,
                        auth,
                        username,
                        enabled,
                        via_flaresolverr,
                        recipe.model_dump_json() if recipe else "",
                        sealed_secret,
                        same_login and sealed_secret is None,
                        same_login and sealed_secret is None,
                        tracker_id,
                    ),
                )
        self.bump_revision()
        return await self.get_tracker_account(tracker_id)

    async def delete_tracker_account(self, tracker_id: int) -> None:
        """Forget the account and its session. Readings already taken stay."""
        if (
            await self.execute("DELETE FROM tracker_accounts WHERE tracker_id = ?", (tracker_id,))
            == 0
        ):
            raise NotFoundError("no account is set for this tracker")
        self.bump_revision()

    async def save_site_session(self, tracker_id: int, cookies: dict[str, str]) -> None:
        """Keep the cookies a login returned, so the next reading need not
        log in again. An empty dict forgets them."""
        sealed = (
            self.box.seal(json.dumps(cookies), secret.ad("tracker-session", tracker_id))
            if cookies and self.box is not None
            else None
        )
        await self.execute(
            "UPDATE tracker_accounts SET session_enc = ? WHERE tracker_id = ?",
            (sealed, tracker_id),
        )

    async def accounts_due(self, older_than: int) -> list[int]:
        """Enabled accounts not tried since ``older_than``, longest waiting first."""
        rows = await self.fetch_all(
            """SELECT tracker_id FROM tracker_accounts
               WHERE enabled = 1 AND COALESCE(last_attempt_at, 0) < ?
               ORDER BY COALESCE(last_attempt_at, 0), tracker_id""",
            (older_than,),
        )
        return [int(r[0]) for r in rows]

    async def record_site_stats(
        self, tracker_id: int, stats: TrackerStats, *, from_site: bool = True
    ) -> TrackerStats:
        """Store a reading. ``from_site=False`` is one typed in by hand: it
        says nothing about whether tm can log into the site, so the
        account's last attempt and error are left as they are."""
        stats.at = stats.at or now()
        stats.manual = not from_site
        async with self.transaction() as conn:
            await conn.execute(
                f"""INSERT OR REPLACE INTO tracker_stats (tracker_id, {_STATS})
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    tracker_id,
                    stats.at,
                    stats.uploaded,
                    stats.downloaded,
                    stats.ratio,
                    stats.required_ratio,
                    stats.buffer,
                    stats.bonus,
                    stats.seeding,
                    stats.leeching,
                    stats.hit_and_runs,
                    stats.user_class,
                    int(stats.manual),
                ),
            )
            if from_site:
                await conn.execute(
                    """UPDATE tracker_accounts SET last_attempt_at = ?, last_success_at = ?,
                         last_error = '' WHERE tracker_id = ?""",
                    (stats.at, stats.at, tracker_id),
                )
        self.bump_revision()
        return stats

    async def record_site_failure(self, tracker_id: int, error: str) -> None:
        await self.execute(
            "UPDATE tracker_accounts SET last_attempt_at = ?, last_error = ? WHERE tracker_id = ?",
            (now(), error, tracker_id),
        )
        self.bump_revision()

    async def site_stats_history(self, tracker_id: int, limit: int = 365) -> list[TrackerStats]:
        """Readings, newest first."""
        rows = await self.fetch_all(
            f"""SELECT {_STATS} FROM tracker_stats WHERE tracker_id = ?
                ORDER BY at DESC LIMIT ?""",
            (tracker_id, limit),
        )
        return [_stats(r) for r in rows]

    async def site_stats_since(self, since: int) -> list[tuple[str, str, list[TrackerStats]]]:
        """Every tracker's readings since ``since``, oldest first:
        (slug, name, readings), by name — for charts across trackers."""
        rows = await self.fetch_all(
            f"""SELECT k.slug, k.name, {", ".join(f"s.{c.strip()}" for c in _STATS.split(","))}
                FROM tracker_stats s JOIN trackers k ON k.id = s.tracker_id
                WHERE s.at >= ?
                ORDER BY k.name COLLATE NOCASE, k.slug, s.at""",
            (since,),
        )
        out: list[tuple[str, str, list[TrackerStats]]] = []
        for row in rows:
            if not out or out[-1][0] != row[0]:
                out.append((row[0], row[1], []))
            out[-1][2].append(_stats(row[2:]))
        return out

    async def tracker_traffic_since(self, tracker_id: int, since: int) -> tuple[int, int]:
        """Uploaded and downloaded on a tracker's torrents since ``since``,
        from the hourly rollups. The rollups are running totals, so this
        sums the rises between hours: a removed torrent or a stats reset
        lowers the total, and must not be read as negative traffic."""
        rows = await self.fetch_all(
            """SELECT uploaded, downloaded FROM rollup_hourly
               WHERE scope = 'tracker' AND scope_id = ? AND hour >= ? ORDER BY hour""",
            (tracker_id, (since // 3600) * 3600),
        )
        up = down = 0
        for (prev_up, prev_down), (cur_up, cur_down) in pairwise(rows):
            up += max(0, cur_up - prev_up)
            down += max(0, cur_down - prev_down)
        return up, down

    async def ratio_estimate(self, tracker_id: int, reading: TrackerStats) -> RatioEstimate | None:
        """Project a hand-typed reading to now; None for a reading read
        from the site, or one without both volumes to start from."""
        if not reading.manual or reading.uploaded is None or reading.downloaded is None:
            return None
        gained_up, gained_down = await self.tracker_traffic_since(tracker_id, reading.at)
        uploaded = reading.uploaded + gained_up
        downloaded = reading.downloaded + gained_down
        return RatioEstimate(
            base_at=reading.at,
            ratio=round(uploaded / downloaded, 3) if downloaded > 0 else None,
            uploaded=uploaded,
            downloaded=downloaded,
            gained_uploaded=gained_up,
            gained_downloaded=gained_down,
        )

    async def latest_site_stats(self) -> dict[int, TrackerStats]:
        """The newest reading of every tracker that has one."""
        rows = await self.fetch_all(
            f"""SELECT tracker_id, {_STATS} FROM tracker_stats s
                WHERE at = (SELECT MAX(at) FROM tracker_stats WHERE tracker_id = s.tracker_id)"""
        )
        return {int(r[0]): _stats(r[1:]) for r in rows}

    async def site_identity(self) -> SiteIdentity:
        row = await self.fetch_one(
            "SELECT user_agent, accept_language, extra_headers FROM site_identity WHERE id = 1"
        )
        if row is None:
            return SiteIdentity()
        return SiteIdentity(user_agent=row[0], accept_language=row[1], extra_headers=row[2])

    async def set_site_identity(self, identity: SiteIdentity) -> SiteIdentity:
        """Replace the common identity, the one every tracker without its
        own presents."""
        clean = clean_identity(identity)
        await self.execute(
            """INSERT INTO site_identity (id, user_agent, accept_language, extra_headers)
               VALUES (1, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET user_agent = excluded.user_agent,
                   accept_language = excluded.accept_language,
                   extra_headers = excluded.extra_headers""",
            (clean.user_agent, clean.accept_language, clean.extra_headers),
        )
        return clean

    async def set_account_identity(
        self, tracker_id: int, identity: SiteIdentity | None
    ) -> TrackerAccount:
        """Give the tracker its own identity, or None to use the common one.
        A change drops the saved session: a site may tie one to the browser
        that made it."""
        clean = clean_identity(identity) if identity is not None else None
        value = clean.model_dump_json() if clean is not None else ""
        if (
            await self.execute(
                """UPDATE tracker_accounts SET identity = ?,
                     session_enc = CASE WHEN identity = ? THEN session_enc ELSE NULL END
                   WHERE tracker_id = ?""",
                (value, value, tracker_id),
            )
            == 0
        ):
            raise NotFoundError("no account is set for this tracker")
        self.bump_revision()
        return await self.get_tracker_account(tracker_id)

    async def identity_for(self, account: TrackerAccount) -> SiteIdentity:
        """What ``account``'s site is shown: its own identity, or the common one."""
        return account.identity if account.identity is not None else await self.site_identity()

    async def flaresolverr_url(self) -> str:
        """Where FlareSolverr answers; '' when it is not set."""
        return str(
            await self.fetch_value(
                "SELECT flaresolverr_url FROM site_identity WHERE id = 1", default=""
            )
        )

    async def set_flaresolverr_url(self, url: str) -> str:
        """Set it, or '' to unset. Its root: http://flaresolverr:8191."""
        value = normalise_site_url(url) if url.strip() else ""
        await self.execute(
            """INSERT INTO site_identity (id, flaresolverr_url) VALUES (1, ?)
               ON CONFLICT(id) DO UPDATE SET flaresolverr_url = excluded.flaresolverr_url""",
            (value,),
        )
        return value

    async def tracker_accounts(self) -> dict[int, TrackerAccount]:
        """Every account, secrets left sealed: for the tracker list."""
        rows = await self.fetch_all(f"SELECT tracker_id, {_COLUMNS} FROM tracker_accounts")
        return {int(r[0]): self._account(int(r[0]), r[1:], open_secrets=False) for r in rows}
