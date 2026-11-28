"""The file tools (ADR-0055): put a thread's file into the store, get one into the
thread's tmp, list a folder. Each call acts as the calling agent's SFTPGo user, so
SFTPGo's own permissions decide what that agent may reach."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from enikk_files.paths import DrivePathError, join, parse
from enikk_files.sftpgo import Entry, NotFoundError, StoreError
from enikk_kernel.errors import EnikkError
from enikk_kernel.models import FrozenModel

if TYPE_CHECKING:
    import uuid
    from collections.abc import Mapping
    from pathlib import Path

    from enikk_files.files import Workspace

_log = logging.getLogger(__name__)


class StoreRequestError(EnikkError):
    """The request cannot be done as asked."""


class Store(Protocol):
    async def list_dir(self, user: str, path: str) -> list[Entry]: ...

    async def upload(self, user: str, path: str, source: Path, size: int) -> None: ...

    async def download(self, user: str, path: str, target: Path, *, max_bytes: int) -> int: ...


class PutResult(FrozenModel):
    path: str
    """In the agent's SFTPGo home."""
    size: int
    replaced: bool


class GetResult(FrozenModel):
    path: str
    """The local file, under this thread's tmp."""
    size: int
    modified_time: datetime | None


class ListResult(FrozenModel):
    folder: str
    entries: list[Entry]


class FileService:
    def __init__(
        self,
        store: Store,
        workspace: Workspace,
        *,
        users: Mapping[str, str],
        max_bytes: int,
    ) -> None:
        self._store = store
        self._workspace = workspace
        self._users = dict(users)
        self._max_bytes = max_bytes

    def user_of(self, agent: str) -> str:
        user = self._users.get(agent)
        if user is None:
            raise StoreRequestError(f"agent '{agent}' has no file store user")
        return user

    async def put(
        self, agent: str, session: uuid.UUID, path: str, dest: str, *, overwrite: bool
    ) -> PutResult:
        user = self.user_of(agent)
        source, size = self._workspace.source(session, path, max_bytes=self._max_bytes)
        segments = self._destination(dest, source.name)
        try:
            existing = await self._find(user, segments)
            if existing is not None:
                if existing.kind != "file":
                    raise StoreRequestError(f"{join(segments)} exists and is a {existing.kind}")
                if not overwrite:
                    raise StoreRequestError(
                        f"{join(segments)} already exists; pass overwrite=true to replace it"
                    )
            await self._store.upload(user, "/" + join(segments), source, size)
        except StoreError as exc:
            raise StoreRequestError(str(exc)) from exc
        _log.info("put %s as %s bytes=%d", join(segments), user, size)
        return PutResult(path=join(segments), size=size, replaced=existing is not None)

    async def get(self, agent: str, session: uuid.UUID, path: str) -> GetResult:
        user = self.user_of(agent)
        segments = self._parse(path)
        try:
            found = await self._find(user, segments)
            if found is None:
                raise StoreRequestError(f"{join(segments)}: not found")
            if found.kind != "file":
                raise StoreRequestError(
                    f"{join(segments)} is a {found.kind}; only files can be got"
                )
            if found.size is not None and found.size > self._max_bytes:
                raise StoreRequestError(
                    f"{join(segments)}: larger than {self._max_bytes // (1024 * 1024)} MiB"
                )
            target = self._workspace.target(session, segments)
            size = await self._store.download(
                user, "/" + join(segments), target, max_bytes=self._max_bytes
            )
        except StoreError as exc:
            raise StoreRequestError(str(exc)) from exc
        _log.info("get %s as %s bytes=%d", join(segments), user, size)
        return GetResult(path=str(target), size=size, modified_time=found.modified_time)

    async def list_folder(self, agent: str, folder: str) -> ListResult:
        user = self.user_of(agent)
        segments = self._parse(folder, allow_root=True)
        try:
            entries = await self._store.list_dir(user, "/" + join(segments))
        except NotFoundError as exc:
            raise StoreRequestError(f"{join(segments) or '/'}: no such folder") from exc
        except StoreError as exc:
            raise StoreRequestError(str(exc)) from exc
        return ListResult(folder=join(segments), entries=sorted(entries, key=_order))

    async def _find(self, user: str, segments: tuple[str, ...]) -> Entry | None:
        try:
            entries = await self._store.list_dir(user, "/" + join(segments[:-1]))
        except NotFoundError:
            return None
        return next((entry for entry in entries if entry.name == segments[-1]), None)

    @staticmethod
    def _parse(text: str, *, allow_root: bool = False) -> tuple[str, ...]:
        try:
            return parse(text, allow_root=allow_root)
        except DrivePathError as exc:
            raise StoreRequestError(str(exc)) from exc

    def _destination(self, dest: str, file_name: str) -> tuple[str, ...]:
        if not dest.strip() or dest.strip().endswith("/"):
            folder = self._parse(dest, allow_root=True)
            return self._parse(join((*folder, file_name)))
        return self._parse(dest)


def _order(entry: Entry) -> tuple[bool, str]:
    return (entry.kind != "folder", entry.name)
