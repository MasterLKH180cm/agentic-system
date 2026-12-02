"""Intake limits apply before SDK JSON/schema parsing and always clean resources."""
import asyncio
import os
import sys
import time

import httpx
import pytest

from agentic.mcp_management import MCPContractError, MCPManager, MCPSettings, MCPTarget
from agentic.mcp_transport import BoundedHTTPTransport, MAX_WIRE_BYTES, MCPWireError
from agentic.store import Store

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("newline", [True, False])
async def test_oversized_stdio_frame_is_rejected_and_process_is_reaped(tmp_path, newline):
    pid_file = tmp_path / "pid"
    script = tmp_path / "raw_mcp.py"
    suffix = b"\n" if newline else b""
    script.write_text(
        "import os,sys,time\n"
        "from pathlib import Path\n"
        f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        f"sys.stdout.buffer.write(b'x' * {MAX_WIRE_BYTES + 1024} + {suffix!r})\n"
        "sys.stdout.buffer.flush()\n"
        "time.sleep(30)\n"
    )
    target = MCPTarget(transport="stdio", command=sys.executable, args=[str(script)],
                       allowed_tenants=["a"], timeout_seconds=3.0)
    manager = MCPManager(Store(str(tmp_path / "db")), MCPSettings({"raw": target}, "test"))
    start = time.monotonic()
    with pytest.raises(MCPContractError, match="wire limit"):
        await manager.discover("a", {"label": "Raw fixture", "target_id": "raw"})
    assert time.monotonic() - start < 5
    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


class CountingStream(httpx.AsyncByteStream):
    def __init__(self):
        self.chunks = 0
        self.closed = False

    async def __aiter__(self):
        for _ in range(1000):
            self.chunks += 1
            yield b"x" * 8192

    async def aclose(self):
        self.closed = True


async def test_chunked_http_stream_stops_before_unbounded_buffering():
    stream = CountingStream()

    async def handler(request):
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=stream)

    transport = BoundedHTTPTransport("https://approved.example/mcp")
    await transport.transport.aclose()
    transport.transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(MCPWireError, match="wire limit"):
            await client.post("https://approved.example/mcp", json={})
    assert stream.closed
    assert stream.chunks == MAX_WIRE_BYTES // 8192 + 1


@pytest.mark.parametrize("status,headers", [
    (302, {"location": "https://approved.example/other"}),
    (200, {"content-encoding": "gzip"}),
    (200, {"content-length": str(MAX_WIRE_BYTES + 1)}),
    (200, {"content-length": "invalid"}),
])
async def test_redirect_compression_and_large_declared_body_rejected_without_read(status, headers):
    stream = CountingStream()

    async def handler(request):
        return httpx.Response(status, headers=headers, stream=stream)

    transport = BoundedHTTPTransport("https://approved.example/mcp")
    await transport.transport.aclose()
    transport.transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        with pytest.raises(MCPWireError):
            await client.get("https://approved.example/mcp")
    assert stream.closed and stream.chunks == 0


async def test_protocol_cannot_retarget_http_endpoint():
    transport = BoundedHTTPTransport("https://approved.example/mcp")
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(MCPWireError, match="exact approved"):
            await client.get("https://unapproved.example/mcp")


async def test_connection_admission_is_bounded_and_releases_after_cancellation(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from agentic.mcp_management import MCPTransportError

    target = MCPTarget(transport="stdio", command=sys.executable, args=["-m", "approved"],
                       allowed_tenants=["a"])
    manager = MCPManager(Store(str(tmp_path / "state")), MCPSettings({"fixture": target}, "test"))
    active, ready = 0, asyncio.Event()

    @asynccontextmanager
    async def held_session(value):
        nonlocal active
        active += 1
        if active == 8:
            ready.set()
        try:
            yield object()
        finally:
            active -= 1

    monkeypatch.setattr(manager, "_open_session", held_session)

    async def occupy():
        async with manager._session(target):
            await asyncio.Event().wait()

    tasks = [asyncio.create_task(occupy()) for _ in range(8)]
    await asyncio.wait_for(ready.wait(), timeout=2)
    with pytest.raises(MCPTransportError) as error:
        async with manager._session(target):
            pytest.fail("Ninth session acquired capacity")
    assert error.value.status_code == 503
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert active == 0
    async with manager._session(target):
        assert active == 1
