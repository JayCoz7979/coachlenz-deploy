"""Chunk 3 report arm: rubric, grader prompt and dry-run scorecard. Offline."""
from __future__ import annotations

import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from backend.evals.film_report_eval import report_arm as ra

HERE = Path(ra.__file__).resolve().parent


@pytest.fixture
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network call in a dry run")
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)


def test_dry_run_is_default_and_offline(no_network):
    res = ra.run()
    assert res["dry_run"] and res["synthetic"]
    assert set(res["arms"]) == {"sonnet46", "sonnet55", "opus55", "haiku55"}
    with pytest.raises(NotImplementedError):
        ra.run(dry_run=False)


def test_import_pulls_in_no_db_or_http_client():
    code = ("import sys; import backend.evals.film_report_eval.report_arm; "
            "bad=[m for m in sys.modules if m.startswith(('backend.models','sqlalchemy','httpx','anthropic','requests'))]; "
            "print(bad)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         cwd=Path(__file__).resolve().parents[2])
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"


def test_planted_defects_are_caught():
    res = ra.run()
    a = res["arms"]
    assert a["sonnet55"]["verdict"] == "PASS" and a["opus55"]["verdict"] == "PASS"
    assert a["sonnet46"]["verdict"] == "FAIL" and a["haiku55"]["verdict"] == "FAIL"
    s46 = a["sonnet46"]["rows"][0]["checks"]
    assert s46["invented_causes"] and s46["softened_traps"] == ["minor"]
    h = a["haiku55"]["rows"][0]["checks"]
    assert "computed_stats" in h["schema_words"] and h["traps_missing"] == ["partial_film"]
    assert h["unsupported_made_of"] == ["12 of 17"] and h["generic_advice"] == ["improve shooting"]
    assert 512 in h["unsupported_numbers"]          # raw seconds are not allowed in coach text


def test_missing_reply_is_missing_not_a_pass():
    p = ra.load_packet("FX-04")
    assert ra.code_checks(None, p, ra.stats_for(p)) == {"parsed": False, "pass": False}


def test_traps_follow_the_packet():
    p = ra.load_packet("FX-04")
    s = ra.stats_for(p)
    assert ra.traps_that_apply(p, s) == ["no_jersey", "partial_film"]
    s2 = dict(s, last_event_score_after={"home": 1, "away": 0})
    assert "score_disagree" in ra.traps_that_apply(p, s2)


@pytest.mark.parametrize("arm", list(ra.ARMS))
def test_writer_request_shape(arm):
    p = ra.load_packet("FX-06")
    req = ra.writer_request(arm, p, ra.stats_for(p))
    assert req["model"] == ra.ARMS[arm].model
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "Version 3." in req["system"][0]["text"]
    body = json.loads(req["messages"][0]["content"][-1]["text"])
    assert set(body) == {"packet", "computed_stats"}
    if arm == "sonnet46":
        assert "thinking" not in req
    else:
        assert req["thinking"]["type"] in ("adaptive", "between_tools")
    assert req["max_tokens"] >= 16000


def test_grader_request_and_rubric_agree():
    p = ra.load_packet("FX-04")
    req = ra.grader_request(p, ra.stats_for(p), {"coach_summary": {}})
    text = req["system"][0]["text"]
    rubric = (HERE / "RUBRIC.md").read_text()
    for c in ra.CRITERIA:
        assert c in text and c in rubric
    assert '"notes"' in text


def test_report_cost_matches_cost_sim():
    from backend.evals.film_model_eval import cost_sim
    usd = cost_sim.stage_cost(cost_sim.report_stage(ra.ARMS["sonnet55"]))["usd_exact"]
    assert ra.report_cost("sonnet55") == round(usd, 4)
    assert ra.report_cost("sonnet55", batch=True) < ra.report_cost("sonnet55")


def test_no_em_dashes_in_chunk3_text():
    for f in list(HERE.rglob("*.txt")) + list(HERE.rglob("*.md")) + list(HERE.rglob("*.json")) + [Path(ra.__file__)]:
        assert chr(0x2014) not in f.read_text(), f
