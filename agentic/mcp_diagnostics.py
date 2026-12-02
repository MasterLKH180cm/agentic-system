"""Keep raw SDK/client diagnostics out of managed MCP operation logs.

The SDK logs remote session identifiers, malformed bodies and validation inputs
before application exception sanitization. A context-local filter suppresses
those records while leaving unrelated clients and inbound MCP services alone.
Application loggers retain their existing sanitized operational diagnostics.
"""
import logging
import os
import sys
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from importlib import import_module
from typing import Iterator

_MANAGED = ContextVar("agentic_managed_mcp_diagnostics", default=False)
_INSTALL_LOCK = threading.Lock()
_PREFIXES = ("mcp", "httpx", "httpcore")
_SDK_ROOTS: tuple[str, ...] = ()


class _ManagedClientFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not _MANAGED.get():
            return True
        if any(record.name == prefix or record.name.startswith(prefix + ".") for prefix in _PREFIXES):
            return False
        # The SDK shared session also calls logging.warning/exception directly,
        # and one client module uses the generic "client" logger. Restrict those
        # filters to SDK source paths so application/root diagnostics survive.
        return not record.pathname.startswith(_SDK_ROOTS)


_FILTER = _ManagedClientFilter()


def _install_filters() -> None:
    global _SDK_ROOTS
    # HTTPX otherwise imports its transport module lazily when building the
    # client. Load the known protocol loggers before taking the registry snapshot.
    # This imports code only; it creates no connection and reads no credentials.
    import_module("httpcore")
    with _INSTALL_LOCK:
        package = sys.modules.get("mcp")
        _SDK_ROOTS = tuple(os.path.abspath(path) + os.sep for path in getattr(package, "__path__", ()))
        logging.getLogger().addFilter(_FILTER)
        logging.getLogger("client").addFilter(_FILTER)
        for prefix in _PREFIXES:
            logging.getLogger(prefix).addFilter(_FILTER)
        for name, logger in list(logging.Logger.manager.loggerDict.items()):
            if isinstance(logger, logging.Logger) and any(name.startswith(prefix + ".") for prefix in _PREFIXES):
                logger.addFilter(_FILTER)


@contextmanager
def managed_client_diagnostics() -> Iterator[None]:
    """Enter after importing the SDK, covering session creation through cleanup.

    Filters are idempotent and remain installed, but are inactive outside this
    ContextVar scope. Async tasks inherit their originating operation's context;
    overlapping requests cannot change one another's logging levels or policy.
    """
    _install_filters()
    token = _MANAGED.set(True)
    try:
        yield
    finally:
        _MANAGED.reset(token)
