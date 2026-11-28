from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from enikk_runtime_openai.settings import RuntimeOpenAiSettings

if TYPE_CHECKING:
    import pytest


def test_engine_config_follows_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENIKK_RUNTIME_OPENAI_MCP__ENABLED", "true")
    monkeypatch.setenv("ENIKK_RUNTIME_OPENAI_MODEL__MODELS", '["qwen3.5:9b","gemma4-it:e4b"]')
    monkeypatch.setenv("ENIKK_RUNTIME_OPENAI_SESSIONS_DIR", "/data/sessions/openai")
    config = RuntimeOpenAiSettings().engine_config()
    assert config.mcp_gateway == "http://enikk-agentgateway.enikk.svc"
    assert config.models == ("qwen3.5:9b", "gemma4-it:e4b")
    assert config.sessions_dir == Path("/data/sessions/openai")
    assert config.mcp_seconds_by_server == {"files": 900.0}
    assert config.think is False


def test_mcp_is_off_by_default() -> None:
    assert RuntimeOpenAiSettings().engine_config().mcp_gateway is None
