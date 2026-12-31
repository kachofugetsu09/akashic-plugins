"""Exercise the registered WebSocket endpoints with synthetic upstream failures."""

import asyncio
import gc
from weakref import WeakSet
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import pytest
from fastapi import FastAPI
from starlette.websockets import WebSocketState

from plugins.computer import dashboard


async def run_stream(channel: str, scenario: str) -> tuple[int | str | None, int]:
    app = FastAPI()
    context = Mock()
    context.workload_url.return_value = "http://computer.invalid"
    context.require.return_value.config.lan_address = "192.0.2.1"
    socket = AsyncMock(client_state=WebSocketState.CONNECTED)
    view = Mock(socket=socket, mode="websockets" if channel == "stream" else "webrtc",
                switched=False, close=AsyncMock())
    started = asyncio.Event()
    count = 4 if channel == "stream" else 3
    workers: WeakSet[asyncio.Task[Any]] = WeakSet()
    active = 0
    finished = 0

    async def worker(role: str) -> None:
        nonlocal active, finished
        task = asyncio.current_task()
        assert task
        workers.add(task)
        active += 1
        if active == count:
            started.set()
        try:
            if scenario == "simultaneous" or (scenario == "mixed" and role == "input"):
                raise httpx.ReadError(role)
            if scenario == "cleanup" and role == "up":
                return
            await asyncio.Future()
        except asyncio.CancelledError:
            await asyncio.sleep(0)
            raise RuntimeError("cleanup") from None
        finally:
            finished += 1

    view.watch_input = lambda *_: worker("input")
    view.renew_while_used = lambda: worker("renew")
    prefix = "_display" if channel == "stream" else "_signal"
    with (
        patch.object(dashboard, "StreamAccess", return_value=AsyncMock()),
        patch.object(dashboard, "_View", return_value=view),
        patch.object(dashboard, "connect", return_value=MagicMock()),
        patch.object(dashboard, prefix + "_up", lambda *_: worker("up")),
        patch.object(dashboard, prefix + "_down", lambda *_: worker("down")),
        dashboard.register(app, context),
    ):
        endpoint = next(getattr(route, "endpoint") for route in app.routes
                        if getattr(route, "path", "").endswith("/" + channel))
        serving = asyncio.create_task(endpoint(socket))
        await asyncio.wait_for(started.wait(), 2)
        if scenario == "parent":
            serving.cancel()
        outcome = None
        try:
            await serving
            if socket.close.await_args:
                outcome = socket.close.await_args.kwargs["code"]
        except asyncio.CancelledError:
            outcome = "cancelled"
        except RuntimeError as error:
            outcome = str(error)
        completed = finished
        # Keep a broken implementation from leaking workers into the next test.
        leftovers = [task for task in workers if not task.done()]
        for task in leftovers:
            task.cancel()
        await asyncio.gather(*leftovers, return_exceptions=True)
        view.close.assert_awaited_once()
        return outcome, completed


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["stream", "signaling"])
@pytest.mark.parametrize(("scenario", "expected"), [
    ("simultaneous", 1013), ("mixed", 1013), ("cleanup", "cleanup"), ("parent", "cancelled"),
])
async def test_stream_drains_all_workers(channel: str, scenario: str, expected: int | str) -> None:
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    missed: list[str] = []

    def capture(loop: asyncio.AbstractEventLoop, event: dict[str, Any]) -> None:
        if event.get("message") == "Task exception was never retrieved":
            missed.append(type(event["exception"]).__name__)
        else:
            loop.default_exception_handler(event)

    loop.set_exception_handler(capture)
    try:
        outcome, completed = await run_stream(channel, scenario)
        await asyncio.sleep(0)
        gc.collect()
    finally:
        loop.set_exception_handler(previous)
    print(channel, scenario, "unretrieved", len(missed), "completed", completed, "outcome", outcome)
    assert missed == []
    assert completed == (4 if channel == "stream" else 3)
    assert outcome == expected
