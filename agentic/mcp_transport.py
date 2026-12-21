"""Bound MCP wire intake before SDK parsing or schema validation.

The protocol session remains the official SDK. Only process framing and HTTP
byte streams are bounded here; no user-supplied shell, endpoint or redirects.
"""
import asyncio
from contextlib import asynccontextmanager, suppress
import os
import signal

import anyio
import httpx


MAX_WIRE_BYTES = 262144


class MCPWireError(ValueError):
    """A bounded, public diagnostic without the rejected remote body."""


class BoundedResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream):
        self.stream = stream

    async def __aiter__(self):
        size = 0
        async for chunk in self.stream:
            size += len(chunk)
            if size > MAX_WIRE_BYTES:
                raise MCPWireError("MCP HTTP response exceeds the wire limit")
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


class BoundedHTTPTransport(httpx.AsyncBaseTransport):
    def __init__(self, endpoint: str):
        self.endpoint = httpx.URL(endpoint)
        self.transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url != self.endpoint:
            raise MCPWireError("MCP requests must use the exact approved endpoint")
        response = await self.transport.handle_async_request(request)
        if (300 <= response.status_code < 400
                or response.headers.get("content-encoding", "identity").lower() != "identity"):
            await response.aclose()
            raise MCPWireError("MCP redirects and compressed responses are not permitted")
        length = response.headers.get("content-length")
        if length is not None:
            try:
                if not 0 <= int(length) <= MAX_WIRE_BYTES:
                    raise ValueError()
            except ValueError:
                await response.aclose()
                raise MCPWireError("MCP HTTP content length exceeds limits") from None
        return httpx.Response(response.status_code, headers=response.headers,
                              stream=BoundedResponseStream(response.stream), extensions=response.extensions)

    async def aclose(self):
        await self.transport.aclose()


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    def terminate(*, force=False):
        with suppress(ProcessLookupError):
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
            elif process.returncode is None:
                process.kill() if force else process.terminate()

    # A terminated main process may leave a child holding the pipe; terminate
    # the process group even after the main process has exited.
    terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=2)
    except TimeoutError:
        terminate(force=True)
        await asyncio.wait_for(process.wait(), timeout=2)
    finally:
        if os.name == "posix":
            terminate(force=True)


async def _read_messages(incoming_send, process, types, SessionMessage):
    async with incoming_send:
        while True:
            try:
                line = await process.stdout.readline()
            except ValueError:
                raise MCPWireError("MCP stdio frame exceeds the wire limit") from None
            if not line:
                break
            if len(line) > MAX_WIRE_BYTES or not line.endswith(b"\n"):
                raise MCPWireError("MCP stdio frame is oversized or incomplete")
            if not line.strip():
                continue
            try:
                message = types.JSONRPCMessage.model_validate_json(line)
            except ValueError:
                raise MCPWireError("MCP server sent an invalid protocol frame") from None
            await incoming_send.send(SessionMessage(message))


@asynccontextmanager
async def bounded_stdio(target, env: dict[str, str]):
    from mcp import types
    from mcp.shared.message import SessionMessage

    # A small operational environment; application/provider credentials are
    # injected only by the target's reviewed explicit mapping.
    inherited = {key: value for key in ("PATH", "HOME", "LANG", "LC_ALL", "SYSTEMROOT", "COMSPEC",
                                        "PATHEXT", "USERPROFILE", "TEMP", "TMP", "USER", "LOGNAME")
                 if (value := os.getenv(key)) is not None and not value.startswith("()")}
    process = await asyncio.create_subprocess_exec(
        target.command, *target.args, cwd=target.cwd, env={**inherited, **env},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=MAX_WIRE_BYTES, start_new_session=os.name == "posix",
    )
    incoming_send, incoming_receive = anyio.create_memory_object_stream(0)
    outgoing_send, outgoing_receive = anyio.create_memory_object_stream(0)

    async def write_messages():
        async with outgoing_receive:
            async for message in outgoing_receive:
                data = message.message.model_dump_json(by_alias=True, exclude_none=True).encode() + b"\n"
                if len(data) > MAX_WIRE_BYTES:
                    raise MCPWireError("MCP outgoing protocol frame exceeds limits")
                process.stdin.write(data)
                await process.stdin.drain()

    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(_read_messages, incoming_send, process, types, SessionMessage)
            tasks.start_soon(write_messages)
            try:
                yield incoming_receive, outgoing_send
            finally:
                tasks.cancel_scope.cancel()
    finally:
        # Cleanup must survive the SDK/operation cancellation scope. It is
        # still bounded and cannot leave a child alive after the slot releases.
        with anyio.CancelScope(shield=True):
            await incoming_receive.aclose()
            await outgoing_send.aclose()
            process.stdin.close()
            await _stop_process(process)
