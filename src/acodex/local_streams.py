"""Own accepted Unix streams until their handler finishes or the listener stops."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Coroutine[Any, Any, None]]


Connections = dict[asyncio.Task[None], asyncio.StreamWriter]


@dataclass(slots=True)
class LocalClients:
    """Track connections synchronously, including handlers that have not run yet."""

    handler: Handler
    active: Connections = field(default_factory=Connections, init=False)
    stopping: bool = False

    def accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Reject late accepts once the listener starts shutting down."""
        if self.stopping:
            writer.close()
            return
        task = asyncio.create_task(self.handler(reader, writer))
        self.active[task] = writer
        task.add_done_callback(self.active.pop)

    async def run(self, server: asyncio.Server, until: Awaitable[object]) -> None:
        """Close clients before Server.__aexit__ waits for their transports."""
        async with server, AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self.stop, server)
            await until

    async def stop(self, server: asyncio.Server) -> None:
        """Stop accepts and release even blocked clients before waiting for closure."""
        self.stopping = True
        server.close()
        for task, writer in self.active.items():
            writer.transport.abort()
            task.cancel()
        await asyncio.gather(*self.active, return_exceptions=True)
