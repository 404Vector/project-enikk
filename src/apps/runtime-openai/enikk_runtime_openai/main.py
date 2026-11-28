"""Process entry point: ``enikk-runtime-openai``."""

from __future__ import annotations

import asyncio
import logging
import sys

from enikk_kernel.errors import EnikkError
from enikk_kernel.logging import configure_logging
from enikk_runtime_openai.app import RuntimeOpenAiApp
from enikk_runtime_openai.settings import RuntimeOpenAiSettings

_log = logging.getLogger(__name__)


def main() -> None:
    settings = RuntimeOpenAiSettings()
    configure_logging(verbose=settings.verbose)
    try:
        asyncio.run(RuntimeOpenAiApp(settings).run())
    except EnikkError as error:
        _log.error("error: %s", error)
        sys.exit(error.exit_code)
