"""Files and reactions a session sends to its thread, and attached files (ADR-0042)."""

from __future__ import annotations

import base64
import uuid

import pytest

from enikk_connector_slack.events import EventCallback, SlackFile, SlackMessage
from enikk_connector_slack.inbound import InboundHandler
from enikk_connector_slack.outbound import FILE_FAILED, OutboxRelay, RelayPolicy
from enikk_connector_slack.ports import SlackDeliveryError
from enikk_connector_slack.routing import Router
from enikk_connector_slack.slack import SlackWebApi, read_body
from enikk_connector_slack.testing import BOT, CONFIG, OWNER, FakeCore, FakeSlack
from enikk_contracts.attachments import MAX_ATTACHMENTS
from enikk_contracts.common import ConnectorKind, ConversationRef
from enikk_contracts.outbox import OutboundKind, OutboundMessage, OutboxFile

pytestmark = pytest.mark.anyio

POLICY = RelayPolicy(wait_seconds=0, batch=10, backoff_max_seconds=4)
PNG = b"\x89PNG-image"


def _outbound(kind: OutboundKind, text: str) -> OutboundMessage:
    return OutboundMessage(
        message_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        source_event_id="slack:D1:5.0",
        conversation=ConversationRef(connector=ConnectorKind.SLACK, channel="D1", thread="5.0"),
        kind=kind,
        text=text,
    )


def _with_file(core: FakeCore, message: OutboundMessage) -> None:
    core.files[message.message_id] = OutboxFile(
        filename="e-done.png", content_base64=base64.b64encode(PNG).decode()
    )


async def test_a_file_is_uploaded_in_the_thread_without_marking_the_request() -> None:
    core, slack = FakeCore(), FakeSlack()
    message = _outbound(OutboundKind.FILE, "done icon")
    _with_file(core, message)
    core.pending = [message]

    assert await OutboxRelay(core, slack, POLICY).relay_once() == 1

    assert slack.files == [("D1", "5.0", "e-done.png", PNG, "done icon")]
    assert slack.reactions == []
    assert slack.posts == []
    assert core.acked == [message.message_id]


async def test_a_refused_file_is_reported_in_the_thread() -> None:
    core, slack = FakeCore(), FakeSlack()
    message = _outbound(OutboundKind.FILE, "done icon")
    _with_file(core, message)
    core.pending = [message]
    slack.fail_files.append(SlackDeliveryError("files.uploadV2: invalid", transient=False))

    await OutboxRelay(core, slack, POLICY).relay_once()

    assert slack.posts == [("D1", "5.0", FILE_FAILED.format(name="e-done.png"))]
    assert core.acked == [message.message_id]


async def test_a_reaction_goes_on_the_source_message_only() -> None:
    core, slack = FakeCore(), FakeSlack()
    message = _outbound(OutboundKind.REACTION, "e-remember")
    core.pending = [message]

    await OutboxRelay(core, slack, POLICY).relay_once()

    assert slack.reactions == [("+", "5.0", "e-remember")]
    assert slack.posts == []


def _message(**fields: object) -> SlackMessage:
    values: dict[str, object] = {
        "type": "message",
        "channel": "D1",
        "channel_type": "im",
        "user": OWNER,
        "text": "look",
        "ts": "2.0",
    }
    values.update(fields)
    return SlackMessage.model_validate(values)


def test_a_message_with_files_is_routed_and_names_them() -> None:
    router = Router(CONFIG, bot_user_id=BOT)
    event = router.route(_message(subtype="file_share", files=[{"name": "a.png"}]))
    assert event is not None
    assert event.text.startswith("look\n\n[첨부 파일 1개: a.png.")


def test_files_without_text_still_reach_the_agent() -> None:
    router = Router(CONFIG, bot_user_id=BOT)
    event = router.route(_message(subtype="file_share", text="", files=[{"name": "a.pdf"}]))
    assert event is not None
    assert event.text.startswith("[첨부 파일 1개: a.pdf.")


def test_other_subtypes_are_still_ignored() -> None:
    router = Router(CONFIG, bot_user_id=BOT)
    assert router.route(_message(subtype="message_changed")) is None


def test_the_event_lists_the_attachments_with_safe_names() -> None:
    router = Router(CONFIG, bot_user_id=BOT)
    files = [{"id": "F1", "name": "../a.png", "size": 10}, {"id": "F2", "name": "", "size": 3}]

    event = router.route(_message(subtype="file_share", files=files))

    assert event is not None
    assert [(a.name, a.size) for a in event.attachments] == [("_a.png", 10), ("attachment-2", 3)]


def test_attachments_beyond_the_limit_are_named_as_skipped() -> None:
    router = Router(CONFIG, bot_user_id=BOT)
    files = [{"id": f"F{i}", "name": f"{i}.png"} for i in range(12)]

    event = router.route(_message(subtype="file_share", files=files))

    assert event is not None
    assert len(event.attachments) == MAX_ATTACHMENTS
    assert "10개를 넘는 2개는 받지 않았다" in event.text


async def test_attachments_are_uploaded_after_the_acknowledgement() -> None:
    core, slack = FakeCore(), FakeSlack()
    slack.downloads["F1"] = PNG
    handler = InboundHandler(
        core, slack, Router(CONFIG, bot_user_id=BOT), submit_timeout=1, retry_seconds=0
    )
    files = [{"id": "F1", "name": "a.png", "size": len(PNG)}, {"id": "F2", "name": "b.png"}]
    callback = EventCallback(
        type="event_callback", event=_message(subtype="file_share", files=files)
    )

    decision = await handler.handle(callback)
    assert decision.task_id is not None
    await handler.upload_attachments(decision.task_id, decision.files)

    assert [(index, upload.failure) for _, index, upload in core.attachments] == [
        (0, None),
        (1, "file F2: download answered 404"),
    ]
    first = core.attachments[0][2].content_base64
    assert first is not None
    assert base64.b64decode(first) == PNG


class _FilesWeb:
    token = "xoxb-test"

    def __init__(self, url: str) -> None:
        self.url = url

    async def files_info(self, **kwargs: object) -> dict[str, object]:
        return {"ok": True, "file": {"url_private_download": self.url}}


async def test_a_download_address_outside_slack_is_refused() -> None:
    api = SlackWebApi(_FilesWeb("https://example.com/a.png"))  # type: ignore[arg-type]

    with pytest.raises(SlackDeliveryError, match="no Slack download address"):
        await api.download_file(SlackFile(id="F1", name="a.png"), 10)


def _handler(core: FakeCore, slack: FakeSlack) -> InboundHandler:
    return InboundHandler(
        core, slack, Router(CONFIG, bot_user_id=BOT), submit_timeout=1, retry_seconds=0
    )


async def test_a_short_download_is_tried_again() -> None:
    core, slack = FakeCore(), FakeSlack()
    slack.download_sequences["F1"] = [PNG[:3], PNG]
    file = SlackFile(id="F1", name="a.png", size=len(PNG))

    await _handler(core, slack).upload_attachments(uuid.uuid4(), (file,))

    (upload,) = [u for _, _, u in core.attachments]
    assert upload.content_base64 is not None
    assert base64.b64decode(upload.content_base64) == PNG
    assert slack.download_calls == ["F1", "F1"]


async def test_a_download_still_short_after_the_tries_keeps_the_longest_copy() -> None:
    core, slack = FakeCore(), FakeSlack()
    slack.download_sequences["F1"] = [PNG[:3], PNG[:5], PNG[:4]]
    file = SlackFile(id="F1", name="a.png", size=len(PNG))

    await _handler(core, slack).upload_attachments(uuid.uuid4(), (file,))

    (upload,) = [u for _, _, u in core.attachments]
    assert upload.content_base64 is not None
    assert base64.b64decode(upload.content_base64) == PNG[:5]
    assert slack.download_calls == ["F1", "F1", "F1"]


async def test_a_transient_download_error_is_tried_again() -> None:
    core, slack = FakeCore(), FakeSlack()
    slack.download_sequences["F1"] = [
        SlackDeliveryError("file F1: ClientPayloadError()", transient=True),
        PNG,
    ]
    file = SlackFile(id="F1", name="a.png", size=len(PNG))

    await _handler(core, slack).upload_attachments(uuid.uuid4(), (file,))

    (upload,) = [u for _, _, u in core.attachments]
    assert upload.failure is None


async def test_transient_errors_on_every_try_are_reported_as_failed() -> None:
    core, slack = FakeCore(), FakeSlack()
    error = SlackDeliveryError("file F1: ClientPayloadError()", transient=True)
    slack.download_sequences["F1"] = [error, error, error]
    file = SlackFile(id="F1", name="a.png", size=len(PNG))

    await _handler(core, slack).upload_attachments(uuid.uuid4(), (file,))

    (upload,) = [u for _, _, u in core.attachments]
    assert upload.failure == "file F1: ClientPayloadError()"


class _Chunks:
    """A body that arrives in pieces, as ``aiohttp.StreamReader`` gives it."""

    def __init__(self, *chunks: bytes) -> None:
        self._chunks = chunks

    def iter_chunked(self, _: int) -> _Chunks:
        self._left = list(self._chunks)
        return self

    def __aiter__(self) -> _Chunks:
        return self

    async def __anext__(self) -> bytes:
        if not self._left:
            raise StopAsyncIteration
        return self._left.pop(0)


async def test_the_whole_body_is_read_not_only_the_first_chunk() -> None:
    body = await read_body(_Chunks(b"a" * 16_384, b"b" * 16_384, b"c"), 100_000)  # type: ignore[arg-type]
    assert body == b"a" * 16_384 + b"b" * 16_384 + b"c"


async def test_a_body_over_the_limit_is_refused() -> None:
    with pytest.raises(SlackDeliveryError, match="larger than 5 bytes"):
        await read_body(_Chunks(b"abc", b"def"), 5)  # type: ignore[arg-type]
