"""Settings, read from ``ENIKK_FILES_*`` environment variables."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field

from enikk_core_client.tokens import PROJECTED_TOKEN_FILE
from enikk_kernel.settings import ServiceSettings


class FilesSettings(ServiceSettings, env_prefix="ENIKK_FILES_"):
    core_url: str = "http://enikk-core.enikk.svc"
    token_file: Path = PROJECTED_TOKEN_FILE
    api_url: str = "https://desktop-ryzen5600gt-3060ti.tailddb3a7.ts.net:10001/api/v2"
    """SFTPGo's REST API on the owner's tailnet (ADR-0055 §1)."""
    account: str = ""
    """SFTPGo user to act as when the API key is bound to no user; empty when the key
    belongs to the shared account."""
    access: dict[str, list[str]] = Field(
        default_factory=lambda: {"enikk": [""], "rita": ["exchange"]}
    )
    """Folders each agent may reach ("" is the whole store). An agent not listed gets
    no access (ADR-0055 §2)."""
    deletable: list[str] = Field(default_factory=lambda: ["exchange"])
    """Folders inside which ``file_delete`` may remove files, for any agent that also
    reaches them ("" is the whole store, an empty list turns deleting off)."""
    max_file_mb: int = Field(default=500, ge=1, le=10240)
    """Largest file one call may move, either way."""
    request_seconds: float = Field(default=600.0, gt=0)
    workspace: Path = Path("/data")
    """The runtime's shared volume (ADR-0037 §7): uploads are read from the calling
    thread's tmp or worktree, downloads go to ``tmp/<session>/files``."""
    host: str = "0.0.0.0"  # noqa: S104 - reached only through its Service in the cluster.
    port: int = Field(default=8080, ge=1, le=65535)
    allowed_hosts: tuple[str, ...] = (
        "enikk-files",
        "enikk-files.enikk.svc",
        "enikk-files.enikk.svc.cluster.local",
        # agentgateway passes on the Host its caller used (ADR-0039 S3).
        "enikk-agentgateway",
        "enikk-agentgateway.enikk.svc",
        "enikk-agentgateway.enikk.svc.cluster.local",
    )
    """Host header values the MCP endpoint accepts, with any port."""
    verbose: bool = False
