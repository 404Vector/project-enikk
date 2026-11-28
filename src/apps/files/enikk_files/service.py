"""The file tools (ADR-0055): put a thread's file into the store, get one into the
thread's tmp, list a folder, move a file, delete a file. All agents share one SFTPGo account; what
each agent may reach is decided here, by the folders the ``access`` setting gives it.
Deleting is allowed only inside the ``deletable`` folders as well (ADR-0055 §7)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from enikk_files.paths import StorePathError, join, parse
from enikk_files.sftpgo import Entry, NotFoundError, StoreError
from enikk_kernel.errors import EnikkError
from enikk_kernel.models import FrozenModel

if TYPE_CHECKING:
    import uuid
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from enikk_files.files import Workspace

_log = logging.getLogger(__name__)


class StoreRequestError(EnikkError):
    """The request cannot be done as asked."""


class Store(Protocol):
    async def list_dir(self, path: str) -> list[Entry]: ...

    async def upload(self, path: str, source: Path, size: int) -> None: ...

    async def download(self, path: str, target: Path, *, max_bytes: int) -> int: ...

    async def delete_file(self, path: str) -> None: ...

    async def make_dir(self, path: str) -> None: ...

    async def move(self, path: str, target: str) -> None: ...


class PutResult(FrozenModel):
    path: str
    """In the store."""
    size: int
    replaced: bool


class GetResult(FrozenModel):
    path: str
    """The local file, under this thread's tmp."""
    size: int
    modified_time: datetime | None


class MoveResult(FrozenModel):
    source: str
    path: str
    """Where the file is now."""
    size: int | None


class DeleteResult(FrozenModel):
    path: str
    size: int | None


class ListResult(FrozenModel):
    folder: str
    entries: list[Entry]


class FileService:
    def __init__(
        self,
        store: Store,
        workspace: Workspace,
        *,
        access: Mapping[str, Sequence[str]],
        deletable: Sequence[str] = (),
        max_bytes: int,
    ) -> None:
        self._store = store
        self._workspace = workspace
        self._access = {
            agent: tuple(parse(root, allow_root=True) for root in roots)
            for agent, roots in access.items()
        }
        self._deletable = tuple(parse(root, allow_root=True) for root in deletable)
        self._max_bytes = max_bytes

    def _allow(self, agent: str, segments: tuple[str, ...]) -> None:
        """Refuse a path outside every folder the agent is given."""
        roots = self._access.get(agent)
        if not roots:
            raise StoreRequestError(f"agent '{agent}' has no access to the file store")
        if any(segments[: len(root)] == root for root in roots):
            return
        shown = ", ".join(join(root) or "/" for root in roots)
        raise StoreRequestError(f"{join(segments) or '/'}: outside your folders ({shown})")

    async def put(
        self, agent: str, session: uuid.UUID, path: str, dest: str, *, overwrite: bool
    ) -> PutResult:
        source, size = self._workspace.source(session, path, max_bytes=self._max_bytes)
        segments = self._destination(dest, source.name)
        self._allow(agent, segments)
        try:
            existing = await self._find(segments)
            if existing is not None:
                if existing.kind != "file":
                    raise StoreRequestError(f"{join(segments)} exists and is a {existing.kind}")
                if not overwrite:
                    raise StoreRequestError(
                        f"{join(segments)} already exists; pass overwrite=true to replace it"
                    )
            await self._store.upload("/" + join(segments), source, size)
        except StoreError as exc:
            raise StoreRequestError(str(exc)) from exc
        _log.info("put %s by %s bytes=%d", join(segments), agent, size)
        return PutResult(path=join(segments), size=size, replaced=existing is not None)

    async def get(self, agent: str, session: uuid.UUID, path: str) -> GetResult:
        segments = self._parse(path)
        self._allow(agent, segments)
        try:
            found = await self._find(segments)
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
                "/" + join(segments), target, max_bytes=self._max_bytes
            )
        except StoreError as exc:
            raise StoreRequestError(str(exc)) from exc
        _log.info("get %s by %s bytes=%d", join(segments), agent, size)
        return GetResult(path=str(target), size=size, modified_time=found.modified_time)

    async def delete(self, agent: str, path: str) -> DeleteResult:
        """One file inside the agent's folders and the deletable folders. Folders are
        never deleted."""
        segments = self._parse(path)
        self._allow(agent, segments)
        if not any(
            segments[: len(root)] == root and len(segments) > len(root) for root in self._deletable
        ):
            shown = ", ".join(join(root) or "/" for root in self._deletable) or "none"
            raise StoreRequestError(f"{join(segments)}: files can be deleted only inside {shown}")
        try:
            found = await self._find(segments)
            if found is None:
                raise StoreRequestError(f"{join(segments)}: not found")
            if found.kind != "file":
                raise StoreRequestError(
                    f"{join(segments)} is a {found.kind}; only files can be deleted"
                )
            await self._store.delete_file("/" + join(segments))
        except StoreError as exc:
            raise StoreRequestError(str(exc)) from exc
        _log.info("delete %s by %s", join(segments), agent)
        return DeleteResult(path=join(segments), size=found.size)

    async def move(self, agent: str, source: str, dest: str) -> MoveResult:
        """One file to a new place or name inside the agent's folders. Never replaces a
        file that is already there; missing folders are created."""
        segments = self._parse(source)
        self._allow(agent, segments)
        target = self._destination(dest, segments[-1])
        self._allow(agent, target)
        if target == segments:
            raise StoreRequestError(
                f"{join(segments)}: the source and the destination are the same"
            )
        try:
            found = await self._find(segments)
            if found is None:
                raise StoreRequestError(f"{join(segments)}: not found")
            if found.kind != "file":
                raise StoreRequestError(
                    f"{join(segments)} is a {found.kind}; only files can be moved"
                )
            existing = await self._find(target)
            if existing is not None:
                raise StoreRequestError(
                    f"{join(target)} already exists; choose another name or folder"
                )
            if len(target) > 1 and await self._find(target[:-1]) is None:
                await self._store.make_dir("/" + join(target[:-1]))
            await self._store.move("/" + join(segments), "/" + join(target))
        except StoreError as exc:
            raise StoreRequestError(str(exc)) from exc
        _log.info("move %s to %s by %s", join(segments), join(target), agent)
        return MoveResult(source=join(segments), path=join(target), size=found.size)

    async def list_folder(self, agent: str, folder: str) -> ListResult:
        segments = self._parse(folder, allow_root=True)
        self._allow(agent, segments)
        try:
            entries = await self._store.list_dir("/" + join(segments))
        except NotFoundError as exc:
            raise StoreRequestError(f"{join(segments) or '/'}: no such folder") from exc
        except StoreError as exc:
            raise StoreRequestError(str(exc)) from exc
        return ListResult(folder=join(segments), entries=sorted(entries, key=_order))

    async def _find(self, segments: tuple[str, ...]) -> Entry | None:
        try:
            entries = await self._store.list_dir("/" + join(segments[:-1]))
        except NotFoundError:
            return None
        return next((entry for entry in entries if entry.name == segments[-1]), None)

    @staticmethod
    def _parse(text: str, *, allow_root: bool = False) -> tuple[str, ...]:
        try:
            return parse(text, allow_root=allow_root)
        except StorePathError as exc:
            raise StoreRequestError(str(exc)) from exc

    def _destination(self, dest: str, file_name: str) -> tuple[str, ...]:
        if not dest.strip() or dest.strip().endswith("/"):
            folder = self._parse(dest, allow_root=True)
            return self._parse(join((*folder, file_name)))
        return self._parse(dest)


def _order(entry: Entry) -> tuple[bool, str]:
    return (entry.kind != "folder", entry.name)
