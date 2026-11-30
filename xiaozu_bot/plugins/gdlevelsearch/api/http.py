"""Compatibility re-export of :mod:`xiaozu_bot.utils.http_client`.

The implementation used to live here. Keeping it inside the plugin package
meant that ``from ...api.http import async_request`` (as the ai plugin does)
executed ``gdlevelsearch/__init__.py`` and dragged in data loading, the
updater and APScheduler. The module is now plugin-agnostic; this shim keeps
the existing import paths working.
"""

from __future__ import annotations

import asyncio  # noqa: F401  # tests patch http.asyncio.sleep to skip real backoff
import time  # noqa: F401  # tests patch http.time.sleep to skip real backoff

from xiaozu_bot.utils.http_client import (
    DEFAULT_POLICY,
    GDDL_RETRY_POLICY,
    RemoteServiceError,
    RequestSession,
    RetryPolicy,
    ServiceUnavailable,
    async_request,
    close_async_clients,
    close_sync_client,
    request,
)

__all__ = [
    "DEFAULT_POLICY",
    "GDDL_RETRY_POLICY",
    "RemoteServiceError",
    "RequestSession",
    "RetryPolicy",
    "ServiceUnavailable",
    "async_request",
    "close_async_clients",
    "close_sync_client",
    "request",
]
