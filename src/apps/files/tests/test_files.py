from __future__ import annotations

import base64
import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx
import pydantic_core
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from pydantic import SecretStr
from starlette.testclient import TestClient

from enikk_contracts.mcp import TOKEN_AUDIENCE, TOKEN_ISSUER
from enikk_core_client.mcp_tokens import TOKEN_HEADER, TokenVerifier
from enikk_files.app import HEALTH_PATH, MCP_PATH, create_app
from enikk_files.files import Workspace
from enikk_files.service import FileService, StoreRequestError
from enikk_files.sftpgo import Entry, NotFoundError, SftpgoApi, StoreError

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytestmark = pytest.mark.anyio

SESSION = uuid.uuid4()
HOST = "testserver"
ACCEPT = {"accept": "application/json, text/event-stream"}
JWKS_URL = "http://core.test/v1/mcp/jwks"
KID = "test-key"
SIGNING_KEY = ec.generate_private_key(ec.SECP256R1())
ALL_TOOLS = [
    "files:file_put",
    "files:file_get",
    "files:file_list",
    "files:file_move",
    "files:file_delete",
]
MB = 1024 * 1024
WHEN = datetime(2026, 11, 28, 17, 0, tzinfo=UTC)
ACCESS = {"enikk": [""], "rita": ["exchange"]}


class FakeStore:
    """The shared SFTPGo account in memory: files by absolute path."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []

    async def list_dir(self, path: str) -> list[Entry]:
        self.calls.append(("list", path))
        prefix = path.rstrip("/") + "/"
        names: dict[str, Entry] = {}
        found_dir = path == "/"
        for name, data in self.files.items():
            if not name.startswith(prefix):
                continue
            found_dir = True
            rest = name[len(prefix) :].split("/")
            if len(rest) == 1:
                names[rest[0]] = Entry(
                    name=rest[0], kind="file", size=len(data), modified_time=WHEN
                )
            else:
                names[rest[0]] = Entry(name=rest[0], kind="folder", size=None, modified_time=WHEN)
        if not found_dir:
            raise NotFoundError("list: 404")
        return list(names.values())

    async def upload(self, path: str, source: Path, size: int) -> None:
        self.calls.append(("upload", path))
        data = source.read_bytes()
        assert len(data) == size
        self.files[path] = data

    async def download(self, path: str, target: Path, *, max_bytes: int) -> int:
        self.calls.append(("download", path))
        data = self.files[path]
        target.write_bytes(data)
        return len(data)

    async def delete_file(self, path: str) -> None:
        self.calls.append(("delete", path))
        del self.files[path]

    async def make_dir(self, path: str) -> None:
        self.calls.append(("mkdir", path))

    async def move(self, path: str, target: str) -> None:
        self.calls.append(("move", f"{path} -> {target}"))
        self.files[target] = self.files.pop(path)


def _own(tmp_path: Path, name: str = "hero.png", data: bytes = b"png-bytes") -> Path:
    path = tmp_path / "tmp" / str(SESSION) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _service(tmp_path: Path, store: FakeStore, max_bytes: int = MB) -> FileService:
    return FileService(
        store, Workspace(tmp_path), access=ACCESS, deletable=["exchange"], max_bytes=max_bytes
    )


# ---------------------------------------------------------------- service


async def test_put_into_an_allowed_folder(tmp_path: Path) -> None:
    store = FakeStore()
    _own(tmp_path)
    result = await _service(tmp_path, store).put(
        "rita", SESSION, "hero.png", "exchange/to-unity/", overwrite=False
    )
    assert result.path == "exchange/to-unity/hero.png"
    assert result.replaced is False
    assert "/exchange/to-unity/hero.png" in store.files


async def test_each_agent_reaches_only_its_folders(tmp_path: Path) -> None:
    store = FakeStore()
    store.files["/private/notes.txt"] = b"x"
    service = _service(tmp_path, store)
    _own(tmp_path)
    with pytest.raises(StoreRequestError, match=r"outside your folders \(exchange\)"):
        await service.put("rita", SESSION, "hero.png", "private/", overwrite=False)
    with pytest.raises(StoreRequestError, match="outside your folders"):
        await service.get("rita", SESSION, "private/notes.txt")
    with pytest.raises(StoreRequestError, match="outside your folders"):
        await service.list_folder("rita", "")
    with pytest.raises(StoreRequestError, match="outside your folders"):
        await service.put("rita", SESSION, "hero.png", "exchange-x/a.png", overwrite=False)
    with pytest.raises(StoreRequestError, match="no access"):
        await service.list_folder("arcana", "exchange")
    assert store.calls == []
    listed = await service.list_folder("enikk", "")
    assert [entry.name for entry in listed.entries] == ["private"]


async def test_an_existing_file_is_replaced_only_when_asked(tmp_path: Path) -> None:
    store = FakeStore()
    service = _service(tmp_path, store)
    _own(tmp_path)
    await service.put("enikk", SESSION, "hero.png", "a/hero.png", overwrite=False)
    with pytest.raises(StoreRequestError, match="overwrite=true"):
        await service.put("enikk", SESSION, "hero.png", "a/hero.png", overwrite=False)
    _own(tmp_path, data=b"new")
    result = await service.put("enikk", SESSION, "hero.png", "a/hero.png", overwrite=True)
    assert result.replaced is True
    assert store.files["/a/hero.png"] == b"new"


async def test_get_downloads_into_the_threads_files_folder(tmp_path: Path) -> None:
    store = FakeStore()
    store.files["/exchange/from-unity/shot.png"] = b"shot"
    result = await _service(tmp_path, store).get("rita", SESSION, "exchange/from-unity/shot.png")
    expected = tmp_path / "tmp" / str(SESSION) / "files" / "exchange" / "from-unity" / "shot.png"
    assert result.path == str(expected)
    assert expected.read_bytes() == b"shot"


async def test_get_refuses_folders_missing_and_large_files(tmp_path: Path) -> None:
    store = FakeStore()
    store.files["/sub/a.bin"] = b"x" * 10
    service = _service(tmp_path, store, max_bytes=5)
    with pytest.raises(StoreRequestError, match="folder"):
        await service.get("enikk", SESSION, "sub")
    with pytest.raises(StoreRequestError, match="larger than"):
        await service.get("enikk", SESSION, "sub/a.bin")
    with pytest.raises(StoreRequestError, match="not found"):
        await service.get("enikk", SESSION, "nope/a.bin")
    with pytest.raises(StoreRequestError):
        await service.get("enikk", SESSION, "../etc/passwd")


async def test_delete_only_files_inside_the_deletable_folders(tmp_path: Path) -> None:
    store = FakeStore()
    store.files["/exchange/test/a.txt"] = b"abc"
    store.files["/exchange/test/sub/b.txt"] = b"b"
    store.files["/private/notes.txt"] = b"x"
    service = _service(tmp_path, store)
    result = await service.delete("rita", "exchange/test/a.txt")
    assert (result.path, result.size) == ("exchange/test/a.txt", 3)
    assert "/exchange/test/a.txt" not in store.files
    with pytest.raises(StoreRequestError, match="only files can be deleted"):
        await service.delete("rita", "exchange/test/sub")
    with pytest.raises(StoreRequestError, match="not found"):
        await service.delete("rita", "exchange/test/a.txt")
    with pytest.raises(StoreRequestError, match="outside your folders"):
        await service.delete("rita", "private/notes.txt")
    # enikk reaches the whole store, but deletes only inside exchange.
    with pytest.raises(StoreRequestError, match="only inside exchange"):
        await service.delete("enikk", "private/notes.txt")
    with pytest.raises(StoreRequestError, match="only inside exchange"):
        await service.delete("enikk", "exchange")
    assert "/private/notes.txt" in store.files
    assert "/exchange/test/sub/b.txt" in store.files
    assert [c for c in store.calls if c[0] == "delete"] == [("delete", "/exchange/test/a.txt")]


async def test_move_renames_and_creates_missing_folders(tmp_path: Path) -> None:
    store = FakeStore()
    store.files["/inbox/a.txt"] = b"abc"
    service = _service(tmp_path, store)
    result = await service.move("enikk", "inbox/a.txt", ".trash/2026-11-28/inbox/")
    assert (result.source, result.path, result.size) == (
        "inbox/a.txt",
        ".trash/2026-11-28/inbox/a.txt",
        3,
    )
    assert store.files == {"/.trash/2026-11-28/inbox/a.txt": b"abc"}
    assert ("mkdir", "/.trash/2026-11-28/inbox") in store.calls
    await service.move("enikk", ".trash/2026-11-28/inbox/a.txt", ".trash/2026-11-28/inbox/b.txt")
    assert len([c for c in store.calls if c[0] == "mkdir"]) == 1


async def test_move_never_replaces_or_moves_folders(tmp_path: Path) -> None:
    store = FakeStore()
    store.files["/exchange/a.txt"] = b"a"
    store.files["/exchange/b.txt"] = b"b"
    store.files["/exchange/sub/c.txt"] = b"c"
    store.files["/private/d.txt"] = b"d"
    service = _service(tmp_path, store)
    with pytest.raises(StoreRequestError, match="already exists"):
        await service.move("rita", "exchange/a.txt", "exchange/b.txt")
    with pytest.raises(StoreRequestError, match="only files can be moved"):
        await service.move("rita", "exchange/sub", "exchange/sub2")
    with pytest.raises(StoreRequestError, match="not found"):
        await service.move("rita", "exchange/none.txt", "exchange/x.txt")
    with pytest.raises(StoreRequestError, match="same"):
        await service.move("rita", "exchange/a.txt", "exchange/a.txt")
    with pytest.raises(StoreRequestError, match="outside your folders"):
        await service.move("rita", "exchange/a.txt", "private/a.txt")
    with pytest.raises(StoreRequestError, match="outside your folders"):
        await service.move("rita", "private/d.txt", "exchange/d.txt")
    assert [c for c in store.calls if c[0] == "move"] == []
    assert store.files["/exchange/b.txt"] == b"b"


async def test_deleting_is_off_without_deletable_folders(tmp_path: Path) -> None:
    store = FakeStore()
    store.files["/exchange/a.txt"] = b"a"
    service = FileService(store, Workspace(tmp_path), access=ACCESS, max_bytes=MB)
    with pytest.raises(StoreRequestError, match="only inside none"):
        await service.delete("enikk", "exchange/a.txt")
    assert store.calls == []


async def test_list_orders_folders_first(tmp_path: Path) -> None:
    store = FakeStore()
    store.files["/b.txt"] = b"1"
    store.files["/a/c.txt"] = b"2"
    listed = await _service(tmp_path, store).list_folder("enikk", "")
    assert [(e.name, e.kind) for e in listed.entries] == [("a", "folder"), ("b.txt", "file")]
    with pytest.raises(StoreRequestError, match="no such folder"):
        await _service(tmp_path, store).list_folder("enikk", "missing")


# ---------------------------------------------------------------- SFTPGo REST client


def _api(handler: httpx.MockTransport, account: str = "") -> SftpgoApi:
    return SftpgoApi(
        httpx.AsyncClient(transport=handler),
        "https://store.test/api/v2",
        SecretStr("k1"),
        account=account,
    )


async def test_the_key_and_listing() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = [
            {"name": "d", "mode": 2147484141, "last_modified": "2026-11-28T17:00:00Z"},
            {"name": "f.png", "size": 3, "mode": 420, "last_modified": "2026-11-28T17:00:00Z"},
        ]
        return httpx.Response(200, content=pydantic_core.to_json(body))

    entries = await _api(httpx.MockTransport(handler)).list_dir("/exchange")
    assert [(e.name, e.kind, e.size) for e in entries] == [
        ("d", "folder", None),
        ("f.png", "file", 3),
    ]
    assert seen[0].headers["x-sftpgo-api-key"] == "k1"
    await _api(httpx.MockTransport(handler), account="enikk").list_dir("/")
    assert seen[1].headers["x-sftpgo-api-key"] == "k1.enikk"
    assert seen[0].url.path == "/api/v2/user/dirs"
    assert seen[0].url.params["path"] == "/exchange"


async def test_upload_streams_the_body_and_creates_parents(tmp_path: Path) -> None:
    source = tmp_path / "a.bin"
    source.write_bytes(b"0123456789")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, content=b'{"message":"ok"}')

    await _api(httpx.MockTransport(handler)).upload("/x/a.bin", source, 10)
    request = seen[0]
    assert request.url.path == "/api/v2/user/files/upload"
    assert request.url.params["path"] == "/x/a.bin"
    assert request.url.params["mkdir_parents"] == "true"
    assert request.read() == b"0123456789"


async def test_delete_removes_one_file() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b'{"message":"ok"}')

    await _api(httpx.MockTransport(handler)).delete_file("/exchange/a.txt")
    assert seen[0].method == "DELETE"
    assert seen[0].url.path == "/api/v2/user/files"
    assert seen[0].url.params["path"] == "/exchange/a.txt"


async def test_move_and_mkdir_requests() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200 if "move" in request.url.path else 201, content=b"{}")

    api = _api(httpx.MockTransport(handler))
    await api.make_dir("/.trash/x")
    await api.move("/a.txt", "/.trash/x/a.txt")
    assert (seen[0].method, seen[0].url.path) == ("POST", "/api/v2/user/dirs")
    assert seen[0].url.params["mkdir_parents"] == "true"
    assert (seen[1].method, seen[1].url.path) == ("POST", "/api/v2/user/file-actions/move")
    assert seen[1].url.params["path"] == "/a.txt"
    assert seen[1].url.params["target"] == "/.trash/x/a.txt"


async def test_errors_carry_the_status_but_not_the_key() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=b'{"message":"","error":"permission denied"}')

    with pytest.raises(StoreError) as caught:
        await _api(httpx.MockTransport(handler)).list_dir("/")
    assert "403 permission denied" in str(caught.value)
    assert "k1" not in str(caught.value)


async def test_a_404_is_not_found() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b'{"message":"not found"}')

    with pytest.raises(NotFoundError):
        await _api(httpx.MockTransport(handler)).list_dir("/nope")


async def test_download_streams_and_stops_at_the_limit(tmp_path: Path) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"abcdef")

    api = _api(httpx.MockTransport(handler))
    assert await api.download("/f", tmp_path / "out", max_bytes=10) == 6
    assert (tmp_path / "out").read_bytes() == b"abcdef"
    with pytest.raises(StoreError, match="larger than"):
        await api.download("/f", tmp_path / "small", max_bytes=3)
    assert not (tmp_path / "small").exists()


# ---------------------------------------------------------------- MCP


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _token(tools: list[str] = ALL_TOOLS, *, agent: str = "rita") -> str:
    header = _b64(pydantic_core.to_json({"alg": "ES256", "typ": "JWT", "kid": KID}))
    claims = {
        "iss": TOKEN_ISSUER,
        "aud": TOKEN_AUDIENCE,
        "sub": "task:t",
        "iat": int(time.time()),
        "exp": int(time.time()) + 600,
        "task": "t",
        "lease": "l",
        "agent": agent,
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
def mcp(tmp_path: Path) -> Iterator[tuple[TestClient, FakeStore]]:
    store = FakeStore()
    app = create_app(_service(tmp_path, store), _verifier(), allowed_hosts=(HOST,))
    with TestClient(app) as client:
        yield client, store


def _call(
    client: TestClient, name: str, arguments: dict[str, object], token: str | None
) -> dict[str, object]:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    headers = dict(ACCEPT)
    if token is not None:
        headers[TOKEN_HEADER] = f"Bearer {token}"
    response = client.post(MCP_PATH, json=body, headers=headers)
    assert response.status_code == 200
    result: dict[str, object] = response.json()["result"]
    return result


def test_health_and_tools(mcp: tuple[TestClient, FakeStore]) -> None:
    client, _ = mcp
    assert client.get(HEALTH_PATH).json() == {"status": "ok"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    tools = client.post(MCP_PATH, json=body, headers=ACCEPT).json()["result"]["tools"]
    assert {tool["name"] for tool in tools} == {
        "file_put",
        "file_get",
        "file_list",
        "file_move",
        "file_delete",
    }


def test_put_over_mcp_checks_the_tokens_agent(
    mcp: tuple[TestClient, FakeStore], tmp_path: Path
) -> None:
    client, store = mcp
    _own(tmp_path)
    put = _call(client, "file_put", {"path": "hero.png", "dest": "exchange/"}, _token())
    assert put["isError"] is False
    assert "/exchange/hero.png" in store.files
    refused = _call(client, "file_put", {"path": "hero.png", "dest": "x/"}, _token())
    assert refused["isError"] is True
    put = _call(client, "file_put", {"path": "hero.png", "dest": "x/"}, _token(agent="enikk"))
    assert put["isError"] is False
    assert "/x/hero.png" in store.files


def test_without_a_valid_token_nothing_moves(mcp: tuple[TestClient, FakeStore]) -> None:
    client, store = mcp
    assert _call(client, "file_list", {}, None)["isError"] is True
    result = _call(client, "file_put", {"path": "x.png"}, _token(["files:file_get"]))
    assert result["isError"] is True
    assert store.calls == []
