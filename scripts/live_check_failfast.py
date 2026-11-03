"""Live check of the v0.7.2 fail-fast path with the REAL aiohttp.

Not part of the unit suite (the host test env has no aiohttp): run it with
the HA venv, which carries aiohttp 3.14.x, to confirm that the exception
classification matches what aiohttp actually raises.

    .venv-ha/bin/python scripts/live_check_failfast.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from custom_components.aeronet.client import AeronetClient  # noqa: E402
from custom_components.aeronet.parsers import AeronetError  # noqa: E402


class CountingSession:
    """Counts GETs while delegating to a real aiohttp session."""

    def __init__(self, session):
        self._session = session
        self.calls = 0

    def get(self, url, **kwargs):
        self.calls += 1
        return self._session.get(url, **kwargs)


async def probe(label, url, **client_kwargs):
    async with aiohttp.ClientSession() as session:
        counting = CountingSession(session)
        client = AeronetClient(counting, **client_kwargs)
        started = time.monotonic()
        try:
            await client._get_text(url)
        except AeronetError as err:
            elapsed = time.monotonic() - started
            print(f"{label}: {counting.calls} attempt(s) in {elapsed:.1f}s")
            print(f"  error: {err}")
            return counting.calls, elapsed, str(err)
        raise AssertionError(f"{label}: request unexpectedly succeeded")


async def flaky_server():
    """Local server: 503 on the first request, 200 afterwards."""
    hits = {"n": 0}

    async def handler(_request):
        hits["n"] += 1
        if hits["n"] == 1:
            return web.Response(status=503, text="busy")
        return web.Response(text="AERONET_Site,Date(dd:mm:yyyy)\n")

    app = web.Application()
    app.router.add_get("/", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}/", hits


async def main():
    # 1. Closed port on localhost -> ClientConnectorError (refused).
    calls, _elapsed, message = await probe(
        "refused connection", "http://127.0.0.1:1/",
        max_retries=2, timeout_total=10, timeout_connect=2)
    assert calls == 1, calls
    assert "not retried" in message

    # 2. Documentation-only IP (TEST-NET-1) -> connect phase expires.
    calls, elapsed, message = await probe(
        "connect timeout", "http://192.0.2.1:443/",
        max_retries=2, timeout_total=30, timeout_connect=1)
    assert calls == 1, calls
    assert "not retried" in message
    assert elapsed < 5, elapsed

    # 3. A reachable host answering 503 must still be retried.
    runner, url, hits = await flaky_server()
    try:
        async with aiohttp.ClientSession() as session:
            client = AeronetClient(session, max_retries=1, timeout_total=10,
                                   timeout_connect=2)
            body = await client._get_text(url)
        assert body.startswith("AERONET_Site"), body
        assert hits["n"] == 2, hits
        print(f"503 retry: {hits['n']} request(s), recovered body")
    finally:
        await runner.cleanup()

    print("real aiohttp classification: OK")


if __name__ == "__main__":
    asyncio.run(main())
