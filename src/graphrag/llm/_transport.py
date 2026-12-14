"""HTTP boundaries shared by the official SDK adapters."""

from collections.abc import Iterator
from contextlib import contextmanager
import logging
from threading import Lock, local

import httpx

from .contracts import MAX_REQUEST_BYTES, ProviderError

_LOG_ORIGINS = (
    "google_genai._api_client", "google_genai._common", "google_genai._transformers",
    "google_genai.models", "google_genai.types", "google.genai",
    "openai._base_client", "openai._client", "openai._response", "openai._legacy_response",
    "openai.resources.responses.responses", "httpx", "httpx2",
    "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy",
    "httpcore2.connection", "httpcore2.http11", "httpcore2.http2", "httpcore2.proxy",
)


_sdk_log_state = local()
_sdk_log_lock = Lock()
_sdk_log_users = 0


def _allow_sdk_log(_record: logging.LogRecord) -> bool:
    return not getattr(_sdk_log_state, "quiet", False)


@contextmanager
def quiet_sdk_logs() -> Iterator[None]:
    """Suppress provider diagnostics on the calling thread before handler dispatch."""
    global _sdk_log_users
    previously_quiet = getattr(_sdk_log_state, "quiet", False)
    # Keep one filter installed until all overlapping scopes have exited.
    with _sdk_log_lock:
        if _sdk_log_users == 0:
            for name in _LOG_ORIGINS:
                logging.getLogger(name).addFilter(_allow_sdk_log)
        _sdk_log_users += 1
    _sdk_log_state.quiet = True
    try:
        yield
    finally:
        _sdk_log_state.quiet = previously_quiet
        with _sdk_log_lock:
            _sdk_log_users -= 1
            if _sdk_log_users == 0:
                for name in _LOG_ORIGINS:
                    logging.getLogger(name).removeFilter(_allow_sdk_log)


def provider_http_client(
    host: str, path: str, transport: httpx.BaseTransport | None
) -> httpx.Client:
    def validate_request(request: httpx.Request) -> None:
        url = request.url
        if (
            request.method != "POST" or url.scheme != "https" or url.host != host
            or url.port is not None or url.path != path or url.query or url.userinfo
        ):
            raise ProviderError("endpoint")
        if len(request.content) > MAX_REQUEST_BYTES:
            raise ProviderError("request_limit")
        request.headers.pop("OpenAI-Organization", None)
        request.headers.pop("OpenAI-Project", None)

    return httpx.Client(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        event_hooks={"request": [validate_request]},
    )


def transport_category(error: Exception) -> str | None:
    """Recover a local request guard or timeout through SDK exception wrapping."""
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, ProviderError):
            return current.category
        if isinstance(current, (httpx.TimeoutException, TimeoutError)):
            return "timeout"
        if isinstance(current, httpx.TransportError):
            return "transport"
        current = current.__cause__
    return None
