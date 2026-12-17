"""Private Chromium debugging transport for a server-launched macOS app."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import plistlib
import socket
import threading
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from acodex.core.codex_app.cdp.client import CodexCDPClient
from acodex.core.codex_app.cdp.errors import CodexCDPError

MAX_FRAME = 134_217_728
PIPE_INPUT = 3
PIPE_OUTPUT = 4
RENDERER_URL = "app://-/index.html"


@dataclass(frozen=True, slots=True)
class PipeLauncher:
    """Give the app the two descriptors expected by Chromium."""

    bundle: Path

    async def open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Transfer ownership of the local socket to the event loop."""
        executable = self._executable()
        parent, child = socket.socketpair()
        with child, ExitStack() as cleanup:
            cleanup.callback(parent.close)
            pid = self._launch(executable, child)
            threading.Thread(target=os.waitpid, args=(pid, 0), daemon=True).start()
            streams = await asyncio.open_connection(sock=parent, limit=MAX_FRAME)
            cleanup.pop_all()
            return streams

    def _executable(self) -> str:
        if platform.system() != "Darwin" or not self.bundle.is_absolute():
            raise CodexCDPError("Pipe mode requires an absolute macOS application path")
        bundle_root = self.bundle / "Contents"
        with (bundle_root / "Info.plist").open("rb") as metadata:
            name = plistlib.load(metadata).get("CFBundleExecutable")
        if not isinstance(name, str) or not name or Path(name).name != name or name == "..":
            raise CodexCDPError("Invalid app bundle executable")
        return str(bundle_root / "MacOS" / name)

    def _launch(self, executable: str, child: socket.socket) -> int:
        return os.posix_spawn(
            executable,
            [executable, "--remote-debugging-pipe"],
            dict(os.environ),
            file_actions=[
                (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
                (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0),
                (os.POSIX_SPAWN_DUP2, child.fileno(), PIPE_INPUT),
                (os.POSIX_SPAWN_DUP2, child.fileno(), PIPE_OUTPUT),
            ],
        )


@dataclass(kw_only=True, slots=True)
class PipeCDPClient(CodexCDPClient):
    """Serialize NUL-delimited commands on a single flattened renderer session."""

    launcher: PipeLauncher
    launch_timeout: float
    _reader: asyncio.StreamReader | None = field(default=None, init=False)
    _writer: asyncio.StreamWriter | None = field(default=None, init=False)
    _session: str | None = field(default=None, init=False)

    async def close(self) -> None:
        """Release the pipe without sending a quit command to the app."""
        async with self._connect_lock:
            if self._writer is not None:
                self._writer.close()
                await self._writer.wait_closed()

    async def command(
        self,
        method: str,
        command_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Attach lazily and never replay a failed request."""
        async with self._connect_lock:
            try:
                return await self._request(method, command_params)
            except TimeoutError as exc:
                raise CodexCDPError("Timed out waiting for the Codex pipe") from exc
            except (OSError, EOFError, asyncio.LimitOverrunError) as exc:
                raise CodexCDPError(
                    "Codex pipe unavailable. Check the app and restart acodex."
                ) from exc

    async def _request(self, method: str, command_params: dict[str, Any] | None) -> dict[str, Any]:
        if self._session is None:
            async with asyncio.timeout(self.launch_timeout):
                self._session = await self._attach()
        async with asyncio.timeout(self._settings.request_timeout):
            return await self._exchange(method, command_params)

    async def _attach(self) -> str:
        if self._writer is None:
            reader, writer = await self.launcher.open()
            self._reader = reader
            self._writer = writer
        target = await self._target()
        response = await self._exchange(
            "Target.attachToTarget", {"targetId": target, "flatten": True}
        )
        session = response.get("sessionId")
        if not isinstance(session, str) or not session:
            raise CodexCDPError("Missing renderer session ID")
        return session

    async def _target(self) -> str:
        while True:
            response = await self._exchange("Target.getTargets", {})
            pages = [
                page["targetId"]
                for page in response.get("targetInfos", [])
                if page.get("type") == "page"
                and page.get("url", "").split("?")[0].split("#")[0] == RENDERER_URL
            ]
            if len(pages) > 1:
                raise CodexCDPError("Multiple Codex renderers found")
            if pages:
                return str(pages[0])
            await asyncio.sleep(0.1)

    async def _exchange(self, method: str, command_params: dict[str, Any] | None) -> dict[str, Any]:
        if self._writer is None or self._reader is None or self._writer.is_closing():
            raise CodexCDPError("Codex pipe is closed")
        self._next_id += 1
        payload: dict[str, Any] = {
            "id": self._next_id,
            "method": method,
            "params": command_params or {},
        }
        if self._session:
            payload["sessionId"] = self._session
        self._writer.write(f"{json.dumps(payload)}\0".encode())
        await self._writer.drain()
        while True:
            frame = await self._reader.readuntil(b"\0")
            response = json.loads(frame[:-1])
            if response.get("id") == self._next_id:
                return self._response_result(method, response)
