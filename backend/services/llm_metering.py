"""Lightweight per-call LLM usage/cost metering for the request path.

The AI-detect worker (``backend/workers/worker_ai_detect.py``) already meters its vision
calls with ``_track_usage`` / ``_cost_summary`` and a ``MODEL_PRICING`` table, but those
are instance methods on the detection worker and that module pulls in cv2 / numpy / the
whole detection stack. We do NOT want any of that imported on a FastAPI request. So this
is a tiny standalone mirror: the SAME pricing numbers, the SAME accumulation shape, with
no heavy dependencies.

KEEP IN SYNC with ``worker_ai_detect.MODEL_PRICING`` (USD per 1M tokens).
"""
from typing import Any, Dict

# USD per 1,000,000 tokens. Mirror of worker_ai_detect.MODEL_PRICING (the two models
# actually run in production). Duplicated on purpose to avoid importing the vision stack.
MODEL_PRICING: Dict[str, Dict[str, float]] = {
    "claude-sonnet-4-6": {"in": 3.0,  "out": 15.0, "cache_w": 3.75,  "cache_r": 0.30},
    "claude-opus-4-8":   {"in": 15.0, "out": 75.0, "cache_w": 18.75, "cache_r": 1.50},
}
# An unknown model costs the Sonnet rate (same fallback the detection worker uses), so a
# model swap can never silently meter at $0.
_FALLBACK = MODEL_PRICING["claude-sonnet-4-6"]


class UsageMeter:
    """Accumulates token usage across one or more LLM calls and reports the $ cost.

    Token counts are MEASURED (from each response's ``usage``); the $ rates come from
    MODEL_PRICING. Safe on a response with no usage block (the call is still counted).
    """

    def __init__(self) -> None:
        self._book: Dict[str, Dict[str, int]] = {}

    def track(self, model: str, usage: Any) -> None:
        """Record one call's usage. ``usage`` is an Anthropic response.usage (or None)."""
        d = self._book.setdefault(
            model, {"in": 0, "out": 0, "cache_w": 0, "cache_r": 0, "calls": 0}
        )
        d["calls"] += 1
        if usage is None:
            return
        d["in"] += getattr(usage, "input_tokens", 0) or 0
        d["out"] += getattr(usage, "output_tokens", 0) or 0
        d["cache_w"] += getattr(usage, "cache_creation_input_tokens", 0) or 0
        d["cache_r"] += getattr(usage, "cache_read_input_tokens", 0) or 0

    @property
    def call_count(self) -> int:
        return sum(d["calls"] for d in self._book.values())

    def summary(self) -> Dict[str, Any]:
        """Per-model token + $ breakdown plus the total. Mirrors _cost_summary."""
        models: Dict[str, Any] = {}
        total = 0.0
        for model, d in self._book.items():
            p = MODEL_PRICING.get(model, _FALLBACK)
            cost = (d["in"] * p["in"] + d["out"] * p["out"]
                    + d["cache_w"] * p["cache_w"] + d["cache_r"] * p["cache_r"]) / 1_000_000
            total += cost
            models[model] = {**d, "cost_usd": round(cost, 4)}
        return {"models": models, "total_usd": round(total, 4), "calls": self.call_count}
