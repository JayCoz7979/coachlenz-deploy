"""Film model eval harness and cost simulator (chunk 1 of the Dec 4 2026 model eval).

Pure, standalone package. Importing it never imports backend.models, the
database, backend.config, or a network client, so it runs in CI and on a laptop
with no keys. The only network code is in ``live_adapter`` and it is imported
lazily by ``harness`` when ``--live`` is used under a spend cap.

Modules:
  pricing     single source of truth for model prices, cache and batch rates, image tier
  image_tier  reference resize rule for the standard and high-resolution tiers
  cost_sim    stage-by-stage cost per game (reproduces PR #317's table, then reprices)
  gold        gold label schemas, CSV templates, and a validating loader
  metrics     pure accuracy and ops metrics
  harness     CLI: dry-run (default, zero network) and capped live mode
  synth       synthetic frames, manifest, gold, and a recorded-response store
"""
