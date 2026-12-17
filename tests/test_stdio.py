from __future__ import annotations

import asyncio
import io
import json
import os
import signal
import sys
from contextlib import AsyncExitStack, closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from acodex import stdio
from acodex.core.codex_app.bridge import CodexAppBridge
from acodex.http.mcp.handler import MCPRequestsHandler

PING = b'{"jsonrpc":"2.0","id":0,"method":"ping"}\n'
NOTIFY = b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'


def test_stdio_entrypoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    nested = b"[" * 50_000
    path = tmp_path / "input"
    path.write_bytes(
        b"".join((nested, b"0", b"]" * len(nested), b"\n", b"{\n\xff\n[]\n", NOTIFY, PING))
    )
    sink = io.BytesIO()
    monkeypatch.setattr(sys, "argv", ["acodex-stdio"])
    monkeypatch.setattr(sys, "stdout", Mock(buffer=sink))
    with path.open("rb") as source:
        monkeypatch.setattr(sys, "stdin", Mock(buffer=source))
        stdio.main()
    *errors, pong = [json.loads(line) for line in sink.getvalue().splitlines()]
    codes = [entry["error"]["code"] for entry in errors]
    assert codes == [-32700, -32700, -32700, -32600]
    assert pong == {"jsonrpc": "2.0", "id": 0, "result": {}}


def test_stdio_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    path = tmp_path / "messages"
    path.write_bytes(
        b"\n".join(
            json.dumps(dict(msg, jsonrpc="2.0", id=index), ensure_ascii=False).encode()
            for index, msg in enumerate(messages)
        )
    )
    with path.open("rb") as source:
        asyncio.run(server.stdio(source, sink))
    init, catalog, call = [json.loads(line)["result"] for line in sink.getvalue().splitlines()]
    assert "tools" in init["capabilities"]
    assert catalog["tools"] == [{"name": "echo"}]
    assert call["content"][0]["text"] == "ok"
    bridge.call_tool.assert_awaited_once_with("echo", {"value": "سلام"})
    monkeypatch.setattr(stdio, "MAX_LINE", 4)
    with path.open("rb") as source, pytest.raises(ValueError, match="line limit"):
        asyncio.run(server.stdio(source, sink))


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
        enter = asyncio.Server.__aenter__

        async def signal_ready(server: asyncio.Server) -> asyncio.Server:
            ready.set()
            return await enter(server)

        monkeypatch.setattr(asyncio.Server, "__aenter__", signal_ready)
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            task = group.create_task(stdio.run(path))
            await ready.wait()
            assert_exclusive()
            await asyncio.gather(client(path), client(path))
            await interrupt_listener(path, task)

    asyncio.run(check())
    assert not path.exists()


async def interrupt_listener(path: Path, task: asyncio.Task[None]) -> None:
    reader, writer = await asyncio.open_unix_connection(str(path))
    with closing(writer):
        writer.write(PING)
        assert json.loads(await reader.readline())["id"] == 0
        task.cancel()
        assert await asyncio.wait_for(reader.read(), 2) == b""
    await writer.wait_closed()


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


def test_interrupt_with_open_stdin() -> None:
    async def check() -> None:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "from acodex.stdio import main; main()",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        assert proc.stdin
        assert proc.stdout
        with closing(proc.stdin):
            proc.stdin.write(PING)
            assert json.loads(await asyncio.wait_for(proc.stdout.readline(), 10))["id"] == 0
            proc.send_signal(signal.SIGINT)
            await asyncio.wait_for(proc.wait(), 3)

    asyncio.run(check())


def test_pipe_eof() -> None:
    async def check() -> None:
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as source:
            with os.fdopen(write_fd, "wb") as target:
                target.write(PING)
            async with AsyncExitStack() as cleanup:
                lines = [line async for line in stdio.input_lines(source, cleanup)]
                assert lines == [PING]

    asyncio.run(check())


def test_late_accept() -> None:
    clients = stdio.LocalClients(AsyncMock())
    asyncio.run(clients.stop(Mock()))
    writer = Mock()
    clients.accept(Mock(), writer)
    writer.close.assert_called_once()
