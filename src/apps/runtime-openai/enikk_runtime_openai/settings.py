"""Settings, read from ``ENIKK_RUNTIME_OPENAI_*`` environment variables."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field

from enikk_core_client.tokens import PROJECTED_TOKEN_FILE
from enikk_engine_openai.engine import OpenAiEngineConfig
from enikk_kernel.settings import ServiceSettings, SettingsModel
from enikk_runtime.worker import WorkerPolicy


class WorkerSettings(SettingsModel):
    wait_seconds: int = Field(default=20, ge=0, le=25)
    backoff_max_seconds: float = Field(default=30.0, gt=0)
    slots: int = Field(default=1, ge=1, le=2)
    """The local model serves one call at a time (ADR-0056)."""

    def to_policy(self) -> WorkerPolicy:
        return WorkerPolicy(
            wait_seconds=self.wait_seconds,
            backoff_max_seconds=self.backoff_max_seconds,
            slots=self.slots,
        )


class ModelSettings(SettingsModel):
    base_url: str = "https://omen-max-16.tailddb3a7.ts.net/v1"
    """The owner's local OpenAI-compatible API over the tailnet (ADR-0056 §1)."""
    models: tuple[str, ...] = ("qwen3.5:9b",)
    think: bool = False
    temperature: float = Field(default=0.2, ge=0, le=2)
    request_seconds: float = Field(default=300.0, gt=0)


class McpSettings(SettingsModel):
    """MCP tools through agentgateway (ADR-0039 §2)."""

    enabled: bool = False
    gateway_url: str = "http://enikk-agentgateway.enikk.svc"
    seconds: float = Field(default=330.0, gt=0)
    seconds_by_server: dict[str, float] = Field(default_factory=lambda: {"files": 900.0})


class RuntimeOpenAiSettings(ServiceSettings, env_prefix="ENIKK_RUNTIME_OPENAI_"):
    core_url: str = "http://enikk-core.enikk.svc"
    token_file: Path = PROJECTED_TOKEN_FILE
    langfuse_url: str = "https://jp.cloud.langfuse.com"
    tracing: bool = True
    verbose: bool = False
    sessions_dir: Path = Path("/data/sessions/openai")
    """Each session's conversation, on the shared volume (ADR-0057 §2, I-11)."""
    tmp_root: Path = Path("/data/tmp")
    """The shared volume's tmp: files the session may send live in ``<tmp_root>/<session>``."""
    worker: WorkerSettings = WorkerSettings()
    model: ModelSettings = ModelSettings()
    mcp: McpSettings = McpSettings()

    def engine_config(self) -> OpenAiEngineConfig:
        return OpenAiEngineConfig(
            base_url=self.model.base_url,
            models=self.model.models,
            sessions_dir=self.sessions_dir,
            tmp_root=self.tmp_root,
            mcp_gateway=self.mcp.gateway_url if self.mcp.enabled else None,
            think=self.model.think,
            temperature=self.model.temperature,
            request_seconds=self.model.request_seconds,
            mcp_seconds=self.mcp.seconds,
            mcp_seconds_by_server=self.mcp.seconds_by_server,
        )
