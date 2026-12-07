"""Lazy construction of authorized Gemini and OpenAI clients."""

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING

from graphrag.config import load_llm_settings

from .contracts import Provider, ProviderError

if TYPE_CHECKING:
    import httpx

_FACTORY_AUTHORIZATION = object()


@contextmanager
def open_provider(
    *,
    live: bool = False,
    allow_paid: bool = False,
    confirm_gemini_free_tier: bool = False,
    config_path: str | Path | None = None,
    env_file: str | Path | None = None,
    transport: "httpx.BaseTransport | None" = None,
) -> Iterator[Provider]:
    """Open and close the selected provider after explicit authorization."""
    settings = load_llm_settings(
        live=live, allow_paid=allow_paid, confirm_gemini_free_tier=confirm_gemini_free_tier,
        config_path=config_path, env_file=env_file,
    )
    try:
        if settings.provider == "gemini":
            from .gemini import _GeminiProvider

            provider = _GeminiProvider(settings, transport, _authorization=_FACTORY_AUTHORIZATION)
        else:
            # The pinned SDK configures application logging on its first import.
            if "openai" not in sys.modules and os.environ.get("OPENAI_LOG") in {"debug", "info"}:
                raise ProviderError(
                    "configuration",
                    hint="Clear OPENAI_LOG before opening the OpenAI provider.",
                )
            from .openai import _OpenAIProvider

            provider = _OpenAIProvider(settings, transport, _authorization=_FACTORY_AUTHORIZATION)
    except ImportError:
        raise ProviderError("sdk_unavailable") from None
    try:
        yield provider
    finally:
        provider.close()
