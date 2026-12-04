"""Request building and the only network code in the eval (used by --live only).

Request shape follows the Claude docs read 2026-12-04:
  * Messages API, adaptive thinking ``{"type": "adaptive"}`` and effort via
    ``output_config: {"effort": ...}`` (no ``budget_tokens``; setting
    ``{"type": "enabled", "budget_tokens": N}`` returns 400 on Opus 4.8 and the
    5.x models). Thinking tokens count toward ``max_tokens``.
      https://platform.claude.com/docs/en/build-with-claude/thinking
      https://platform.claude.com/docs/en/build-with-claude/effort
  * Sonnet 5.5 rejects ``{"type": "disabled"}``; ``{"type": "between_tools"}``
    turns off up-front thinking at effort high or below. Haiku 5.5 accepts
    disabled at effort high or below. Opus 5.5 and Fable 5.2 cannot turn it off.
      https://platform.claude.com/docs/en/build-with-claude/thinking
  * Message Batches: POST /v1/messages/batches with ``{"requests": [{"custom_id",
    "params"}]}``; custom_id matches ``^[a-zA-Z0-9_-]{1,64}$``; results are JSONL
    at ``results_url`` once ``processing_status`` is ``ended``.
      https://platform.claude.com/docs/en/build-with-claude/batch-processing
  * Prompt caching: ``cache_control: {"type": "ephemeral"}`` (5 minutes) or
    ``{"type": "ephemeral", "ttl": "1h"}`` on the system block.
      https://platform.claude.com/docs/en/build-with-claude/prompt-caching

The pinned anthropic SDK (0.40.0 in backend/requirements.txt) predates
``output_config``, so live calls use httpx (pinned 0.28.1) directly. httpx is
imported inside the send functions, never at module import.

The API key is passed in by the caller from the env var it names. It is used
only as a request header and is never logged, returned, or written anywhere.
"""
from __future__ import annotations

import base64
import re
import time
from typing import Optional

API_BASE = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"
CUSTOM_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

THINKING_MODES = ("adaptive", "between_tools", "disabled", "none")
EFFORTS = ("low", "medium", "high", "xhigh", "max")

# What each model accepts, from the thinking docs above.
_NO_DISABLE = ("claude-opus-5-5", "claude-fable-5-2")


class ConfigError(ValueError):
    pass


def thinking_param(model: str, thinking: str, effort: Optional[str]) -> Optional[dict]:
    """The ``thinking`` request field for a stage, or None to leave it out."""
    if thinking not in THINKING_MODES:
        raise ConfigError(f"thinking must be one of {THINKING_MODES}")
    if effort is not None and effort not in EFFORTS:
        raise ConfigError(f"effort must be one of {EFFORTS}")
    is5 = model.endswith(("-5-5", "-5-2"))
    if thinking == "none":
        if is5:
            raise ConfigError(f"{model}: pick adaptive, between_tools or disabled")
        return None
    if not is5 and model != "claude-opus-4-8":
        raise ConfigError(f"{model}: adaptive/between_tools/disabled are 4.7+ settings; use none")
    if thinking == "disabled":
        if model in _NO_DISABLE or model == "claude-sonnet-5-5":
            raise ConfigError(f"{model} does not accept thinking disabled")
        if effort in ("xhigh", "max"):
            raise ConfigError("thinking disabled needs effort high or below")
        return {"type": "disabled"}
    if thinking == "between_tools":
        if model in _NO_DISABLE:
            raise ConfigError(f"{model} does not accept between_tools")
        if effort in ("xhigh", "max"):
            raise ConfigError("between_tools needs effort high or below")
        return {"type": "between_tools"}
    return {"type": "adaptive"}


def image_block(data: bytes, media_type: str = "image/jpeg") -> dict:
    return {"type": "image",
            "source": {"type": "base64", "media_type": media_type,
                       "data": base64.b64encode(data).decode("ascii")}}


def build_params(*, model: str, system_prompt: str, images: list[bytes], max_tokens: int,
                 effort: Optional[str] = None, thinking: str = "adaptive",
                 cache_ttl: Optional[str] = "5m", user_text: Optional[str] = None,
                 media_type: str = "image/jpeg", content: Optional[list] = None) -> dict:
    """Messages API params for one call. Pure: no network, no key.

    ``content`` (ready-made user content blocks, for example the worker's
    "Frame N" text labels between images) replaces ``images`` when given.
    """
    if max_tokens <= 0:
        raise ConfigError("max_tokens must be positive")
    sys_block = {"type": "text", "text": system_prompt}
    if cache_ttl:
        if cache_ttl not in ("5m", "1h"):
            raise ConfigError("cache_ttl must be 5m, 1h or empty")
        sys_block["cache_control"] = ({"type": "ephemeral"} if cache_ttl == "5m"
                                      else {"type": "ephemeral", "ttl": "1h"})
    content = list(content) if content is not None else [image_block(b, media_type) for b in images]
    if user_text:
        content.append({"type": "text", "text": user_text})
    params = {"model": model, "max_tokens": int(max_tokens), "system": [sys_block],
              "messages": [{"role": "user", "content": content}]}
    th = thinking_param(model, thinking, effort)
    if th is not None:
        params["thinking"] = th
    if effort is not None:
        params["output_config"] = {"effort": effort}
    return params


def text_of(message: dict) -> str:
    """Join text blocks only. Thinking and redacted_thinking blocks are skipped."""
    return "".join(b.get("text", "") for b in (message.get("content") or [])
                   if isinstance(b, dict) and b.get("type") == "text")


def thinking_chars(message: dict) -> int:
    return sum(len(b.get("thinking") or "") for b in (message.get("content") or [])
               if isinstance(b, dict) and b.get("type") == "thinking")


def _headers(api_key: str) -> dict:
    return {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json"}


def send_message(params: dict, api_key: str, *, timeout: float = 300.0) -> tuple[dict, float]:
    """POST /v1/messages. Returns (response JSON, latency ms). Live mode only."""
    import httpx  # lazy: never imported in dry-run or tests

    t = time.monotonic()
    r = httpx.post(f"{API_BASE}/v1/messages", headers=_headers(api_key), json=params, timeout=timeout)
    ms = (time.monotonic() - t) * 1000.0
    if r.status_code >= 400:
        # body only; headers (which hold the key) are never echoed
        raise RuntimeError(f"messages API returned {r.status_code}: {r.text[:500]}")
    return r.json(), ms


def submit_batch(requests: list[dict], api_key: str, *, timeout: float = 120.0) -> dict:
    """POST /v1/messages/batches. ``requests`` is [{"custom_id", "params"}]."""
    import httpx

    for q in requests:
        if not CUSTOM_ID_RE.match(q["custom_id"]):
            raise ConfigError(f"bad custom_id {q['custom_id']!r}")
    r = httpx.post(f"{API_BASE}/v1/messages/batches", headers=_headers(api_key),
                   json={"requests": requests}, timeout=timeout)
    if r.status_code >= 400:
        raise RuntimeError(f"batches API returned {r.status_code}: {r.text[:500]}")
    return r.json()


def wait_batch(batch_id: str, api_key: str, *, poll_sec: float = 30.0,
               max_wait_sec: float = 24 * 3600) -> dict:
    import httpx

    deadline = time.monotonic() + max_wait_sec
    while True:
        r = httpx.get(f"{API_BASE}/v1/messages/batches/{batch_id}", headers=_headers(api_key), timeout=60)
        r.raise_for_status()
        b = r.json()
        if b.get("processing_status") == "ended":
            return b
        if time.monotonic() > deadline:
            raise TimeoutError(f"batch {batch_id} not ended after {max_wait_sec}s")
        time.sleep(poll_sec)


def batch_results(results_url: str, api_key: str) -> list[dict]:
    import json

    import httpx

    r = httpx.get(results_url, headers=_headers(api_key), timeout=300)
    r.raise_for_status()
    return [json.loads(line) for line in r.text.splitlines() if line.strip()]
