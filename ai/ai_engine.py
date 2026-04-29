"""Anthropic API wrapper for PawPal+.

Responsibilities:
    - Single entry point: call_llm(system, user, mock_fn=None) -> LLMResponse
    - MOCK_MODE bypass: returns canned, schedule-aware responses (no API key needed).
                       This is what makes the app gradable without setup.
    - In-memory cache: identical (system, user) pairs return the cached response.
                       Critical for Streamlit — reruns don't re-bill the API.
    - Logging: every call records latency, token counts, cache/mock status.
    - Error handling: any API failure falls back to mock mode rather than crashing.

The mock_fn callback lets the caller (agent.py) generate a context-aware mock
response from the schedule. This keeps mocks realistic enough to exercise the
full pipeline (RAG -> agent -> evaluator) end-to-end.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

# python-dotenv is optional; we tolerate its absence.
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# anthropic is optional at import time so MOCK_MODE works without it installed.
try:
    import anthropic
    _ANTHROPIC_AVAILABLE = True
except Exception:
    _ANTHROPIC_AVAILABLE = False


# ── Logging setup ─────────────────────────────────────────────────────

logger = logging.getLogger("pawpal.ai")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(
        "[%(asctime)s] [pawpal.ai] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    ))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


# ── Config ────────────────────────────────────────────────────────────

DEFAULT_MODEL = "claude-haiku-4-5-20251001"
DEFAULT_MAX_TOKENS = 1024
DEFAULT_TEMPERATURE = 0.3  # low temp -> more reliable structured output


def is_mock_mode() -> bool:
    """True when the engine should return mock responses instead of calling the API."""
    return os.getenv("MOCK_MODE", "0") == "1"


def has_api_key() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY"))


# ── Response container ────────────────────────────────────────────────

@dataclass
class LLMResponse:
    """Wraps an LLM call's text plus diagnostic metadata."""
    text: str
    latency_ms: float
    input_tokens: int = 0
    output_tokens: int = 0
    from_cache: bool = False
    from_mock: bool = False
    model: str = DEFAULT_MODEL
    error: Optional[str] = None


# ── Cache ─────────────────────────────────────────────────────────────
# In-memory only. Keyed by hash of (system + user + model). Process-lifetime
# scope is the right scope for Streamlit's rerun-on-interaction model: a single
# user session won't re-bill for the same prompt, but a fresh launch starts clean.

_CACHE: dict[str, LLMResponse] = {}


def _hash_prompt(system: str, user: str, model: str) -> str:
    h = hashlib.sha256()
    h.update(model.encode())
    h.update(b"\x00")
    h.update(system.encode())
    h.update(b"\x00")
    h.update(user.encode())
    return h.hexdigest()[:16]


def clear_cache() -> None:
    """Drop all cached LLM responses. Useful for tests and the eval harness."""
    _CACHE.clear()


# ── Main call ─────────────────────────────────────────────────────────

def call_llm(
    system: str,
    user: str,
    mock_fn: Optional[Callable[[str, str], str]] = None,
    model: str = DEFAULT_MODEL,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    temperature: float = DEFAULT_TEMPERATURE,
) -> LLMResponse:
    """Call the LLM (or its mock) and return the structured response.

    Decision order:
        1. If the (system, user) pair is cached, return the cached response.
        2. If MOCK_MODE=1, OR no API key, OR the SDK isn't installed -> use mock_fn.
        3. Otherwise call the Anthropic API. On any error, fall back to mock_fn.

    Args:
        system: The system prompt (persona + format rules).
        user:   The user-side message (few-shot + actual input).
        mock_fn: Optional callable (system, user) -> str that produces a mock
                 response. If None and a mock is needed, returns a generic stub.
        model:  Model id. Defaults to claude-haiku-4-5 (fast, cheap).
        max_tokens / temperature: standard generation params.

    Returns:
        LLMResponse with the text plus diagnostics. Never raises.
    """
    cache_key = _hash_prompt(system, user, model)
    if cache_key in _CACHE:
        cached = _CACHE[cache_key]
        # Return a copy with from_cache=True so the caller sees the cache hit
        # but we don't mutate the stored response.
        logger.info("LLM cache hit (key=%s)", cache_key)
        return LLMResponse(
            text=cached.text,
            latency_ms=0.0,
            input_tokens=cached.input_tokens,
            output_tokens=cached.output_tokens,
            from_cache=True,
            from_mock=cached.from_mock,
            model=cached.model,
        )

    use_mock = is_mock_mode() or not has_api_key() or not _ANTHROPIC_AVAILABLE
    if use_mock:
        reason = (
            "MOCK_MODE=1" if is_mock_mode()
            else "no ANTHROPIC_API_KEY" if not has_api_key()
            else "anthropic SDK unavailable"
        )
        logger.info("Using mock LLM (%s, key=%s)", reason, cache_key)
        return _make_mock_response(system, user, mock_fn, cache_key, model)

    # Real API path
    start = time.perf_counter()
    try:
        client = anthropic.Anthropic()
        result = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        elapsed_ms = (time.perf_counter() - start) * 1000
        text = "".join(block.text for block in result.content if hasattr(block, "text"))
        response = LLMResponse(
            text=text,
            latency_ms=elapsed_ms,
            input_tokens=getattr(result.usage, "input_tokens", 0),
            output_tokens=getattr(result.usage, "output_tokens", 0),
            from_cache=False,
            from_mock=False,
            model=model,
        )
        _CACHE[cache_key] = response
        logger.info(
            "LLM call ok (model=%s, latency=%.0fms, in=%d, out=%d, key=%s)",
            model, elapsed_ms, response.input_tokens, response.output_tokens, cache_key,
        )
        return response
    except Exception as e:
        elapsed_ms = (time.perf_counter() - start) * 1000
        logger.warning(
            "LLM call failed after %.0fms: %s -- falling back to mock", elapsed_ms, e,
        )
        fallback = _make_mock_response(system, user, mock_fn, cache_key, model)
        fallback.error = str(e)
        return fallback


def _make_mock_response(
    system: str,
    user: str,
    mock_fn: Optional[Callable[[str, str], str]],
    cache_key: str,
    model: str,
) -> LLMResponse:
    """Produce a mock LLMResponse and cache it."""
    start = time.perf_counter()
    if mock_fn is not None:
        text = mock_fn(system, user)
    else:
        text = (
            "## Analysis\n"
            "(Mock response: no schedule-aware mock_fn was provided.)\n\n"
            "## Issues\nNo issues detected.\n\n"
            "## Recommendations\nNo recommendations.\n"
        )
    elapsed_ms = (time.perf_counter() - start) * 1000
    response = LLMResponse(
        text=text,
        latency_ms=elapsed_ms,
        input_tokens=len(user) // 4,   # rough char->token estimate, for logging only
        output_tokens=len(text) // 4,
        from_cache=False,
        from_mock=True,
        model=model,
    )
    _CACHE[cache_key] = response
    return response
