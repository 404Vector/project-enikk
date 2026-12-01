"""A small client of ComfyUI's HTTP API: queue a workflow, read its history, fetch and
upload files, and the server's status, models and nodes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import httpx
import pydantic_core

from enikk_kernel.errors import EnikkError

if TYPE_CHECKING:
    from pathlib import Path

OFF_STATUSES: Final = frozenset({502, 503, 504})
DETAIL_CHARS: Final = 4000


class ComfyError(EnikkError):
    """ComfyUI answered with an error."""


class ComfyOffError(ComfyError):
    """ComfyUI cannot be reached: the owner's PC or ComfyUI is off."""


class FileTooLargeError(ComfyError):
    """A result file is larger than the limit."""


class ComfyApi:
    def __init__(self, http: httpx.AsyncClient, base_url: str, *, timeout: float) -> None:
        self._http = http
        self._base = base_url.rstrip("/")
        self._timeout = timeout

    async def get_json(self, path: str, params: dict[str, str] | None = None) -> Any:  # noqa: ANN401 - any JSON value
        response = await self._send("GET", path, params=params)
        return _parse(response)

    async def post_json(self, path: str, body: dict[str, Any]) -> Any:  # noqa: ANN401 - any JSON value
        response = await self._send("POST", path, json=body)
        return _parse(response) if response.content else None

    async def queue(self, workflow: dict[str, Any], client_id: str) -> dict[str, Any]:
        """Queue an API-format workflow; ComfyUI's own validation errors come back as
        the error text."""
        found = await self.post_json("/prompt", {"prompt": workflow, "client_id": client_id})
        if not isinstance(found, dict) or "prompt_id" not in found:
            raise ComfyError("ComfyUI did not return a prompt_id")
        return found

    async def upload_image(
        self, name: str, data: bytes, *, subfolder: str, overwrite: bool
    ) -> dict[str, Any]:
        response = await self._send(
            "POST",
            "/upload/image",
            files={"image": (name, data)},
            data={"type": "input", "subfolder": subfolder, "overwrite": str(overwrite).lower()},
        )
        found = _parse(response)
        if not isinstance(found, dict) or "name" not in found:
            raise ComfyError("ComfyUI did not say where the upload went")
        return found

    async def download(self, params: dict[str, str], target: Path, *, max_bytes: int) -> int:
        """Stream ``/view`` into ``target``; stops at ``max_bytes``."""
        written = 0
        try:
            async with self._http.stream(
                "GET", self._base + "/view", params=params, timeout=self._timeout
            ) as response:
                if response.is_error:
                    await response.aread()
                    _raise_for(response)
                with target.open("wb") as out:
                    async for chunk in response.aiter_bytes():
                        written += len(chunk)
                        if written > max_bytes:
                            raise FileTooLargeError(
                                f"{params.get('filename')}: larger than "
                                f"{max_bytes // (1024 * 1024)} MiB"
                            )
                        out.write(chunk)
        except httpx.TimeoutException as exc:
            raise ComfyOffError(f"ComfyUI did not answer within {self._timeout:.0f} s") from exc
        except httpx.TransportError as exc:
            raise ComfyOffError("ComfyUI cannot be reached (the owner's PC may be off)") from exc
        return written

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        files: dict[str, tuple[str, bytes]] | None = None,
        data: dict[str, str] | None = None,
    ) -> httpx.Response:
        try:
            response = await self._http.request(
                method,
                self._base + path,
                params=params,
                json=json,
                files=files,
                data=data,
                timeout=self._timeout,
            )
        except httpx.TimeoutException as exc:
            raise ComfyOffError(f"ComfyUI did not answer within {self._timeout:.0f} s") from exc
        except httpx.TransportError as exc:
            raise ComfyOffError("ComfyUI cannot be reached (the owner's PC may be off)") from exc
        _raise_for(response)
        return response


def _raise_for(response: httpx.Response) -> None:
    if response.status_code in OFF_STATUSES:
        raise ComfyOffError(f"ComfyUI is off (HTTP {response.status_code})")
    if response.is_error:
        detail = response.text[:DETAIL_CHARS]
        raise ComfyError(f"ComfyUI refused the request: HTTP {response.status_code}: {detail}")


def _parse(response: httpx.Response) -> Any:  # noqa: ANN401 - any JSON value
    try:
        return pydantic_core.from_json(response.content)
    except ValueError as exc:
        raise ComfyError("ComfyUI gave an answer that is not JSON") from exc
