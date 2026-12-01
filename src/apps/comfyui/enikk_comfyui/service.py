"""Run workflows on the owner's ComfyUI and bring the results into the thread's tmp."""

from __future__ import annotations

import asyncio
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from pydantic import Field, TypeAdapter, ValidationError

from enikk_comfyui.comfy_api import DETAIL_CHARS, ComfyError, ComfyOffError
from enikk_comfyui.defaults import DefaultModels, GenerateRequest, default_workflow
from enikk_comfyui.files import slug
from enikk_kernel.errors import EnikkError
from enikk_kernel.models import FrozenModel

if TYPE_CHECKING:
    import uuid
    from collections.abc import Callable

    from enikk_comfyui.comfy_api import ComfyApi
    from enikk_comfyui.files import Workspace

MAX_NODE_NAMES: Final = 500
MAX_NODE_DETAILS: Final = 20
STATUS_SECONDS: Final = 10.0
REFERENCE_FOLDER: Final = "enikk"
"""ComfyUI input subfolder for comfy_generate's reference images."""
_WORKFLOW: Final = TypeAdapter(dict[str, Any])


class RequestError(EnikkError):
    """The call asked for something this server cannot do."""


class Limits(FrozenModel):
    max_wait_seconds: float
    poll_seconds: float
    max_bytes: int


class SavedFile(FrozenModel):
    node: str
    path: str
    comfy_file: str
    kind: str
    bytes: int


class RunResult(FrozenModel):
    prompt_id: str
    state: str
    """``done``, ``failed`` or ``running`` (still queued or running when the wait ended)."""
    seconds: float
    files: tuple[SavedFile, ...] = ()
    texts: dict[str, Any] = Field(default_factory=dict)
    errors: tuple[str, ...] = ()
    detail: str = ""
    seed: int | None = None
    """The seed comfy_generate used, to make the same image again."""


class UploadResult(FrozenModel):
    name: str
    """The value for a LoadImage node's ``image`` input (``subfolder/name`` if any)."""
    subfolder: str
    type: str


class JsonResult(FrozenModel):
    reachable: bool = True
    data: Any = None
    detail: str = ""


class ComfyService:
    def __init__(
        self,
        api: ComfyApi,
        workspace: Workspace,
        limits: Limits,
        models: DefaultModels,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Any] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api = api
        self._workspace = workspace
        self._limits = limits
        self._models = models
        self._now = now
        self._sleep = sleep
        self._monotonic = monotonic

    async def run(
        self,
        session: uuid.UUID,
        *,
        workflow: dict[str, Any] | None,
        workflow_file: str | None,
        name: str,
        wait_seconds: float,
    ) -> RunResult:
        graph = self._workflow(session, workflow, workflow_file)
        queued = await self._api.queue(graph, client_id=f"enikk-{session}")
        prompt_id = str(queued["prompt_id"])
        return await self._wait(session, prompt_id, name=name, wait_seconds=wait_seconds)

    async def generate(
        self,
        session: uuid.UUID,
        *,
        prompt: str,
        negative_prompt: str,
        width: int,
        height: int,
        steps: int | None,
        cfg: float | None,
        seed: int | None,
        references: list[str],
        name: str,
        wait_seconds: float,
    ) -> RunResult:
        uploaded = [
            (await self.upload(session, path, subfolder=REFERENCE_FOLDER, overwrite=True)).name
            for path in references
        ]
        chosen = seed if seed is not None else secrets.randbelow(2**32)
        request = GenerateRequest(
            prompt=prompt,
            negative_prompt=negative_prompt,
            width=width,
            height=height,
            steps=steps or self._models.steps,
            cfg=cfg if cfg is not None else self._models.cfg,
            seed=chosen,
            references=tuple(uploaded),
        )
        graph = default_workflow(self._models, request)
        queued = await self._api.queue(graph, client_id=f"enikk-{session}")
        result = await self._wait(
            session, str(queued["prompt_id"]), name=name, wait_seconds=wait_seconds
        )
        return result.model_copy(update={"seed": chosen})

    async def result(
        self, session: uuid.UUID, prompt_id: str, *, name: str, wait_seconds: float
    ) -> RunResult:
        return await self._wait(session, prompt_id, name=name, wait_seconds=wait_seconds)

    async def upload(
        self, session: uuid.UUID, path: str, *, subfolder: str, overwrite: bool
    ) -> UploadResult:
        source, data = self._workspace.read(session, path, max_bytes=self._limits.max_bytes)
        found = await self._api.upload_image(
            source.name, data, subfolder=subfolder, overwrite=overwrite
        )
        name = str(found["name"])
        folder = str(found.get("subfolder") or "")
        return UploadResult(
            name=f"{folder}/{name}" if folder else name,
            subfolder=folder,
            type=str(found.get("type") or "input"),
        )

    async def status(self) -> JsonResult:
        try:
            stats = await self._api.get_json("/system_stats")
            queue = await self._api.get_json("/queue")
        except ComfyOffError as exc:
            return JsonResult(reachable=False, detail=str(exc))
        running = queue.get("queue_running", []) if isinstance(queue, dict) else []
        pending = queue.get("queue_pending", []) if isinstance(queue, dict) else []
        return JsonResult(
            data={
                "system": stats,
                "queue": {
                    "running": [_queue_id(item) for item in running],
                    "pending": [_queue_id(item) for item in pending],
                },
            }
        )

    async def models(self, folder: str) -> JsonResult:
        if not folder:
            return JsonResult(data=await self._api.get_json("/models"))
        return JsonResult(data=await self._api.get_json(f"/models/{_segment(folder)}"))

    async def nodes(self, names: list[str], search: str) -> JsonResult:
        if names:
            if len(names) > MAX_NODE_DETAILS:
                raise RequestError(f"ask for at most {MAX_NODE_DETAILS} nodes at a time")
            details: dict[str, Any] = {}
            for node in names:
                found = await self._api.get_json(f"/object_info/{_segment(node)}")
                details.update(found if isinstance(found, dict) else {})
            return JsonResult(data=details)
        everything = await self._api.get_json("/object_info")
        if not isinstance(everything, dict):
            raise ComfyError("ComfyUI gave a node list it cannot read")
        needle = search.lower()
        listed = [
            {"name": key, "category": value.get("category", "") if isinstance(value, dict) else ""}
            for key, value in sorted(everything.items())
            if not needle
            or needle in key.lower()
            or (isinstance(value, dict) and needle in str(value.get("category", "")).lower())
        ]
        return JsonResult(
            data={"total": len(listed), "nodes": listed[:MAX_NODE_NAMES]},
            detail="" if len(listed) <= MAX_NODE_NAMES else "narrow it with search",
        )

    async def history(self, max_items: int) -> JsonResult:
        found = await self._api.get_json("/history", params={"max_items": str(max_items)})
        if not isinstance(found, dict):
            return JsonResult(data=found)
        summary = {
            key: {
                "status": (value.get("status") or {}).get("status_str")
                if isinstance(value, dict)
                else None,
                "output_nodes": sorted((value.get("outputs") or {}).keys())
                if isinstance(value, dict)
                else [],
            }
            for key, value in found.items()
        }
        return JsonResult(data=summary)

    async def interrupt(self) -> JsonResult:
        await self._api.post_json("/interrupt", {})
        return JsonResult(detail="interrupted the running prompt, if any")

    async def free(self, *, unload_models: bool) -> JsonResult:
        await self._api.post_json("/free", {"unload_models": unload_models, "free_memory": True})
        return JsonResult(detail="asked ComfyUI to free memory")

    def _workflow(
        self, session: uuid.UUID, workflow: dict[str, Any] | None, workflow_file: str | None
    ) -> dict[str, Any]:
        if (workflow is None) == (workflow_file is None):
            raise RequestError("give exactly one of workflow or workflow_file")
        if workflow is not None:
            graph = workflow
        else:
            assert workflow_file is not None  # noqa: S101 - checked just above
            _, data = self._workspace.read(session, workflow_file, max_bytes=self._limits.max_bytes)
            try:
                graph = _WORKFLOW.validate_json(data)
            except ValidationError as exc:
                raise RequestError(f"{workflow_file}: not a JSON object") from exc
        if "nodes" in graph and "links" in graph:
            raise RequestError(
                "this is a UI-format workflow; export it in API format "
                "(ComfyUI: Workflow > Export (API))"
            )
        if isinstance(graph.get("prompt"), dict):
            graph = graph["prompt"]
        if not graph:
            raise RequestError("the workflow is empty")
        return graph

    async def _wait(
        self, session: uuid.UUID, prompt_id: str, *, name: str, wait_seconds: float
    ) -> RunResult:
        limit = min(wait_seconds, self._limits.max_wait_seconds)
        started = self._monotonic()
        while True:
            found = await self._api.get_json(f"/history/{_segment(prompt_id)}")
            entry = found.get(prompt_id) if isinstance(found, dict) else None
            if isinstance(entry, dict) and _finished(entry):
                return await self._collect(session, prompt_id, entry, name, started)
            if self._monotonic() - started >= limit:
                return RunResult(
                    prompt_id=prompt_id,
                    state="running",
                    seconds=round(self._monotonic() - started, 2),
                    detail="still queued or running; call comfy_result with this prompt_id later",
                )
            await self._sleep(self._limits.poll_seconds)

    async def _collect(
        self,
        session: uuid.UUID,
        prompt_id: str,
        entry: dict[str, Any],
        name: str,
        started: float,
    ) -> RunResult:
        status = entry.get("status") or {}
        failed = status.get("status_str") == "error"
        errors = tuple(
            _short(message[1])
            for message in status.get("messages") or []
            if isinstance(message, list)
            and len(message) == 2
            and message[0] in {"execution_error", "execution_interrupted"}
        )
        stem = f"{self._now():%Y%m%d-%H%M%S}-{slug(name)}"
        saved: list[SavedFile] = []
        texts: dict[str, Any] = {}
        for node, outputs in (entry.get("outputs") or {}).items():
            if not isinstance(outputs, dict):
                continue
            for kind, items in outputs.items():
                if not isinstance(items, list):
                    continue
                files = [i for i in items if isinstance(i, dict) and "filename" in i]
                if not files:
                    texts.setdefault(str(node), {})[kind] = items
                for item in files:
                    saved.append(await self._save(session, stem, str(node), str(kind), item))
        return RunResult(
            prompt_id=prompt_id,
            state="failed" if failed else "done",
            seconds=round(self._monotonic() - started, 2),
            files=tuple(saved),
            texts=texts,
            errors=errors,
        )

    async def _save(
        self, session: uuid.UUID, stem: str, node: str, kind: str, item: dict[str, Any]
    ) -> SavedFile:
        file_name = str(item["filename"])
        params = {
            "filename": file_name,
            "subfolder": str(item.get("subfolder") or ""),
            "type": str(item.get("type") or "output"),
        }
        target = self._workspace.new_target(session, stem, file_name)
        try:
            size = await self._api.download(params, target, max_bytes=self._limits.max_bytes)
        except ComfyError:
            Path(target).unlink(missing_ok=True)
            raise
        comfy_file = "/".join(p for p in (params["type"], params["subfolder"], file_name) if p)
        return SavedFile(node=node, path=str(target), comfy_file=comfy_file, kind=kind, bytes=size)


def _finished(entry: dict[str, Any]) -> bool:
    status = entry.get("status")
    if isinstance(status, dict):
        return bool(status.get("completed")) or status.get("status_str") in {"success", "error"}
    return bool(entry.get("outputs"))


def _queue_id(item: object) -> str:
    if isinstance(item, list) and len(item) > 1:
        return str(item[1])
    return str(item)


def _segment(value: str) -> str:
    if not value or "/" in value or value in {".", ".."}:
        raise RequestError(f"{value!r} is not a valid name")
    return value


def _short(data: object) -> str:
    if isinstance(data, dict):
        parts = [
            str(data.get(key))
            for key in ("node_type", "node_id", "exception_type", "exception_message")
            if data.get(key)
        ]
        return ": ".join(parts)[:DETAIL_CHARS] or "interrupted"
    return str(data)[:DETAIL_CHARS]
