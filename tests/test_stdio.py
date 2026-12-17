from __future__ import annotations

import asyncio
import io
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from acodex import stdio
from acodex.core.codex_app.bridge import CodexAppBridge
from acodex.http.mcp.handler import MCPRequestsHandler

PING = b'{"jsonrpc":"2.0","id":0,"method":"ping"}\n'
NOTIFY = b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'


def test_stdio_entrypoint(monkeypatch: pytest.MonkeyPatch) -> None:
    source = io.BytesIO(b"".join((b"{\n\xff\n[]\n", NOTIFY, PING)))
    sink = io.BytesIO()
    monkeypatch.setattr(sys, "argv", ["acodex-stdio"])
    monkeypatch.setattr(sys, "stdin", Mock(buffer=source))
    monkeypatch.setattr(sys, "stdout", Mock(buffer=sink))
    stdio.main()
    *errors, pong = [json.loads(line) for line in sink.getvalue().splitlines()]
    assert [entry["error"]["code"] for entry in errors] == [-32700, -32700, -32600]
    assert pong == {"jsonrpc": "2.0", "id": 0, "result": {}}


def test_stdio_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = AsyncMock(spec=CodexAppBridge)
    bridge.list_tools.return_value = [{"name": "echo"}]
    bridge.call_tool.return_value = {
        "success": True,
        "contentItems": [{"type": "inputText", "text": "ok"}],
    }
    server = stdio.LineServer(MCPRequestsHandler(_codex_app_bridge=bridge))
    sink = io.BytesIO()
    messages: list[dict[str, object]] = [
        {"method": "initialize", "params": {}},
        {"method": "tools/list"},
        {"method": "tools/call", "params": {"name": "echo", "arguments": {"value": "سلام"}}},
    ]
    source = io.BytesIO(
        b"\n".join(
            json.dumps(dict(msg, jsonrpc="2.0", id=index), ensure_ascii=False).encode()
            for index, msg in enumerate(messages)
        )
    )
    asyncio.run(server.stdio(source, sink))
    init, catalog, call = [json.loads(line)["result"] for line in sink.getvalue().splitlines()]
    assert "tools" in init["capabilities"]
    assert catalog["tools"] == [{"name": "echo"}]
    assert call["content"][0]["text"] == "ok"
    bridge.call_tool.assert_awaited_once_with("echo", {"value": "سلام"})
    monkeypatch.setattr(stdio, "MAX_LINE", 4)
    with pytest.raises(ValueError, match="line limit"):
        asyncio.run(server.stdio(io.BytesIO(PING), sink))


def test_unix_socket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    path = Path("test.sock")
    tmp_path.chmod(0o700)

    def assert_exclusive() -> None:
        assert path.stat().st_mode & 0o777 == 0o600
        with (
            pytest.raises(OSError, match=r"(?i)address already in use"),
            stdio.private_socket(path),
        ):
            pytest.fail("overwrote a live socket")

    async def check() -> None:
        ready = asyncio.Event()
        serve = asyncio.Server.serve_forever

        async def signal_ready(server: asyncio.Server) -> None:
            ready.set()
            await serve(server)

        monkeypatch.setattr(asyncio.Server, "serve_forever", signal_ready)
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            task = group.create_task(stdio.run(path))
            await ready.wait()
            assert_exclusive()
            await asyncio.gather(client(path), client(path))
            task.cancel()

    asyncio.run(check())
    assert not path.exists()


async def client(path: Path) -> None:
    reader, writer = await asyncio.open_unix_connection(str(path))
    writer.writelines([NOTIFY, PING])
    await writer.drain()
    assert json.loads(await reader.readline())["id"] == 0
    writer.close()
    await writer.wait_closed()


def test_refuse_unsafe_directory_and_preserve_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    path = Path("private.sock")
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError, match="private"), stdio.private_socket(path):
        pytest.fail("accepted public directory")
    tmp_path.chmod(0o700)
    with stdio.private_socket(path):
        assert path.is_socket()
    assert not path.exists()
    with stdio.private_socket(path):
        path.unlink()
        path.write_text("replacement", encoding="utf-8")
    assert path.read_text(encoding="utf-8") == "replacement"


def test_broken_client() -> None:
    server = stdio.LineServer(Mock())
    reader = AsyncMock()
    reader.readline.side_effect = ConnectionResetError
    writer = Mock()
    asyncio.run(server.serve(reader, writer))
    writer.close.assert_called_once()
