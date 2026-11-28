"""SFTPGo's REST API for the calls the file tools need (ADR-0055 §2).

All agents share one SFTPGo account through one API key. A key bound to that user is
sent as it is; a key bound to no user needs ``.<username>`` (``account``). Uploads
stream the file as the request body; downloads stream to a file.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import TYPE_CHECKING, Final

import httpx
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from enikk_kernel.errors import EnikkError
from enikk_kernel.models import FrozenModel

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from pydantic import SecretStr

KEY_HEADER: Final = "x-sftpgo-api-key"
CHUNK_BYTES: Final = 1024 * 1024
_DIR_BIT: Final = 1 << 31
_IRREGULAR_BITS: Final = 2401763328
"""Mode bits that mark anything but a regular file (Go's fs.ModeType)."""


class StoreError(EnikkError):
    """SFTPGo refused or failed a request. Never holds the key."""


class NotFoundError(StoreError):
    """The path does not exist for this user."""


class Entry(FrozenModel):
    name: str
    kind: str
    """folder, file or other (links and special files)."""
    size: int | None
    modified_time: datetime | None


class _DirEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str
    size: int | None = None
    mode: int = 0
    last_modified: datetime | None = None

    def model(self) -> Entry:
        if self.mode & _DIR_BIT:
            kind = "folder"
        elif self.mode & _IRREGULAR_BITS:
            kind = "other"
        else:
            kind = "file"
        return Entry(
            name=self.name,
            kind=kind,
            size=self.size if kind == "file" else None,
            modified_time=self.last_modified,
        )


class _ApiError(BaseModel):
    model_config = ConfigDict(extra="ignore")
    message: str = ""
    error: str = ""


_ENTRIES: Final = TypeAdapter(list[_DirEntry])


def _failure(what: str, response: httpx.Response) -> StoreError:
    detail = ""
    try:
        parsed = _ApiError.model_validate_json(response.content)
        detail = " ".join(p for p in (parsed.message, parsed.error) if p)
    except ValidationError:
        detail = response.text[:200].strip()
    error = NotFoundError if response.status_code == 404 else StoreError
    return error(f"{what}: {response.status_code} {detail}".rstrip())


class SftpgoApi:
    def __init__(
        self, http: httpx.AsyncClient, base_url: str, api_key: SecretStr, *, account: str = ""
    ) -> None:
        self._http = http
        self._base = base_url.rstrip("/")
        self._key = api_key
        self._account = account

    def _headers(self) -> dict[str, str]:
        key = self._key.get_secret_value()
        return {KEY_HEADER: f"{key}.{self._account}" if self._account else key}

    async def list_dir(self, path: str) -> list[Entry]:
        try:
            response = await self._http.get(
                f"{self._base}/user/dirs", params={"path": path}, headers=self._headers()
            )
        except httpx.HTTPError as exc:
            raise StoreError(f"list failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise _failure("list", response)
        try:
            return [item.model() for item in _ENTRIES.validate_json(response.content)]
        except ValidationError as exc:
            raise StoreError("list: unexpected response") from exc

    async def upload(self, path: str, source: Path, size: int) -> None:
        """The file at ``path``, its folders created; an existing file is replaced."""
        headers = {
            **self._headers(),
            "content-type": "application/octet-stream",
            "content-length": str(size),
        }
        try:
            response = await self._http.post(
                f"{self._base}/user/files/upload",
                params={"path": path, "mkdir_parents": "true"},
                content=_chunks(source),
                headers=headers,
            )
        except OSError as exc:
            raise StoreError(f"cannot read {source.name} ({exc.strerror})") from exc
        except httpx.HTTPError as exc:
            raise StoreError(f"upload failed: {type(exc).__name__}") from exc
        if response.status_code not in {200, 201}:
            raise _failure("upload", response)

    async def delete_file(self, path: str) -> None:
        """One file. Never a folder: ``DELETE /user/dirs`` would remove its children too."""
        try:
            response = await self._http.delete(
                f"{self._base}/user/files", params={"path": path}, headers=self._headers()
            )
        except httpx.HTTPError as exc:
            raise StoreError(f"delete failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise _failure("delete", response)

    async def make_dir(self, path: str) -> None:
        """A folder and any missing parents."""
        try:
            response = await self._http.post(
                f"{self._base}/user/dirs",
                params={"path": path, "mkdir_parents": "true"},
                headers=self._headers(),
            )
        except httpx.HTTPError as exc:
            raise StoreError(f"mkdir failed: {type(exc).__name__}") from exc
        if response.status_code not in {200, 201}:
            raise _failure("mkdir", response)

    async def move(self, path: str, target: str) -> None:
        """Move or rename ``path`` to ``target`` inside the store."""
        try:
            response = await self._http.post(
                f"{self._base}/user/file-actions/move",
                params={"path": path, "target": target},
                headers=self._headers(),
            )
        except httpx.HTTPError as exc:
            raise StoreError(f"move failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise _failure("move", response)

    async def download(self, path: str, target: Path, *, max_bytes: int) -> int:
        """The file's bytes into ``target``, through a temporary file beside it."""
        partial = target.with_name(f".{target.name}.part")
        written = 0
        try:
            async with self._http.stream(
                "GET",
                f"{self._base}/user/files",
                params={"path": path},
                headers=self._headers(),
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise _failure("download", response)
                with partial.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        written += len(chunk)
                        if written > max_bytes:
                            raise StoreError(
                                f"download: larger than {max_bytes // (1024 * 1024)} MiB"
                            )
                        handle.write(chunk)
            os.replace(partial, target)
        except httpx.HTTPError as exc:
            raise StoreError(f"download failed: {type(exc).__name__}") from exc
        except OSError as exc:
            raise StoreError(f"cannot write {target.name} ({exc.strerror})") from exc
        finally:
            partial.unlink(missing_ok=True)
        return written


async def _chunks(source: Path) -> AsyncIterator[bytes]:
    with source.open("rb") as handle:
        while chunk := handle.read(CHUNK_BYTES):
            yield chunk
