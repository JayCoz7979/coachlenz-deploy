"""Chunk 3 Part B: football and flag football harness, jersey stage, missing batch replies.

Dry run on synthetic fixtures only (Malcolm addendum 4). No network, no key.
"""
from __future__ import annotations

import json
import os
import socket
from pathlib import Path

import pytest

from backend.evals.film_model_eval import gold as goldmod
from backend.evals.film_model_eval import harness as h
from backend.evals.film_model_eval import metrics


@pytest.fixture
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network call in a dry run")
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)


def _run(tmp_path, sport, monkeypatch):
    monkeypatch.setenv(h.FRAMES_ENV, "x")      # records the old value so main()'s setdefault is undone
    monkeypatch.delenv(h.FRAMES_ENV)
    out = tmp_path / "runs"
    rc = h.main(["--synth", str(tmp_path / sport), "--synth-sport", sport, "--out", str(out), "--films", "3"])
    assert rc == 0
    run = next(out.iterdir())
    return json.loads((run / "metrics.json").read_text()), (run / "scorecard.md").read_text()


@pytest.mark.parametrize("sport", ["football", "flag_football"])
def test_football_dry_run_verdicts(tmp_path, monkeypatch, no_network, sport):
    m, card = _run(tmp_path, sport, monkeypatch)
    assert "| haiku55-low | FAIL |" in card
    assert "| sonnet55-std | PASS |" in card and "| sonnet55-hires | PASS |" in card
    assert "DRY-RUN" in card
    text = json.dumps(m)
    assert "jersey_accuracy" in text and "penalty_recall" in text


def test_basketball_rejects_a_jersey_stage(tmp_path):
    cfg = {"name": "x", "sport": "basketball", "arms": [{"name": "a", "stages": {
        "jersey": {"model": "claude-sonnet-4-6", "thinking": "none"}}}]}
    p = tmp_path / "c.json"
    p.write_text(json.dumps(cfg))
    with pytest.raises(Exception):
        h.load_config(str(p))


def test_missing_batch_result_is_missing_not_invalid_json():
    assert h.is_missing_reply(None)
    for why in h.BATCH_NO_ANSWER:
        assert h.is_missing_reply({"content": [], "stop_reason": why})
    assert not h.is_missing_reply({"content": [{"type": "text", "text": "{}"}], "stop_reason": "end_turn"})
    ops = metrics.ops_metrics([{"missing": True, "json_valid": False},
                               {"missing": False, "json_valid": True}]) \
        if hasattr(metrics, "ops_metrics") else None
    if ops is not None:
        assert ops["missing_calls"] == 1 and ops["json_validity_rate"] == 1.0


def test_jersey_metrics_counts_wrong_reads_and_ignores_low_confidence():
    gold = [{"t_sec": 10.0, "primary_jersey": "23"}, {"t_sec": 20.0, "primary_jersey": "7"},
            {"t_sec": 30.0, "primary_jersey": "88"}]
    reads = [goldmod.jersey_from_reply({"primary_jersey": "23", "primary_confidence": 0.9, "players": []}, t_sec=10.0),
             goldmod.jersey_from_reply({"primary_jersey": "1", "primary_confidence": 0.6, "players": []}, t_sec=20.0),
             goldmod.jersey_from_reply({"primary_jersey": "88", "primary_confidence": 0.3, "players": []}, t_sec=30.0)]
    j = metrics.jersey_metrics(gold, reads)
    assert j["jersey_accepted"] == 2
    assert j["jersey_wrong_reads"] == 1
    assert j["jersey_correct_rate"] == pytest.approx(1 / 3, abs=1e-3)


def test_flag_football_doc_note_present():
    doc = (Path(h.__file__).parent / "GOLD_FORMAT.md").read_text()
    assert "Flag football" in doc and "personnel" in doc.lower()
