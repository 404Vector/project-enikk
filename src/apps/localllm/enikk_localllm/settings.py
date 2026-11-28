"""Settings, read from ``ENIKK_LOCALLLM_*`` environment variables."""

from __future__ import annotations

from pydantic import Field

from enikk_kernel.settings import ServiceSettings


class LocalLlmSettings(ServiceSettings, env_prefix="ENIKK_LOCALLLM_"):
    base_url: str = "https://omen-max-16.tailddb3a7.ts.net/v1"
    """The OpenAI-compatible API on the owner's laptop, over the tailnet (ADR-0056 §1)."""
    default_model: str = "qwen3.5:9b"
    models: tuple[str, ...] = ("qwen3.5:9b",)
    """Models a call may ask for. Others are refused so that a call does not make the
    laptop swap models."""
    max_tokens: int = Field(default=2048, ge=1)
    """Most output tokens one call may ask for (about 10 per second)."""
    request_seconds: float = Field(default=240.0, gt=0)
    """How long one call may take on the laptop."""
    queue_seconds: float = Field(default=60.0, gt=0)
    """How long a call may wait for the one before it; the laptop serves one at a time."""
    host: str = "0.0.0.0"  # noqa: S104 - reached only through its Service in the cluster.
    port: int = Field(default=8080, ge=1, le=65535)
    allowed_hosts: tuple[str, ...] = (
        "enikk-localllm",
        "enikk-localllm.enikk.svc",
        "enikk-localllm.enikk.svc.cluster.local",
        # agentgateway passes on the Host its caller used (ADR-0039 S3).
        "enikk-agentgateway",
        "enikk-agentgateway.enikk.svc",
        "enikk-agentgateway.enikk.svc.cluster.local",
    )
    """Host header values the MCP endpoint accepts, with any port."""
    verbose: bool = False
