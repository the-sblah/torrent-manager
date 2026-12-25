"""qBittorrent instances and their credentials."""

from __future__ import annotations

import json
import sqlite3

from tm import secret
from tm.models import INSTANCE_OK, INSTANCE_UNKNOWN, Instance
from tm.store.base import (
    DuplicateError,
    NotFoundError,
    StoreBase,
    StoreError,
    is_unique_violation,
    now,
)
from tm.store.deferred import live_sql

__all__ = ["InstanceQueries"]

INSTANCE_COLS = """id, name, base_url, username, password_enc, enabled, poll_interval_s,
    allowed_paths, tls_skip_verify, state, last_error, last_ok_at, api_version, app_version,
    created_at"""


class InstanceQueries(StoreBase):
    """Mixed into :class:`tm.store.Store`."""

    def _scan_instance(self, row: sqlite3.Row) -> Instance:
        """Read one row and decrypt its password.

        A credential that will not decrypt leaves the instance listed and
        editable but unpollable, rather than failing the whole query: losing
        the key means re-entering credentials, nothing worse.
        """
        instance = Instance(
            id=row[0],
            name=row[1],
            base_url=row[2],
            username=row[3],
            enabled=bool(row[5]),
            poll_interval=row[6],
            tls_skip_verify=bool(row[8]),
            state=row[9],
            last_error=row[10] or "",
            last_ok_at=row[11] or 0,
            api_version=row[12] or "",
            app_version=row[13] or "",
            created_at=row[14],
        )
        try:
            instance.allowed_paths = json.loads(row[7]) or []
        except (ValueError, TypeError):
            instance.allowed_paths = []

        encrypted = row[4]
        if self.box is not None and encrypted:
            try:
                instance.password = self.box.open(encrypted, secret.ad("instance", instance.id))
            except secret.UndecryptableError:
                instance.undecryptable = True
        return instance

    async def list_instances(self, *, totals: bool = True) -> list[Instance]:
        """Every instance, with its live aggregates unless told not to."""
        rows = await self.fetch_all(f"SELECT {INSTANCE_COLS} FROM instances ORDER BY name")
        instances = [self._scan_instance(row) for row in rows]
        self._note_instances({i.id: i.created_at for i in instances})
        if totals:
            await self._attach_instance_totals(instances)
        return instances

    async def _attach_instance_totals(self, instances: list[Instance]) -> None:
        if not instances:
            return
        rows = await self.fetch_all(
            f"""SELECT instance_id, COUNT(*), COALESCE(SUM(size),0),
                      COALESCE(SUM({live_sql("up_speed")}),0),
                      COALESCE(SUM({live_sql("dl_speed")}),0)
               FROM torrents t GROUP BY instance_id"""
        )
        totals = {row[0]: (row[1], row[2], row[3], row[4]) for row in rows}
        for instance in instances:
            if instance.id in totals:
                count, size, up, down = totals[instance.id]
                instance.torrents, instance.size_bytes = count, size
                instance.up_speed, instance.dl_speed = up, down

    async def get_instance(self, instance_id: int) -> Instance:
        row = await self.fetch_one(
            f"SELECT {INSTANCE_COLS} FROM instances WHERE id = ?", (instance_id,)
        )
        if row is None:
            raise NotFoundError(f"no instance {instance_id}")
        return self._scan_instance(row)

    async def get_instance_by_name(self, name: str) -> Instance:
        row = await self.fetch_one(f"SELECT {INSTANCE_COLS} FROM instances WHERE name = ?", (name,))
        if row is None:
            raise NotFoundError(f"no instance named {name!r}")
        return self._scan_instance(row)

    async def resolve_instance(self, ref: str) -> Instance:
        """Accept either a numeric id or a name.

        This is what makes CLI arguments like ``seedbox-nl/3f2a...`` and
        ``1/3f2a...`` both work.
        """
        ref = ref.strip()
        if not ref:
            raise NotFoundError("no instance given")
        if ref.isdigit():
            try:
                return await self.get_instance(int(ref))
            except NotFoundError:
                pass
        return await self.get_instance_by_name(ref)

    async def create_instance(self, instance: Instance) -> Instance:
        """Insert a new instance, encrypting its password.

        The password is sealed in a second step because the associated data
        binds it to the row id, which SQLite only assigns on insert.
        """
        if self.box is None:
            raise StoreError("store: no encryption key available")

        paths = json.dumps(instance.allowed_paths or [])
        timestamp = now()
        async with self.transaction() as conn:
            try:
                cursor = await conn.execute(
                    """INSERT INTO instances (name, base_url, username, password_enc, enabled,
                           poll_interval_s, allowed_paths, tls_skip_verify, state,
                           created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        instance.name,
                        instance.base_url.rstrip("/"),
                        instance.username,
                        b"",
                        instance.enabled,
                        instance.poll_interval,
                        paths,
                        instance.tls_skip_verify,
                        INSTANCE_UNKNOWN,
                        timestamp,
                        timestamp,
                    ),
                )
            except sqlite3.IntegrityError as err:
                if is_unique_violation(err):
                    raise DuplicateError(f"an instance named {instance.name!r}") from err
                raise
            new_id = cursor.lastrowid or 0
            sealed = self.box.seal(instance.password, secret.ad("instance", new_id))
            await conn.execute(
                "UPDATE instances SET password_enc = ? WHERE id = ?", (sealed, new_id)
            )

        instance.id = new_id
        instance.state = INSTANCE_UNKNOWN
        self.bump_revision()
        return instance

    async def update_instance(self, instance: Instance) -> None:
        """Write the editable fields.

        An empty password means "leave the stored one alone", so the UI
        never has to round-trip it.
        """
        if instance.password:
            if self.box is None:
                raise StoreError("store: no encryption key available")
            sealed = self.box.seal(instance.password, secret.ad("instance", instance.id))
            await self.execute(
                "UPDATE instances SET password_enc = ? WHERE id = ?", (sealed, instance.id)
            )

        paths = json.dumps(instance.allowed_paths or [])
        try:
            affected = await self.execute(
                """UPDATE instances SET name=?, base_url=?, username=?, enabled=?,
                       poll_interval_s=?, allowed_paths=?, tls_skip_verify=?, updated_at=?
                   WHERE id=?""",
                (
                    instance.name,
                    instance.base_url.rstrip("/"),
                    instance.username,
                    instance.enabled,
                    instance.poll_interval,
                    paths,
                    instance.tls_skip_verify,
                    now(),
                    instance.id,
                ),
            )
        except sqlite3.IntegrityError as err:
            if is_unique_violation(err):
                raise DuplicateError(f"an instance named {instance.name!r}") from err
            raise
        if affected == 0:
            raise NotFoundError(f"no instance {instance.id}")
        self.bump_revision()

    async def set_instance_status(
        self, instance_id: int, state: str, last_error: str, api_version: str, app_version: str
    ) -> None:
        """Record what the poller last observed.

        Separate from :meth:`update_instance` because the poller owns these
        columns and the UI owns the others.
        """
        sql = "UPDATE instances SET state=?, last_error=?, updated_at=?"
        args: list[object] = [state, last_error, now()]
        if state == INSTANCE_OK:
            sql += ", last_ok_at=?"
            args.append(now())
        if api_version:
            sql += ", api_version=?"
            args.append(api_version)
        if app_version:
            sql += ", app_version=?"
            args.append(app_version)
        # The trailing condition makes a no-op poll cycle a no-op write, so
        # the revision counter does not tick for every unchanged instance.
        sql += " WHERE id=? AND (state != ? OR last_error != ?)"
        args += [instance_id, state, last_error]

        if await self.execute(sql, args) > 0:
            self.bump_revision()

    async def delete_instance(self, instance_id: int, purge_history: bool = False) -> None:
        """Remove an instance.

        Its mirrored torrents go with it via ON DELETE CASCADE; audit
        history is deliberately kept.
        """
        async with self.transaction() as conn:
            if purge_history:
                for sql in (
                    "DELETE FROM torrent_samples WHERE instance_id = ?",
                    "DELETE FROM notes WHERE instance_id = ?",
                    "DELETE FROM rollup_hourly WHERE scope = 'instance' AND scope_id = ?",
                ):
                    await conn.execute(sql, (instance_id,))
            cursor = await conn.execute("DELETE FROM instances WHERE id = ?", (instance_id,))
            if cursor.rowcount == 0:
                raise NotFoundError(f"no instance {instance_id}")
        self.forget_held(instance_id)
        self.bump_revision()

    async def mark_instance_stale(self, instance_id: int, stale: bool) -> None:
        """Flag (or clear) every torrent of an unreachable instance.

        The UI dims rows instead of hiding them: "I cannot see it" and "it
        is gone" must not look the same.
        """
        if stale:
            self._write_next_reports(instance_id)
        affected = await self.execute(
            "UPDATE torrents SET stale = ? WHERE instance_id = ? AND stale != ?",
            (stale, instance_id, stale),
        )
        if affected > 0:
            self.bump_revision()
