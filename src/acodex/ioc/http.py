from __future__ import annotations

from functools import cache
from pathlib import Path

from diwire import Container

from acodex.config import load_config
from acodex.core.codex_app.bridge import CodexAppBridge
from acodex.core.codex_app.cdp import CodexCDPClient
from acodex.core.codex_app.cdp.pipe import PipeCDPClient, PipeLauncher
from acodex.http.mcp.handler import MCPRequestsHandler


@cache
def get_container() -> Container:
    container = Container()

    _register_http_dependencies(container)

    return container


def _register_http_dependencies(container: Container) -> None:
    config = load_config()
    settings = config.to_cdp_settings()
    container.add_instance(settings)
    if config.codex.cdp_transport == "pipe":
        client = PipeCDPClient(
            _settings=settings,
            launcher=PipeLauncher(Path(config.codex.app_path)),
            launch_timeout=config.codex.launch_timeout,
        )
        container.add_instance(client, provides=CodexCDPClient)
    else:
        container.add(CodexCDPClient)
    container.add_instance(config.to_bridge_settings())
    container.add(CodexAppBridge)
    container.add(MCPRequestsHandler)
