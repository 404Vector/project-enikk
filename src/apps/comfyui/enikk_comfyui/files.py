"""Files on the runtime's shared volume (ADR-0060 §3): inputs come from the calling
thread's own tmp or worktree, results go to its ``tmp/<session>/comfyui``."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from enikk_kernel.errors import EnikkError

if TYPE_CHECKING:
    import uuid


class LocalFileError(EnikkError):
    """A local file cannot be read or written."""


class Workspace:
    def __init__(self, root: Path) -> None:
        self._root = root

    def _thread_roots(self, session: uuid.UUID) -> tuple[Path, ...]:
        return (self._root / "tmp" / str(session), self._root / "worktrees" / str(session))

    def output_dir(self, session: uuid.UUID) -> Path:
        return self._root / "tmp" / str(session) / "comfyui"

    def read(self, session: uuid.UUID, path: str, *, max_bytes: int) -> tuple[Path, bytes]:
        """A file under the thread's own tmp or worktree; nothing else is read."""
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self._root / "tmp" / str(session) / candidate
        resolved = candidate.resolve()
        if not any(resolved.is_relative_to(root.resolve()) for root in self._thread_roots(session)):
            raise LocalFileError(f"{path}: only files under this thread's tmp or worktree")
        try:
            if not resolved.is_file():
                raise LocalFileError(f"{path}: not a file")
            if resolved.stat().st_size > max_bytes:
                raise LocalFileError(f"{path}: larger than {max_bytes // (1024 * 1024)} MiB")
            return resolved, resolved.read_bytes()
        except OSError as exc:
            raise LocalFileError(f"{path}: cannot read ({exc.strerror})") from exc

    def new_target(self, session: uuid.UUID, stem: str, file_name: str) -> Path:
        """A new, unused path for one result file."""
        directory = self.output_dir(session)
        source = Path(file_name)
        suffix = re.sub(r"[^A-Za-z0-9.]", "", source.suffix)[:10] or ".bin"
        base = f"{stem}-{slug(source.stem)}"
        target = directory / f"{base}{suffix}"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            counter = 1
            while target.exists():
                counter += 1
                target = directory / f"{base}-{counter}{suffix}"
        except OSError as exc:
            raise LocalFileError(f"cannot create {directory} ({exc.strerror})") from exc
        return target


def slug(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-").lower()
    return cleaned[:40] or "file"
