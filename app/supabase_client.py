import logging
import time
from contextvars import ContextVar
from functools import lru_cache

import httpx
from supabase import Client, ClientOptions, create_client

from app.config import get_settings

logger = logging.getLogger("audit")

IDEMPOTENT = {"GET", "HEAD", "OPTIONS", "PUT", "DELETE"}
RETRYABLE = (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError, httpx.ConnectTimeout)
BACKOFF = (0.2, 0.5)  # seconds before each retry (so up to 3 attempts)


# Per-request tally of outbound Supabase calls ({"calls": n, "seconds": total}); the request middleware (app/main.py)
# sets it, so a slow endpoint can be explained by "how many round trips, and how long".
CALL_STATS: ContextVar[dict | None] = ContextVar("supabase_call_stats", default=None)


class RetryingTransport(httpx.HTTPTransport):
    """Retries a request whose pooled keep-alive connection the server had already closed ("Server disconnected").

    Only idempotent methods are replayed: a POST (insert, rpc) may have reached the database, so it is never repeated.
    """

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        stats = CALL_STATS.get()
        started = time.perf_counter()
        try:
            return self._send_with_retries(request)
        finally:
            if stats is not None:
                stats["calls"] += 1  # list/dict mutation from worker threads: += on a dict value is fine under the GIL for a tally
                stats["seconds"] += time.perf_counter() - started

    def _send_with_retries(self, request: httpx.Request) -> httpx.Response:
        for attempt, delay in enumerate((*BACKOFF, None)):
            try:
                return super().handle_request(request)
            except RETRYABLE as e:
                if delay is None or request.method not in IDEMPOTENT:
                    raise
                logger.warning("supabase.retry attempt=%s error=%s", attempt + 1, type(e).__name__)
                time.sleep(delay)
        raise AssertionError("unreachable")


def _http_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(
        transport=transport or RetryingTransport(limits=httpx.Limits(max_connections=50, keepalive_expiry=4)),
        timeout=httpx.Timeout(30, connect=10),  # a supplied client bypasses supabase-py's own timeouts
        follow_redirects=True,
    )


def new_publishable_client() -> Client:
    """A throwaway publishable-key client, so a sign-in never leaves a session on a shared client."""
    settings = get_settings()
    if not settings.supabase_publishable_key:
        raise RuntimeError("SUPABASE_PUBLISHABLE_KEY is not configured")
    return create_client(
        settings.supabase_url,
        settings.supabase_publishable_key,
        options=ClientOptions(auto_refresh_token=False, persist_session=False, httpx_client=_http_client()),
    )


@lru_cache
def get_supabase() -> Client:
    settings = get_settings()
    return create_client(
        settings.supabase_url,
        settings.supabase_secret_key,
        options=ClientOptions(auto_refresh_token=False, persist_session=False, httpx_client=_http_client()),
    )
