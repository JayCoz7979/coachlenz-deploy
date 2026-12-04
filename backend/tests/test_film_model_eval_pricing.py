"""Film model eval: price table, image tier, and the no-silent-fallback rule."""
import math

import pytest

from backend.evals.film_model_eval import pricing
from backend.evals.film_model_eval.image_tier import DOCS_TABLE, billed_tokens, tier_fit, tier_tokens


def test_unknown_model_raises_never_falls_back():
    with pytest.raises(pricing.UnknownModelError):
        pricing.get_price("claude-sonnet-9-9")
    with pytest.raises(pricing.UnknownModelError):
        pricing.request_cost("not-a-model", input_tokens=1)
    with pytest.raises(pricing.UnknownModelError):
        billed_tokens(1920, 1080, "claude-made-up")


@pytest.mark.parametrize("model,inp,out,cw5,cr", [
    ("claude-fable-5-2", 8, 40, 10, 0.20),
    ("claude-opus-5-5", 4, 20, 5, 0.20),
    ("claude-sonnet-5-5", 2, 10, 2.50, 0.10),
    ("claude-haiku-5-5", 0.10, 0.50, 0.125, 0.01),
    ("claude-sonnet-4-6", 3, 15, 3.75, 0.30),
    ("claude-opus-4-8", 5, 25, 6.25, 0.50),
    ("claude-haiku-4-5", 1, 5, 1.25, 0.10),
])
def test_price_table(model, inp, out, cw5, cr):
    r = pricing.get_price(model).rates
    assert (r.input, r.output, r.cache_write_5m, r.cache_read) == (inp, out, cw5, cr)
    assert math.isclose(r.cache_write_1h, 2 * inp)


@pytest.mark.parametrize("model,mult", [
    ("claude-fable-5-2", 0.025), ("claude-opus-5-5", 0.05), ("claude-sonnet-5-5", 0.05),
    ("claude-haiku-5-5", 0.1), ("claude-sonnet-4-6", 0.1), ("claude-opus-4-8", 0.1), ("claude-haiku-4-5", 0.1),
])
def test_cache_read_multipliers(model, mult):
    assert math.isclose(pricing.get_price(model).cache_read_multiplier, mult)


def test_haiku_55_long_prompt_tier_at_100k():
    short = pricing.request_cost("claude-haiku-5-5", input_tokens=100_000, output_tokens=1_000_000)
    long_ = pricing.request_cost("claude-haiku-5-5", input_tokens=100_001, output_tokens=1_000_000)
    assert math.isclose(short, 100_000 * 0.10 / 1e6 + 0.50)
    assert math.isclose(long_, 100_001 * 0.50 / 1e6 + 2.50)
    # cache tokens count toward the boundary
    assert pricing.rates_for("claude-haiku-5-5", 60_000 + 50_000).input == 0.50


def test_batch_is_half_and_cache_ttls():
    live = pricing.request_cost("claude-sonnet-5-5", input_tokens=1_000_000, output_tokens=1_000_000)
    assert math.isclose(pricing.request_cost("claude-sonnet-5-5", input_tokens=1_000_000,
                                             output_tokens=1_000_000, batch=True), live / 2)
    assert math.isclose(pricing.request_cost("claude-sonnet-5-5", cache_write_tokens=1_000_000), 2.50)
    assert math.isclose(pricing.request_cost("claude-sonnet-5-5", cache_write_tokens=1_000_000,
                                             cache_ttl="1h"), 4.0)
    with pytest.raises(ValueError):
        pricing.request_cost("claude-sonnet-5-5", cache_ttl="10m")


def test_tiers_and_tokenizer():
    for m in ("claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-4-8"):
        assert pricing.image_tier(m) == pricing.HIGH_RES
        assert pricing.tokenizer_factor(m) == 1.35
        assert pricing.tokenizer_factor(m, 1.22) == 1.22
    for m in ("claude-sonnet-4-6", "claude-haiku-4-5"):
        assert pricing.image_tier(m) == pricing.STANDARD
        assert pricing.tokenizer_factor(m, 1.5) == 1.0
    assert pricing.min_cacheable_tokens("claude-haiku-5-5") == 512
    assert pricing.DOCS_PRICING_URL.startswith("https://platform.claude.com/")
    assert pricing.DOCS_READ_DATE == "2026-12-04"


def test_image_tier_brief_values():
    assert tier_tokens(1920, 1080, pricing.STANDARD) == 1560
    assert tier_tokens(1920, 1080, pricing.HIGH_RES) == 2691
    assert tier_tokens(3840, 2160, pricing.STANDARD) == 1560
    assert tier_tokens(3840, 2160, pricing.HIGH_RES) == 4784
    assert tier_tokens(1000, 1000, pricing.STANDARD) == 1296
    assert tier_tokens(1000, 1000, pricing.HIGH_RES) == 1296


def test_image_tier_docs_table():
    for (w, h), std_size, std_tok, hr_size, hr_tok in DOCS_TABLE:
        assert tier_tokens(w, h, pricing.STANDARD) == std_tok
        assert tier_tokens(w, h, pricing.HIGH_RES) == hr_tok
        for tier, size in ((pricing.STANDARD, std_size), (pricing.HIGH_RES, hr_size)):
            fw, fh = tier_fit(w, h, tier)
            # repo rounding can differ from the docs table by 1 px (2000x1500 standard)
            assert abs(fw - size[0]) <= 1 and abs(fh - size[1]) <= 1


def test_billed_tokens_prefit():
    # a 5.x model sent a frame pre-fit to the standard tier bills like Sonnet 4.6
    assert billed_tokens(1920, 1080, "claude-sonnet-5-5", "standard") == 1560
    assert billed_tokens(1920, 1080, "claude-sonnet-5-5") == 2691
    assert billed_tokens(1920, 1080, "claude-sonnet-4-6") == 1560
