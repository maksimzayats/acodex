"""Line-delimited MCP entry point for local clients."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import sys
from collections.abc import Generator
from contextlib import AsyncExitStack, closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from acodex.core.codex_app.cdp import CodexCDPClient
from acodex.http.mcp.codec import JSONRPCCodec
from acodex.http.mcp.constants import JSONRPC_PARSE_ERROR
from acodex.http.mcp.handler import MCPRequestsHandler
from acodex.ioc.http import get_container

MAX_LINE = 16_777_216
PRIVATE_MASK = 0o77
SOCKET_MODE = 0o600


@dataclass(frozen=True, slots=True)
class LineServer:
    """Share the existing MCP request handler across local streams."""

    handler: MCPRequestsHandler
    codec: JSONRPCCodec = field(default_factory=JSONRPCCodec)

    async def dispatch(self, line: bytes) -> bytes:
        """Return one encoded response or no bytes for notifications."""
        try:
            request = self.codec.validate(json.loads(line.decode("utf-8")))
        except ValueError:
            request = self.codec.raw_error(None, code=JSONRPC_PARSE_ERROR, message="Parse error")
        if isinstance(request, dict):
            payload = request
        else:
            response = await self.handler.handle_mcp_jsonrpc_message(request)
            if response is None:
                return b""
            payload = self.codec.response_payload(response)
        return f"{json.dumps(payload)}\n".encode()

    async def stdio(self, reader: BinaryIO, writer: BinaryIO) -> None:
        """Serve the client until EOF, reserving stdout for protocol messages."""
        while line := await asyncio.to_thread(reader.readline, MAX_LINE + 1):
            if len(line) > MAX_LINE:
                raise ValueError("MCP request exceeds the line limit")
            response = await self.dispatch(line)
            if response:
                writer.write(response)
                writer.flush()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Process each connection in order, independently of other clients."""
        with closing(writer):
            try:
                await self._exchange(reader, writer)
            except (ConnectionError, ValueError):
                return

    async def listen(self, path: Path) -> None:
        """Serve a user-private Unix socket until cancellation."""
        with private_socket(path) as listener:
            server = await asyncio.start_unix_server(self.serve, sock=listener, limit=MAX_LINE - 1)
            async with server:
                await server.serve_forever()

    async def _exchange(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while line := await reader.readline():
            response = await self.dispatch(line)
            if response:
                writer.write(response)
                await writer.drain()


@contextmanager
def private_socket(path: Path) -> Generator[socket.socket, None, None]:
    """Bind exclusively and remove only the socket we created.

    Yields:
        The bound stream socket.

    """
    parent = path.parent.stat()
    if path.parent.is_symlink() or parent.st_uid != os.getuid() or parent.st_mode & PRIVATE_MASK:
        raise ValueError("Use a private socket directory owned by the current user")
    # Passing a path to start_unix_server can unlink another server's socket.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.settimeout(0)
        listener.bind(str(path))
        identity = path.lstat()
        try:
            path.chmod(SOCKET_MODE)
            yield listener
        finally:
            if path.exists() and os.path.samestat(identity, path.lstat()):
                path.unlink()


async def run(path: Path | None) -> None:
    """Own the CDP connection for the lifetime of the local server."""
    container = get_container()
    server = LineServer(container.resolve(MCPRequestsHandler))
    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(container.resolve(CodexCDPClient).close)
        if path is None:
            await server.stdio(sys.stdin.buffer, sys.stdout.buffer)
        else:
            await server.listen(path)


def main() -> None:
    """Run a local MCP server without starting an HTTP listener."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--listen-unix", type=Path, help="Share the server on a private Unix socket"
    )
    asyncio.run(run(parser.parse_args().listen_unix))
