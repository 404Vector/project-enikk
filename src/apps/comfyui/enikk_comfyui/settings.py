"""Settings, read from ``ENIKK_COMFYUI_*`` environment variables."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field

from enikk_kernel.settings import ServiceSettings


class ComfySettings(ServiceSettings, env_prefix="ENIKK_COMFYUI_"):
    core_url: str = "http://enikk-core.enikk.svc"
    """Core, for its public token keys (``/v1/mcp/jwks``); no credential is fetched."""
    base_url: str = "http://desktop-ryzen5600gt-3060ti.tailddb3a7.ts.net:10007"
    """ComfyUI's HTTP API on the owner's PC, over the tailnet (ADR-0060 §1)."""
    request_seconds: float = Field(default=60.0, gt=0)
    """How long one HTTP request to ComfyUI may take (not a whole run)."""
    max_wait_seconds: float = Field(default=290.0, gt=0)
    """Longest a run may be waited for in one tool call; the gateway allows 330 s."""
    poll_seconds: float = Field(default=1.5, gt=0)
    """How often a running prompt's history is checked."""
    default_unet: str = "qwen_image_2.1_int8_convrot.safetensors"
    """comfy_generate's diffusion model (ADR-0060 §4)."""
    default_clip: str = "qwen3vl_8b_w4a8.safetensors"
    default_clip_type: str = "qwen_image"
    default_vae: str = "qwen_image_2.1_vae_bf16.safetensors"
    default_steps: int = Field(default=25, ge=1, le=150)
    default_cfg: float = Field(default=1.0, ge=0, le=30)
    default_sampler: str = "euler"
    default_scheduler: str = "simple"
    max_file_mb: int = Field(default=200, ge=1, le=4096)
    """Largest file one upload or one result download may be."""
    workspace: Path = Path("/data")
    """The runtime's shared volume (ADR-0037 §7): uploads come from the calling
    thread's tmp or worktree, results go to ``tmp/<session>/comfyui``."""
    host: str = "0.0.0.0"  # noqa: S104 - reached only through its Service in the cluster.
    port: int = Field(default=8080, ge=1, le=65535)
    allowed_hosts: tuple[str, ...] = (
        "enikk-comfyui",
        "enikk-comfyui.enikk.svc",
        "enikk-comfyui.enikk.svc.cluster.local",
        # agentgateway passes on the Host its caller used (ADR-0039 S3).
        "enikk-agentgateway",
        "enikk-agentgateway.enikk.svc",
        "enikk-agentgateway.enikk.svc.cluster.local",
    )
    """Host header values the MCP endpoint accepts, with any port."""
    verbose: bool = False
