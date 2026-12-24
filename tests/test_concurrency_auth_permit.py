"""A request cancelled between its admission and its credential check gives its auth permit back."""

import asyncio

import pytest

from src.config import settings
from src.mcp_server import auth
from src.services import concurrency


async def _cancelled_after(turns: int) -> int:
    """The auth permits still held once a queued request was cancelled `turns` loop turns after it got one."""
    controller = concurrency.reset_controller(settings.model_copy(update={"mcp_concurrency_mode": "enforce"}))
    held = [await controller.auth() for _ in range(controller.limits["auth"])]

    async def never(*args):
        await asyncio.Event().wait()

    middleware = auth.APIKeyMiddleware(never)
    middleware._authenticate = never
    scope = {"type": "http", "method": "GET", "path": "/mcp/", "query_string": b"", "scheme": "http",
             "headers": [(b"authorization", b"Bearer omcp_x")], "client": ("192.0.2.1", 1), "server": ("h", 80)}
    request = asyncio.create_task(middleware(scope, never, never))
    while controller.authentication.waiting == 0:
        await asyncio.sleep(0)
    held[0].lease.release()
    for _ in range(turns):
        await asyncio.sleep(0)
    request.cancel()
    await asyncio.gather(request, return_exceptions=True)
    for admission in held:
        admission.lease.release()
    return controller.authentication.active


@pytest.fixture(autouse=True)
def _default_controller_after():
    yield
    concurrency.reset_controller()


def test_no_cancellation_keeps_an_auth_permit():
    """Two leaks used up both permits, and every request was then refused until a restart."""
    assert [asyncio.run(_cancelled_after(turns)) for turns in range(12)] == [0] * 12
