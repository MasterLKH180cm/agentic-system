"""Malformed real HTTP MCP responses cannot leak through upstream SDK logs."""
import json
import logging
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentic.mcp_management import MCPContractError, MCPManager, MCPSettings, MCPTarget, MCPTransportError

pytestmark = pytest.mark.integration
PRIVATE_BODY = "PRIVATE_MCP_BODY_82a9c1"
PRIVATE_SESSION = "PRIVATE_MCP_SESSION_7c035b"


@contextmanager
def malformed_http_server(mode):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers.get("content-length", "0"))))
            if mode == "invalid_initialize":
                body = json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": {
                    "protocolVersion": "2025-11-25", "capabilities": {},
                    "serverInfo": {"name": PRIVATE_BODY},
                }}).encode()
            else:
                body = ('{"jsonrpc":"2.0","private":"' + PRIVATE_BODY + '",').encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Mcp-Session-Id", PRIVATE_SESSION)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.send_response(405)
            self.end_headers()

        def do_DELETE(self):
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/mcp"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("mode", ["invalid_initialize", "malformed_json"])
async def test_actual_http_sdk_private_body_and_session_logs_are_suppressed(caplog, mode):
    caplog.set_level(logging.DEBUG)
    with malformed_http_server(mode) as endpoint:
        settings = MCPSettings(targets={"remote": MCPTarget(
            transport="streamable_http", url=endpoint, allowed_tenants=["a"], timeout_seconds=2.0,
        )}, environment="test")
        manager = MCPManager(object(), settings)
        with pytest.raises((MCPTransportError, MCPContractError)) as error:
            await manager.discover("a", {"label": "Fixture", "target_id": "remote"})
        assert PRIVATE_BODY not in str(error.value) and PRIVATE_SESSION not in str(error.value)
    assert PRIVATE_BODY not in caplog.text and PRIVATE_SESSION not in caplog.text
    logging.getLogger("mcp.client.streamable_http").warning("unmanaged diagnostic remains visible")
    assert "unmanaged diagnostic remains visible" in caplog.text


async def test_invalid_stdio_notification_cannot_leak_through_sdk_root_logger(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    script = tmp_path / "invalid_notification.py"
    script.write_text(
        "import json,sys\n"
        "for line in sys.stdin:\n"
        " request=json.loads(line)\n"
        " method=request.get('method')\n"
        " if method=='initialize':\n"
        "  result={'protocolVersion':'2025-11-25','capabilities':{'tools':{}},"
        "'serverInfo':{'name':'privacy-fixture','version':'1'}}\n"
        "  print(json.dumps({'jsonrpc':'2.0','id':request['id'],'result':result}),flush=True)\n"
        "  print(json.dumps({'jsonrpc':'2.0','method':'notifications/progress',"
        f"'params':{{'progressToken':'p','progress':{PRIVATE_BODY!r}}}}}),flush=True)\n"
        " elif method=='tools/list':\n"
        "  print(json.dumps({'jsonrpc':'2.0','id':request['id'],'result':{'tools':[]}}),flush=True)\n"
    )
    settings = MCPSettings(targets={"remote": MCPTarget(
        transport="stdio", command=sys.executable, args=[str(script)], allowed_tenants=["a"],
        timeout_seconds=2.0,
    )}, environment="test")
    manager = MCPManager(object(), settings)
    assert await manager.discover("a", {"label": "Fixture", "target_id": "remote"}) == {"tools": []}
    assert PRIVATE_BODY not in caplog.text
