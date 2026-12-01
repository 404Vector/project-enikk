from __future__ import annotations

import base64
import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
import pydantic_core
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from starlette.testclient import TestClient

from enikk_comfyui.app import HEALTH_PATH, MCP_PATH, create_app
from enikk_comfyui.comfy_api import ComfyApi, ComfyError
from enikk_comfyui.defaults import DefaultModels
from enikk_comfyui.files import LocalFileError, Workspace
from enikk_comfyui.service import ComfyService, Limits, RequestError
from enikk_comfyui.tools import TOOLS
from enikk_contracts.mcp import TOKEN_AUDIENCE, TOKEN_ISSUER
from enikk_core_client.mcp_tokens import TOKEN_HEADER, TokenVerifier

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytestmark = pytest.mark.anyio

SESSION = uuid.uuid4()
BASE = "http://comfy.test:10007"
HOST = "testserver"
ACCEPT = {"accept": "application/json, text/event-stream"}
JWKS_URL = "http://core.test/v1/mcp/jwks"
KID = "test-key"
SIGNING_KEY = ec.generate_private_key(ec.SECP256R1())
WHEN = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
WORKFLOW = {
    "9": {"class_type": "SaveImage", "inputs": {"images": ["8", 0], "filename_prefix": "x"}}
}
PNG = b"\x89PNG-bytes"
MODELS = DefaultModels(
    unet="qwen_image_2.1_int8_convrot.safetensors",
    clip="qwen3vl_8b_w4a8.safetensors",
    clip_type="qwen_image",
    vae="qwen_image_2.1_vae_bf16.safetensors",
    steps=25,
    cfg=1.0,
    sampler="euler",
    scheduler="simple",
)


class FakeComfy:
    """ComfyUI's HTTP API in memory."""

    def __init__(self, *, polls_before_done: int = 1, fail: bool = False) -> None:
        self.polls_before_done = polls_before_done
        self.fail = fail
        self.queued: list[dict[str, Any]] = []
        self.uploads: list[tuple[str, bytes]] = []
        self.off = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.off:
            raise httpx.ConnectError("no route")
        path = request.url.path
        if path == "/prompt":
            self.queued.append(pydantic_core.from_json(request.content))
            return httpx.Response(200, json={"prompt_id": "p1", "number": 1, "node_errors": {}})
        if path == "/history/p1":
            self.polls_before_done -= 1
            if self.polls_before_done > 0:
                return httpx.Response(200, json={})
            return httpx.Response(200, json={"p1": self._entry()})
        if path == "/view":
            assert request.url.params["filename"] == "x_00001_.png"
            return httpx.Response(200, content=PNG)
        if path == "/upload/image":
            self.uploads.append((request.headers["content-type"], request.content))
            folder = "enikk" if b'name="subfolder"\r\n\r\nenikk' in request.content else ""
            return httpx.Response(
                200, json={"name": "hero.png", "subfolder": folder, "type": "input"}
            )
        if path == "/system_stats":
            return httpx.Response(200, json={"devices": [{"name": "RTX 3060 Ti"}]})
        if path == "/queue":
            return httpx.Response(
                200, json={"queue_running": [[1, "p1", {}, {}, []]], "queue_pending": []}
            )
        if path == "/object_info":
            return httpx.Response(
                200,
                json={
                    "KSampler": {"category": "sampling"},
                    "SaveImage": {"category": "image"},
                    "LoadImage": {"category": "image"},
                },
            )
        return httpx.Response(404, text="not found")

    def _entry(self) -> dict[str, Any]:
        if self.fail:
            error = {
                "node_id": "3",
                "node_type": "KSampler",
                "exception_type": "OutOfMemoryError",
                "exception_message": "CUDA out of memory",
            }
            return {
                "status": {
                    "status_str": "error",
                    "completed": False,
                    "messages": [["execution_start", {}], ["execution_error", error]],
                },
                "outputs": {},
            }
        return {
            "status": {"status_str": "success", "completed": True, "messages": []},
            "outputs": {
                "9": {"images": [{"filename": "x_00001_.png", "subfolder": "", "type": "output"}]},
                "12": {"text": ["a caption"]},
            },
        }


def _service(tmp_path: Path, comfy: FakeComfy, *, max_wait: float = 30.0) -> ComfyService:
    http = httpx.AsyncClient(transport=httpx.MockTransport(comfy.handler))
    clock = iter(float(n) for n in range(10_000))

    async def no_sleep(_: float) -> None:
        return None

    return ComfyService(
        ComfyApi(http, BASE, timeout=5.0),
        Workspace(tmp_path),
        Limits(max_wait_seconds=max_wait, poll_seconds=1.0, max_bytes=1024 * 1024),
        MODELS,
        now=lambda: WHEN,
        sleep=no_sleep,
        monotonic=lambda: next(clock),
    )


def _own(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / "tmp" / str(SESSION) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


async def test_run_saves_outputs_in_the_threads_tmp(tmp_path: Path) -> None:
    comfy = FakeComfy(polls_before_done=3)
    result = await _service(tmp_path, comfy).run(
        SESSION, workflow=WORKFLOW, workflow_file=None, name="Hero Pose", wait_seconds=60
    )
    assert result.state == "done"
    assert comfy.queued[0]["prompt"] == WORKFLOW
    assert len(result.files) == 1
    saved = result.files[0]
    assert saved.path.startswith(str(tmp_path / "tmp" / str(SESSION) / "comfyui"))
    assert "20261201-200000-hero-pose" in saved.path
    assert saved.comfy_file == "output/x_00001_.png"
    assert (tmp_path / saved.path).read_bytes() == PNG
    assert result.texts == {"12": {"text": ["a caption"]}}


async def test_generate_uses_the_default_models(tmp_path: Path) -> None:
    comfy = FakeComfy()
    result = await _service(tmp_path, comfy).generate(
        SESSION,
        prompt="a red robot",
        negative_prompt="",
        width=768,
        height=1024,
        steps=None,
        cfg=None,
        seed=None,
        references=[],
        name="robot",
        wait_seconds=60,
    )
    assert result.state == "done"
    assert result.seed is not None
    graph = comfy.queued[0]["prompt"]
    assert graph["1"]["inputs"]["unet_name"] == MODELS.unet
    assert graph["2"]["inputs"] == {"clip_name": MODELS.clip, "type": "qwen_image"}
    assert graph["3"]["inputs"]["vae_name"] == MODELS.vae
    assert graph["5"]["inputs"] == {"width": 768, "height": 1024, "batch_size": 1}
    sampler = graph["6"]["inputs"]
    assert (sampler["steps"], sampler["cfg"], sampler["seed"]) == (25, 1.0, result.seed)
    assert sampler["latent_image"] == ["5", 0]


async def test_generate_with_references_uploads_and_links_them(tmp_path: Path) -> None:
    comfy = FakeComfy()
    _own(tmp_path, "images/hero.png", PNG)
    result = await _service(tmp_path, comfy).generate(
        SESSION,
        prompt="make it blue",
        negative_prompt="",
        width=1024,
        height=1024,
        steps=30,
        cfg=2.5,
        seed=7,
        references=["images/hero.png"],
        name="",
        wait_seconds=60,
    )
    assert result.seed == 7
    assert len(comfy.uploads) == 1
    graph = comfy.queued[0]["prompt"]
    assert graph["101"] == {"class_type": "LoadImage", "inputs": {"image": "enikk/hero.png"}}
    assert graph["4"]["inputs"]["images.image_1"] == ["101", 0]
    assert graph["6"]["inputs"]["latent_image"] == ["4", 2]
    assert "5" not in graph
    assert (graph["6"]["inputs"]["steps"], graph["6"]["inputs"]["cfg"]) == (30, 2.5)


async def test_workflow_from_a_file_and_bad_inputs(tmp_path: Path) -> None:
    comfy = FakeComfy()
    service = _service(tmp_path, comfy)
    _own(tmp_path, "wf.json", pydantic_core.to_json({"prompt": WORKFLOW}))
    result = await service.run(
        SESSION, workflow=None, workflow_file="wf.json", name="", wait_seconds=60
    )
    assert result.state == "done"
    assert comfy.queued[0]["prompt"] == WORKFLOW

    _own(tmp_path, "ui.json", pydantic_core.to_json({"nodes": [], "links": []}))
    with pytest.raises(RequestError, match="API format"):
        await service.run(SESSION, workflow=None, workflow_file="ui.json", name="", wait_seconds=1)
    with pytest.raises(RequestError, match="exactly one"):
        await service.run(SESSION, workflow=None, workflow_file=None, name="", wait_seconds=1)
    other = tmp_path / "tmp" / str(uuid.uuid4()) / "wf.json"
    other.parent.mkdir(parents=True)
    other.write_bytes(pydantic_core.to_json(WORKFLOW))
    with pytest.raises(LocalFileError, match="only files under"):
        await service.run(SESSION, workflow=None, workflow_file=str(other), name="", wait_seconds=1)


async def test_a_long_run_is_collected_later(tmp_path: Path) -> None:
    comfy = FakeComfy(polls_before_done=50)
    service = _service(tmp_path, comfy, max_wait=5.0)
    first = await service.run(
        SESSION, workflow=WORKFLOW, workflow_file=None, name="", wait_seconds=280
    )
    assert first.state == "running"
    assert first.files == ()
    comfy.polls_before_done = 1
    later = await service.result(SESSION, "p1", name="", wait_seconds=10)
    assert later.state == "done"
    assert len(later.files) == 1


async def test_a_failed_run_reports_the_error(tmp_path: Path) -> None:
    result = await _service(tmp_path, FakeComfy(fail=True)).run(
        SESSION, workflow=WORKFLOW, workflow_file=None, name="", wait_seconds=60
    )
    assert result.state == "failed"
    assert result.errors == ("KSampler: 3: OutOfMemoryError: CUDA out of memory",)


async def test_upload_only_the_threads_files(tmp_path: Path) -> None:
    comfy = FakeComfy()
    service = _service(tmp_path, comfy)
    _own(tmp_path, "images/hero.png", PNG)
    uploaded = await service.upload(SESSION, "images/hero.png", subfolder="", overwrite=True)
    assert uploaded.name == "hero.png"
    assert comfy.uploads[0][0].startswith("multipart/form-data")
    assert PNG in comfy.uploads[0][1]
    with pytest.raises(LocalFileError):
        await service.upload(SESSION, "/etc/passwd", subfolder="", overwrite=False)


async def test_status_says_when_the_pc_is_off(tmp_path: Path) -> None:
    comfy = FakeComfy()
    service = _service(tmp_path, comfy)
    on = await service.status()
    assert on.reachable
    assert on.data["queue"] == {"running": ["p1"], "pending": []}
    comfy.off = True
    off = await service.status()
    assert not off.reachable
    assert "cannot be reached" in off.detail
    with pytest.raises(ComfyError):
        await service.run(SESSION, workflow=WORKFLOW, workflow_file=None, name="", wait_seconds=1)


async def test_nodes_are_filtered_by_search(tmp_path: Path) -> None:
    found = await _service(tmp_path, FakeComfy()).nodes([], "image")
    assert [n["name"] for n in found.data["nodes"]] == ["LoadImage", "SaveImage"]
    with pytest.raises(RequestError):
        await _service(tmp_path, FakeComfy()).models("../secrets")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _token(tools: list[str]) -> str:
    header = _b64(pydantic_core.to_json({"alg": "ES256", "typ": "JWT", "kid": KID}))
    claims = {
        "iss": TOKEN_ISSUER,
        "aud": TOKEN_AUDIENCE,
        "sub": "task:t",
        "iat": int(time.time()),
        "exp": int(time.time()) + 600,
        "task": "t",
        "lease": "l",
        "agent": "rita",
        "session": str(SESSION),
        "tools": tools,
    }
    signing_input = f"{header}.{_b64(pydantic_core.to_json(claims))}"
    r, s = decode_dss_signature(SIGNING_KEY.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
    return f"{signing_input}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def _verifier() -> TokenVerifier:
    numbers = SIGNING_KEY.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "crv": "P-256",
        "alg": "ES256",
        "use": "sig",
        "kid": KID,
        "x": _b64(numbers.x.to_bytes(32, "big")),
        "y": _b64(numbers.y.to_bytes(32, "big")),
    }

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"keys": [jwk]})

    return TokenVerifier(httpx.AsyncClient(transport=httpx.MockTransport(handler)), JWKS_URL)


@pytest.fixture
def mcp(tmp_path: Path) -> Iterator[tuple[TestClient, FakeComfy]]:
    comfy = FakeComfy()
    app = create_app(_service(tmp_path, comfy), _verifier(), allowed_hosts=(HOST,))
    with TestClient(app) as client:
        yield client, comfy


def _post(client: TestClient, body: dict[str, Any], token: str | None) -> dict[str, Any]:
    headers = dict(ACCEPT)
    if token is not None:
        headers[TOKEN_HEADER] = f"Bearer {token}"
    response = client.post(MCP_PATH, json=body, headers=headers)
    assert response.status_code == 200
    result: dict[str, Any] = response.json()["result"]
    return result


def _call(
    client: TestClient, name: str, arguments: dict[str, Any], token: str | None
) -> dict[str, Any]:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    return _post(client, body, token)


def test_health_and_tools(mcp: tuple[TestClient, FakeComfy]) -> None:
    client, _ = mcp
    assert client.get(HEALTH_PATH).json() == {"status": "ok"}
    listed = _post(client, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, None)
    assert sorted(tool["name"] for tool in listed["tools"]) == sorted(TOOLS)


def test_run_over_mcp_needs_a_token_naming_the_tool(mcp: tuple[TestClient, FakeComfy]) -> None:
    client, comfy = mcp
    refused = _call(client, "comfy_run", {"workflow": WORKFLOW}, None)
    assert refused["isError"]
    assert comfy.queued == []
    narrow = _call(client, "comfy_run", {"workflow": WORKFLOW}, _token(["comfyui:comfy_status"]))
    assert narrow["isError"]
    assert comfy.queued == []
    done = _call(client, "comfy_run", {"workflow": WORKFLOW}, _token(["comfyui:comfy_run"]))
    assert not done.get("isError")
    assert done["structuredContent"]["state"] == "done"
