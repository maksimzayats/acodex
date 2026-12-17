from __future__ import annotations

import asyncio
import json
import plistlib
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from diwire import Container
from typer.testing import CliRunner

from acodex.cli.codex import CodexAppError, CodexAppManager
from acodex.cli.commands.codex import codex_app
from acodex.cli.doctor import Doctor
from acodex.cli.presenters.codex import CodexPresenter
from acodex.config import load_config
from acodex.core.codex_app.cdp import CodexCDPClient, CodexCDPError, CodexCDPSettings
from acodex.core.codex_app.cdp.pipe import PipeCDPClient, PipeLauncher
from acodex.ioc.http import _register_http_dependencies

# An executable fixture exercises the actual spawn, descriptors and framing.
PEER = r"""
import json
import os
import sys

assert sys.argv[1:] == ["--remote-debugging-pipe"]
stream = os.fdopen(3, "rb")
for method, result in [
    ("Target.getTargets", {"targetInfos": [{"type": "page", "url": "https://example.org"}]}),
    ("Target.getTargets", {"targetInfos": [
        {"type": "page", "url": "app://-/index.html?query#hash", "targetId": "main"},
        {"type": "worker", "url": "app://-/index.html", "targetId": "worker"},
    ]}),
    ("Target.attachToTarget", {"sessionId": "session"}),
    ("Runtime.evaluate", {"result": {"value": 42}}),
    ("Page.getResourceTree", {"frameTree": {}}),
]:
    request = json.loads(b"".join(iter(lambda: stream.read(1) or b"\0", b"\0")))
    assert request["method"] == method
    if method == "Target.attachToTarget":
        assert request["params"] == {"targetId": "main", "flatten": True}
    if not method.startswith("Target."):
        assert request["sessionId"] == "session"
    frame = json.dumps({"id": request["id"], "result": result}).encode()
    os.write(4, b'{"method":"event"}\0' + frame[:4])
    os.write(4, frame[4:] + b"\0")
"""


@pytest.fixture()
def bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    app = tmp_path / "Fixture.app"
    root = app / "Contents"
    executable = root / "MacOS" / "fixture"
    executable.parent.mkdir(parents=True)
    (root / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "fixture"}))
    executable.write_text(f"#!{sys.executable}\n{PEER}", encoding="utf-8")
    executable.chmod(0o700)
    monkeypatch.setenv("ACODEX_CODEX_APP_PATH", str(app))
    monkeypatch.setenv("ACODEX_CODEX_APP_CDP_TRANSPORT", "pipe")
    return app


def test_pipe_process(bundle: Path) -> None:
    container = Container()
    _register_http_dependencies(container)
    client = container.resolve(CodexCDPClient)
    assert isinstance(client, PipeCDPClient)
    assert client.launcher.bundle == bundle

    async def exchange() -> None:
        assert await client.evaluate("6 * 7") == 42
        assert await client.resource_tree() == {"frameTree": {}}
        with pytest.raises(CodexCDPError, match="unavailable"):
            await client.resource_tree()
        await client.close()
        with pytest.raises(CodexCDPError, match="closed"):
            await client.resource_tree()

    asyncio.run(exchange())


def test_pipe_launch_validation(bundle: Path) -> None:
    with pytest.raises(CodexCDPError, match="absolute"):
        asyncio.run(PipeLauncher(Path("relative")).open())
    metadata = bundle / "Contents" / "Info.plist"
    metadata.write_bytes(plistlib.dumps({"CFBundleExecutable": "../outside"}))
    with pytest.raises(CodexCDPError, match="Invalid"):
        asyncio.run(PipeLauncher(bundle).open())


def test_pipe_diagnostics(bundle: Path) -> None:
    manager = CodexAppManager(
        system_ops=Mock(list_processes=Mock(return_value=[])), cdp_probe=Mock()
    )
    config = load_config()
    assert config.codex.app_path == str(bundle)
    assert manager.status(config)["cdp_reachable"] is False
    display = Mock()
    CodexPresenter(base=display).status(manager.status(config))
    display.warning.assert_not_called()
    result = CliRunner().invoke(codex_app, ["relaunch"])
    assert result.exit_code == 1
    assert "first use" in result.output
    assert Doctor(codex_manager=manager)._codex_checks(config)[0].status == "pass"
    with pytest.raises(CodexAppError, match="first use"):
        manager.relaunch(config, confirmed=True)


def test_pipe_attachment_failures() -> None:
    page = {"type": "page", "url": "app://-/index.html", "targetId": "main"}

    async def exchange() -> None:
        reader = asyncio.StreamReader()
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        writer.is_closing.return_value = False
        launcher = Mock(open=AsyncMock(return_value=(reader, writer)))
        client = PipeCDPClient(_settings=CodexCDPSettings(), launcher=launcher, launch_timeout=0.1)
        await client.close()
        frames = [
            {"id": 1, "result": {"targetInfos": [page, page]}},
            {"id": 2, "result": {"targetInfos": [page]}},
            {"id": 3, "result": {}},
        ]
        for frame in frames:
            reader.feed_data(f"{json.dumps(frame)}\0".encode())
        for error in ("Multiple", "session ID", "Timed out"):
            with pytest.raises(CodexCDPError, match=error):
                await client.resource_tree()
        launcher.open.assert_awaited_once()
        await client.close()

    asyncio.run(exchange())
