"""Service entry point: ``python -m src.main`` or ``uvicorn src.api.app:app``."""

from __future__ import annotations

import uvicorn

from configs.settings import get_settings


def run() -> None:
    settings = get_settings()
    uvicorn.run(
        "src.api.app:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        reload=settings.reload,
        ws_max_size=settings.ws_max_message_bytes,
    )


if __name__ == "__main__":
    run()
