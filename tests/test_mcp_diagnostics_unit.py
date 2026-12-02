"""Managed SDK log filtering is context-local and never hides application logs."""
import asyncio
import logging

import pytest

from agentic.mcp_diagnostics import managed_client_diagnostics

pytestmark = pytest.mark.unit


def test_raw_sdk_messages_and_exception_payloads_are_suppressed_only_in_managed_scope(caplog):
    logger = logging.getLogger("mcp.client.privacy_fixture")
    app_logger = logging.getLogger("agentic.privacy_fixture")
    caplog.set_level(logging.DEBUG)
    before_level = logger.level
    logger.warning("unmanaged-before")
    with managed_client_diagnostics():
        logger.info("private-session-id")
        try:
            raise ValueError("private-response-body")
        except ValueError:
            logger.exception("private-exception")
        app_logger.warning("sanitized-application-error")
        logging.warning("sanitized-root-error")
        logging.getLogger("client").warning("unrelated-client-logger")
    logger.warning("unmanaged-after")
    assert "private" not in caplog.text
    assert "unmanaged-before" in caplog.text and "unmanaged-after" in caplog.text
    assert "sanitized-application-error" in caplog.text and logger.level == before_level
    assert "sanitized-root-error" in caplog.text and "unrelated-client-logger" in caplog.text


def test_nested_scopes_reset_after_exceptions_and_install_filters_once(caplog):
    logger = logging.getLogger("httpcore.privacy_fixture")
    caplog.set_level(logging.DEBUG)
    with managed_client_diagnostics():
        filters = tuple(logger.filters)
        with pytest.raises(RuntimeError), managed_client_diagnostics():
            logger.warning("private-inner")
            raise RuntimeError("context exited")
        assert tuple(logger.filters) == filters
        logger.warning("private-outer")
    logger.warning("public-after-exception")
    assert "private" not in caplog.text and "public-after-exception" in caplog.text


async def test_parallel_unrelated_client_is_not_suppressed_and_child_tasks_inherit_scope(caplog):
    logger = logging.getLogger("httpx")
    caplog.set_level(logging.DEBUG)
    ready, release = asyncio.Event(), asyncio.Event()

    async def managed():
        with managed_client_diagnostics():
            ready.set()
            await release.wait()

            async def child():
                logger.warning("private-child-task")

            await asyncio.create_task(child())
            logger.warning("private-managed-request")

    async def unrelated():
        await ready.wait()
        logger.warning("unrelated-client-still-visible")
        release.set()

    await asyncio.gather(managed(), unrelated())
    assert "private" not in caplog.text
    assert "unrelated-client-still-visible" in caplog.text
