"""An instance's storage over SSH, through SFTP only.

What tm does there is narrow, and that is the point: it lists folders and
file sizes, makes folders and hardlinks inside the link folder, and removes
the links it made itself. No shell command ever runs on the host, and no
file of yours is written to, moved or deleted.

tm has one key of its own (ed25519), sealed in the database; its public
half goes in each host's authorized_keys. A host's key is recorded on the
first successful test and required from then on — a host presenting
another key is refused, as ssh itself would.
"""

from __future__ import annotations

import contextlib
import posixpath
import secrets
import stat
import warnings
from dataclasses import dataclass, field
from types import TracebackType
from typing import TYPE_CHECKING, Any

from tm.crossseed.paths import PathMap
from tm.models import InstanceSSH

if TYPE_CHECKING:
    import asyncssh

__all__ = ["SSHError", "Storage", "check", "public_key"]

CONNECT_TIMEOUT = 20
#: A data folder's walk stops here: a root pointed at a whole disk by
#: mistake is said, not listed for an hour.
MAX_FILES = 20_000


class SSHError(Exception):
    """The storage cannot be reached, or refused what was asked."""


def _load_asyncssh() -> Any:
    """asyncssh, loaded the first time a host is used: few instances have
    one, and every `tm` process would pay for it in memory and start-up."""
    # It still names DSA keys, which recent cryptography warns about on
    # import. tm makes and accepts no DSA key.
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=".*DSA is deprecated.*")
        import asyncssh
    return asyncssh


async def _key(store: Any) -> asyncssh.SSHKey:
    """tm's key, made the first time it is needed."""
    asyncssh = _load_asyncssh()
    kept = await store.ssh_key()
    if kept is not None:
        return asyncssh.import_private_key(kept[0])
    key = asyncssh.generate_private_key("ssh-ed25519", comment="torrent-manager")
    public = key.export_public_key("openssh").decode().strip()
    await store.save_ssh_key(key.export_private_key("openssh").decode(), public)
    return key


async def public_key(store: Any) -> str:
    """The line to add to a host's authorized_keys."""
    await _key(store)
    kept = await store.ssh_key()
    return kept[1] if kept else ""


def _host_key_line(key: asyncssh.SSHKey) -> str:
    """'ssh-ed25519 AAAA…', without a comment."""
    return " ".join(key.export_public_key("openssh").decode().split()[:2])


@dataclass(slots=True)
class Entry:
    name: str
    is_dir: bool
    size: int


@dataclass(slots=True)
class Storage:
    """``async with Storage(store, instance_id, ssh) as s`` — every path
    given to it is a qBittorrent path, mapped to the host's."""

    store: Any
    instance_id: int
    ssh: InstanceSSH
    #: Record the host's key when none is: only a test does.
    record: bool = False
    #: Links made through this connection, as host paths.
    made: list[str] = field(default_factory=list)
    paths: PathMap = field(default_factory=PathMap)
    _conn: Any = None
    _sftp: Any = None

    async def __aenter__(self) -> Storage:
        if not self.ssh.configured:
            raise SSHError("SSH is not set up for this instance")
        if not self.ssh.host_key and not self.record:
            raise SSHError("test the SSH connection first, to record the host's key")
        asyncssh = _load_asyncssh()
        self.paths = PathMap.parse(self.ssh.mappings)
        pattern = self.ssh.host if self.ssh.port == 22 else f"[{self.ssh.host}]:{self.ssh.port}"
        known = (
            asyncssh.import_known_hosts(f"{pattern} {self.ssh.host_key}\n")
            if self.ssh.host_key
            else None
        )
        try:
            self._conn = await asyncssh.connect(
                self.ssh.host,
                self.ssh.port,
                username=self.ssh.user,
                client_keys=[await _key(self.store)],
                known_hosts=known,
                # Nothing of the user's: no agent, no ~/.ssh/config.
                agent_path=None,
                config=[],
                connect_timeout=CONNECT_TIMEOUT,
            )
        except asyncssh.HostKeyNotVerifiable as err:
            raise SSHError(
                f"{self.ssh.host} presented another host key than the one recorded: "
                "if it really changed, save the instance's SSH settings again and test"
            ) from err
        except asyncssh.PermissionDenied as err:
            raise SSHError(
                f"{self.ssh.user}@{self.ssh.host} refused tm's key: add it to authorized_keys"
            ) from err
        except (OSError, asyncssh.Error) as err:
            raise SSHError(f"cannot reach {self.ssh.host}:{self.ssh.port}: {err}") from err
        if not self.ssh.host_key:
            self.ssh.host_key = _host_key_line(self._conn.get_server_host_key())
            await self.store.save_host_key(self.instance_id, self.ssh.host_key)
        try:
            self._sftp = await self._conn.start_sftp_client()
        except asyncssh.Error as err:
            self._conn.close()
            raise SSHError(f"{self.ssh.host} offers no SFTP: {err}") from err
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._sftp is not None:
            self._sftp.exit()
        if self._conn is not None:
            self._conn.close()
            await self._conn.wait_closed()

    def host(self, qbit_path: str) -> str:
        try:
            return self.paths.to_host(qbit_path)
        except ValueError as err:
            raise SSHError(str(err)) from err

    async def _call(self, what: str, coro: Any) -> Any:
        asyncssh = _load_asyncssh()
        try:
            return await coro
        except asyncssh.SFTPError as err:
            raise SSHError(f"{what}: {err.reason}") from err

    async def entries(self, qbit_dir: str) -> list[Entry]:
        """A folder's entries; symlinks left out — what they point at is
        not this folder's."""
        names = await self._call(qbit_dir, self._sftp.readdir(self.host(qbit_dir)))
        out = []
        for name in names:
            if name.filename in (".", ".."):
                continue
            mode = name.attrs.permissions or 0
            if stat.S_ISLNK(mode):
                continue
            out.append(Entry(name.filename, stat.S_ISDIR(mode), name.attrs.size or 0))
        return sorted(out, key=lambda e: e.name)

    async def walk(self, qbit_path: str) -> list[tuple[str, int]]:
        """Every file under ``qbit_path`` (or the file itself): its path
        from the folder above, and its size."""
        base = posixpath.basename(qbit_path.rstrip("/"))
        attrs = await self._call(qbit_path, self._sftp.lstat(self.host(qbit_path)))
        if not stat.S_ISDIR(attrs.permissions or 0):
            return [(base, attrs.size or 0)]
        out: list[tuple[str, int]] = []
        pending = [(qbit_path.rstrip("/"), base)]
        while pending:
            folder, shown = pending.pop()
            for entry in await self.entries(folder):
                if entry.is_dir:
                    pending.append((f"{folder}/{entry.name}", f"{shown}/{entry.name}"))
                else:
                    out.append((f"{shown}/{entry.name}", entry.size))
                if len(out) > MAX_FILES:
                    raise SSHError(f"{qbit_path} holds over {MAX_FILES} files: not a release")
        return sorted(out)

    async def exists(self, qbit_path: str) -> bool:
        return bool(await self._call(qbit_path, self._sftp.exists(self.host(qbit_path))))

    async def link(self, source: str, target: str) -> None:
        """Hardlink ``target`` to ``source``, making the folders above it.
        A target already there is refused, never replaced."""
        src, dst = self.host(source), self.host(target)
        if await self._call(target, self._sftp.exists(dst)):
            raise SSHError(f"{target} is already there: not replaced")
        await self._call(target, self._sftp.makedirs(posixpath.dirname(dst), exist_ok=True))
        await self._call(f"linking {target}", self._sftp.link(src, dst))
        self.made.append(dst)

    async def unlink(self, host_paths: list[str]) -> list[str]:
        """Remove links tm made; what could not be removed."""
        asyncssh = _load_asyncssh()
        left = []
        for path in host_paths:
            try:
                await self._sftp.remove(path)
            except asyncssh.SFTPError:
                left.append(path)
        return left

    async def probe_link(self, qbit_dir: str) -> None:
        """Make a file, hardlink it, and remove both: proof the folder takes
        hardlinks."""
        asyncssh = _load_asyncssh()
        host_dir = self.host(qbit_dir)
        name = f".tm-link-test-{secrets.token_hex(4)}"
        first, second = f"{host_dir}/{name}", f"{host_dir}/{name}.link"
        try:
            async with self._sftp.open(first, "w") as f:
                await f.write("torrent-manager link test\n")
            await self._sftp.link(first, second)
        except asyncssh.SFTPError as err:
            raise SSHError(f"cannot hardlink in {qbit_dir}: {err.reason}") from err
        finally:
            for path in (second, first):
                with contextlib.suppress(asyncssh.SFTPError):
                    await self._sftp.remove(path)


async def check(store: Any, instance_id: int) -> dict[str, Any]:
    """Connect — recording the host's key the first time — and look at
    everything cross-seed will use: each data root, and the link folder,
    hardlinks included."""
    ssh = await store.instance_ssh(instance_id)
    checks: list[dict[str, Any]] = []
    try:
        async with Storage(store, instance_id, ssh, record=True) as storage:
            checks.append({"name": "connection", "ok": True, "detail": ssh.host_key})
            for root in ssh.data_roots.splitlines():
                try:
                    count = len(await storage.entries(root))
                    checks.append(
                        {"name": f"data root {root}", "ok": True, "detail": f"{count} entries"}
                    )
                except SSHError as err:
                    checks.append({"name": f"data root {root}", "ok": False, "detail": str(err)})
            if ssh.link_dir:
                try:
                    if not await storage.exists(ssh.link_dir):
                        raise SSHError(
                            f"{ssh.link_dir} does not exist: make it, on the data's disk"
                        )
                    await storage.probe_link(ssh.link_dir)
                    checks.append(
                        {
                            "name": f"link folder {ssh.link_dir}",
                            "ok": True,
                            "detail": "takes hardlinks",
                        }
                    )
                except SSHError as err:
                    checks.append(
                        {"name": f"link folder {ssh.link_dir}", "ok": False, "detail": str(err)}
                    )
    except SSHError as err:
        checks.append({"name": "connection", "ok": False, "detail": str(err)})
    return {"ok": all(c["ok"] for c in checks), "host_key": ssh.host_key, "checks": checks}
