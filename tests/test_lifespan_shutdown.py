"""Composite lifespan shutdown must not reference an undefined task.

fix-lifespan-undefined-task: the retired coverage-refresh ``task`` is gone;
``finally: if task is not None`` raised NameError on every shutdown.
"""
from __future__ import annotations

import asyncio

from fd_open_data_mcp import server


class _DummyAsgi:
    async def __call__(self, scope, receive, send):
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return


def test_composite_lifespan_shutdown_has_no_name_error(monkeypatch):
    monkeypatch.setattr(server, "_panel_app", lambda: _DummyAsgi())
    monkeypatch.setattr(server.mcp, "http_app", lambda *a, **k: _DummyAsgi())

    app = server._http_asgi()

    messages = iter([
        {"type": "lifespan.startup"},
        {"type": "lifespan.shutdown"},
    ])
    sent: list[dict] = []

    async def receive():
        return next(messages)

    async def send(message):
        sent.append(message)

    asyncio.run(app({"type": "lifespan", "asgi": {"version": "3.0"}},
                    receive, send))

    assert {"type": "lifespan.startup.complete"} in sent
    assert {"type": "lifespan.shutdown.complete"} in sent
