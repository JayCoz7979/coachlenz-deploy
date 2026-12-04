"""Harness, live adapter and spend guard tests. No network, no key: every
"live" path here uses a stub sender and a fake key value, and checks that the
value never reaches a file or stdout."""
import csv
import json
import os
import subprocess
import sys

import pytest

from backend.evals.film_model_eval import harness as h
from backend.evals.film_model_eval import live_adapter as la
from backend.evals.film_model_eval import synth

FAKE_KEY = "test-anthropic-key-DO-NOT-LOG-7f3a"
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


# ── live adapter: request shape ──────────────────────────────────────────────
def test_thinking_rules_per_model():
    assert la.thinking_param("claude-sonnet-5-5", "adaptive", "low") == {"type": "adaptive"}
    assert la.thinking_param("claude-sonnet-5-5", "between_tools", "medium") == {"type": "between_tools"}
    assert la.thinking_param("claude-haiku-5-5", "disabled", "high") == {"type": "disabled"}
    assert la.thinking_param("claude-sonnet-4-6", "none", None) is None
    for bad in (("claude-sonnet-5-5", "disabled", "low"),     # Sonnet 5.5 rejects disabled
                ("claude-opus-5-5", "between_tools", "low"),  # Opus 5.5 cannot turn thinking off
                ("claude-fable-5-2", "disabled", "low"),
                ("claude-haiku-5-5", "disabled", "xhigh"),    # disabled needs effort high or below
                ("claude-sonnet-5-5", "none", None),          # 5.x must pick a mode
                ("claude-sonnet-4-6", "adaptive", None),      # 4.6 is not a 4.7+ model
                ("claude-sonnet-5-5", "enabled", "low")):
        with pytest.raises(la.ConfigError):
            la.thinking_param(*bad)


def test_build_params_shape_has_no_budget_tokens():
    p = la.build_params(model="claude-sonnet-5-5", system_prompt="P", images=[b"\xff\xd8x"],
                        max_tokens=8192, effort="low", thinking="between_tools", cache_ttl="1h",
                        user_text="Frame 1")
    assert p["thinking"] == {"type": "between_tools"}
    assert p["output_config"] == {"effort": "low"}
    assert p["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert p["messages"][0]["content"][0]["type"] == "image"
    assert p["messages"][0]["content"][-1] == {"type": "text", "text": "Frame 1"}
    assert "budget_tokens" not in json.dumps(p)
    p5 = la.build_params(model="claude-sonnet-4-6", system_prompt="P", images=[], max_tokens=600,
                         thinking="none")
    assert "thinking" not in p5 and "output_config" not in p5
    assert p5["system"][0]["cache_control"] == {"type": "ephemeral"}
    with pytest.raises(la.ConfigError):
        la.build_params(model="claude-sonnet-4-6", system_prompt="P", images=[], max_tokens=0,
                        thinking="none")


def test_text_of_skips_thinking_blocks():
    msg = {"content": [{"type": "thinking", "thinking": "abc"}, {"type": "redacted_thinking", "data": "x"},
                       {"type": "text", "text": "{\"a\":"}, {"type": "text", "text": "1}"}]}
    assert la.text_of(msg) == "{\"a\":1}"
    assert la.thinking_chars(msg) == 3
    assert la.CUSTOM_ID_RE.match(h._custom_id("arm-1", "detect", "0001"))


def test_parse_json_text_strips_fences():
    assert h.parse_json_text("```json\n{\"x\": 1}\n```") == {"x": 1}
    assert h.parse_json_text("") is None


# ── config loading ───────────────────────────────────────────────────────────
def _write_cfg(tmp_path, arms):
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps({"sport": "basketball", "arms": arms}))
    return str(p)


def test_unknown_model_in_config_raises(tmp_path):
    from backend.evals.film_model_eval.pricing import UnknownModelError
    p = _write_cfg(tmp_path, [{"name": "a", "stages": {"detect": {"model": "claude-nope-9", "max_tokens": 10}}}])
    with pytest.raises(UnknownModelError):
        h.load_config(p)


def test_bad_stage_and_thinking_rejected(tmp_path):
    p = _write_cfg(tmp_path, [{"name": "a", "stages": {"jersey": {"model": "claude-sonnet-4-6", "max_tokens": 10}}}])
    with pytest.raises(h.HarnessError):
        h.load_config(p)
    p = _write_cfg(tmp_path, [{"name": "a", "stages": {"detect": {"model": "claude-sonnet-5-5", "max_tokens": 10,
                                                                   "thinking": "disabled", "effort": "low"}}}])
    with pytest.raises(la.ConfigError):
        h.load_config(p)


def test_shipped_yaml_configs_load():
    pytest.importorskip("yaml")
    base = os.path.join(REPO_ROOT, "backend", "evals", "film_model_eval", "configs")
    cfg = h.load_config(os.path.join(base, "first_box_basketball.yaml"))
    assert [a["name"] for a in cfg["arms"]][0] == "baseline-sonnet46"   # review fix D2: baseline first
    assert cfg["batch"] is True                                           # matrix run batches by default
    assert sum(1 for a in cfg["arms"] if a.get("baseline")) == 1
    assert h.load_config(os.path.join(base, "football_example.yaml"))["sport"] == "football"


# ── spend guard ──────────────────────────────────────────────────────────────
def test_spend_guard_refuses_before_cap():
    g = h.SpendGuard(1.0)
    g.check(0.6, "a")
    g.add(0.6)
    with pytest.raises(h.SpendRefused):
        g.check(0.5, "b")
    assert g.refused == 1
    with pytest.raises(h.HarnessError):
        h.SpendGuard(0)


def test_worst_case_is_an_upper_bound():
    w = h.worst_case_usd("claude-sonnet-5-5", [(1280, 720)] * 5, 19000, 8192)
    from backend.evals.film_model_eval import pricing
    # output alone: every max_tokens token at the output rate (pricing.py)
    assert w > 8192 * pricing.rates_for("claude-sonnet-5-5").output / 1e6
    assert h.worst_case_usd("claude-sonnet-5-5", [(1280, 720)] * 5, 19000, 8192, batch=True) == pytest.approx(w / 2)


@pytest.fixture()
def fixture(tmp_path, monkeypatch):
    fx = synth.make_fixture(str(tmp_path / "fx"))
    monkeypatch.setenv(h.FRAMES_ENV, fx["frames_dir"])
    return fx


def test_live_call_refused_before_any_network(fixture, tmp_path):
    def boom(params, key):
        raise AssertionError("sender was called; the guard should have refused first")

    cfg = h.load_config(fixture["config"])
    man = h.load_manifest(fixture["manifest"], verify=True)
    res = h.run_arm(cfg["arms"][0], man, sport="basketball", mode="live", store=None,
                    raw_dir=str(tmp_path / "raw"), guard=h.SpendGuard(0.001), api_key=FAKE_KEY,
                    ledger=str(tmp_path / "ledger.csv"), sender=boom)
    assert res["stopped_by_cap"] and "refused" in res["stopped_by_cap"]
    assert res["windows_run"] == 0 and all(c["missing"] for c in res["calls"])
    assert not os.path.exists(tmp_path / "ledger.csv")


# ── review fix D1: a cap stop keeps every paid response ─────────────────────
def test_live_cap_stop_keeps_paid_responses_and_writes_as_they_arrive(fixture, tmp_path):
    cfg = h.load_config(fixture["config"])
    man = h.load_manifest(fixture["manifest"], verify=True)
    raw, ledger, calls = tmp_path / "raw", str(tmp_path / "ledger.csv"), []
    stub = _stub_sender(calls)

    def send(params, key):
        # By the time call N is sent, calls 1..N-1 are already on disk.
        n = len(calls)
        if n:
            with open(ledger, newline="") as fh:
                assert len(list(csv.DictReader(fh))) == n
            assert len(os.listdir(raw)) == n
        return stub(params, key)

    res = h.run_arm(cfg["arms"][0], man, sport="basketball", mode="live", store=None,
                    raw_dir=str(raw), guard=h.SpendGuard(0.25), api_key=FAKE_KEY,
                    ledger=ledger, sender=send)
    assert res["stopped_by_cap"]
    ran = res["windows_run"]
    assert 1 <= ran == len(calls) < 11
    paid = [c for c in res["calls"] if not c["missing"]]
    assert len(paid) == ran and all(c["usd"] > 0 for c in paid)
    assert sum(1 for c in res["calls"] if c.get("not_run") == "spend cap") == 11 - ran
    kept = [json.load(open(raw / f)) for f in sorted(os.listdir(raw))]
    assert len(kept) == 11 and sum(1 for k in kept if k["response"] is not None) == ran


def _fake_batch_api(monkeypatch, seen):
    def submit(reqs, key):
        assert key == FAKE_KEY
        seen.append([r["custom_id"] for r in reqs])
        return {"id": f"b{len(seen)}", "reqs": reqs}

    def wait(bid, key):
        return {"id": bid, "results_url": bid}

    def results(url, key):
        ids = seen[int(url[1:]) - 1]
        for k, cid in enumerate(ids):
            body = {"timeline": []} if "timeline" in cid else {"detections": []}
            yield {"custom_id": cid, "result": {"type": "succeeded", "message": {
                "content": [{"type": "text", "text": json.dumps(body)}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 10000, "output_tokens": 700}}}}

    monkeypatch.setattr(la, "submit_batch", submit)
    monkeypatch.setattr(la, "wait_batch", wait)
    monkeypatch.setattr(la, "batch_results", results)


def test_batch_cap_stop_keeps_earlier_chunks(fixture, tmp_path, monkeypatch):
    seen = []
    _fake_batch_api(monkeypatch, seen)
    cfg = h.load_config(fixture["config"])
    man = h.load_manifest(fixture["manifest"], verify=True)
    ledger, raw = str(tmp_path / "ledger.csv"), tmp_path / "raw"
    # Worst case per 3-request chunk is about $0.25 at batch rates and each chunk spends about
    # $0.06, so a $0.30 cap lets exactly one chunk through.
    res = h.run_arm(cfg["arms"][0], man, sport="basketball", mode="live", store=None,
                    raw_dir=str(raw), guard=h.SpendGuard(0.30), api_key=FAKE_KEY,
                    ledger=ledger, batch=True, batch_chunk=3)
    assert res["stopped_by_cap"] and len(seen) == 1
    sent = sum(len(c) for c in seen)
    assert res["windows_run"] == sent == 3
    with open(ledger, newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == sent and {r["api"] for r in rows} == {"message_batches"}
    assert sum(1 for f in os.listdir(raw) if json.load(open(raw / f))["response"]) == sent


def test_batch_rows_written_while_results_stream(fixture, tmp_path, monkeypatch):
    seen = []
    _fake_batch_api(monkeypatch, seen)
    inner = la.batch_results
    ledger = str(tmp_path / "ledger.csv")

    def results(url, key):
        for k, r in enumerate(inner(url, key)):
            if k:   # the previous result is already in the ledger before the next is read
                with open(ledger, newline="") as fh:
                    assert len(list(csv.DictReader(fh))) >= k
            yield r
    monkeypatch.setattr(la, "batch_results", results)
    cfg = h.load_config(fixture["config"])
    man = h.load_manifest(fixture["manifest"], verify=True)
    res = h.run_arm(cfg["arms"][0], man, sport="basketball", mode="live", store=None,
                    raw_dir=str(tmp_path / "raw"), guard=h.SpendGuard(5.0), api_key=FAKE_KEY,
                    ledger=ledger, batch=True, batch_chunk=50)
    assert res["windows_run"] == 11 and not res["stopped_by_cap"]


def _stub_sender(calls):
    def send(params, key):
        assert key == FAKE_KEY
        calls.append(params)
        body = {"timeline": []} if params["max_tokens"] == 600 else {"detections": []}
        return ({"content": [{"type": "text", "text": json.dumps(body)}], "stop_reason": "end_turn",
                 "usage": {"input_tokens": 10000, "output_tokens": 700, "cache_creation_input_tokens": 0,
                           "cache_read_input_tokens": 0}}, 12.0)
    return send


def test_ledger_has_exact_columns_and_no_key_value(fixture, tmp_path):
    cfg = h.load_config(fixture["config"])
    man = h.load_manifest(fixture["manifest"], verify=True)
    calls, ledger = [], str(tmp_path / "ledger.csv")
    res = h.run_arm(cfg["arms"][0], man, sport="basketball", mode="live", store=None,
                    raw_dir=str(tmp_path / "raw"), guard=h.SpendGuard(5.0), api_key=FAKE_KEY,
                    key_env="MY_EVAL_KEY", ledger=ledger, sender=_stub_sender(calls))
    assert len(calls) == len(res["calls"]) == 6 + 5     # 30 frames: 6 detect windows, 5 timeline windows
    det = calls[0]["messages"][0]["content"]               # worker layout, worker_ai_detect.py line 2135
    assert det[0] == {"type": "text", "text": "Frame 1 (timestamp 0s):"} and det[1]["type"] == "image"
    assert det[2] == {"type": "text", "text": "Frame 2 (timestamp 2s):"}
    tl = calls[6]["messages"][0]["content"]
    assert tl[0] == {"type": "text", "text": "Frame 1 (t=0s):"}
    assert calls[0]["system"][0]["text"].startswith(h.worker_prompt("DETECTION_PROMPT_BASKETBALL")[:40])
    with open(ledger, newline="") as fh:
        rows = list(csv.DictReader(fh))
        header = rows and list(rows[0].keys())
    assert tuple(header) == h.LEDGER_COLUMNS
    assert len(rows) == 11 and {r["key_name"] for r in rows} == {"MY_EVAL_KEY"}
    assert all(float(r["usd_cost"]) > 0 for r in rows)
    for root, _, files in os.walk(tmp_path):
        for f in files:
            with open(os.path.join(root, f), "rb") as fh:
                assert FAKE_KEY.encode() not in fh.read(), f


def test_cli_live_gating(fixture, tmp_path, monkeypatch, capsys):
    args = ["--live", "--manifest", fixture["manifest"], "--gold", fixture["gold"],
            "--config", fixture["config"], "--out", str(tmp_path / "runs")]
    monkeypatch.delenv(h.ALLOW_ENV, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    assert h.main(args + ["--max-usd", "1"]) == 2                 # no CL_EVAL_ALLOW_SPEND
    monkeypatch.setenv(h.ALLOW_ENV, "yes")
    assert h.main(args + ["--max-usd", "1"]) == 2                 # must be exactly "1"
    monkeypatch.setenv(h.ALLOW_ENV, "1")
    assert h.main(args) == 2                                      # no --max-usd
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert h.main(args + ["--max-usd", "1"]) == 2                 # key env var empty
    assert not os.path.exists(tmp_path / "runs")


def test_cli_live_cap_refuses_with_exit_3(fixture, tmp_path, monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(la, "send_message", _stub_sender(sent))
    monkeypatch.setenv(h.ALLOW_ENV, "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    rc = h.main(["--live", "--max-usd", "0.25", "--manifest", fixture["manifest"], "--gold", fixture["gold"],
                 "--config", fixture["config"], "--out", str(tmp_path / "runs")])
    out = capsys.readouterr()
    assert rc == 3 and "refused" in out.err
    assert FAKE_KEY not in out.out + out.err
    with open(tmp_path / "runs" / "ledger.csv", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert 1 <= len(rows) == len(sent) < 11        # some calls ran, then the cap stopped the rest
    assert sum(float(r["usd_cost"]) for r in rows) <= 0.25
    run_dir = out.out.strip().splitlines()[-1]
    m = json.load(open(os.path.join(run_dir, "metrics.json")))
    first = h.load_config(fixture["config"])["arms"][0]["name"]
    assert m[first]["verdict"].endswith("INCOMPLETE (spend cap)")      # the part-run arm is scored
    assert m[first]["windows_run"] == len(sent)
    card = open(os.path.join(run_dir, "scorecard.md")).read()
    assert "already paid for is in raw/" in card and "Not run:" in card


def test_config_batch_true_makes_live_run_batch(fixture, tmp_path, monkeypatch, capsys):
    seen = []
    _fake_batch_api(monkeypatch, seen)
    monkeypatch.setattr(la, "send_message", _stub_sender([]))
    monkeypatch.setenv(h.ALLOW_ENV, "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    cfg = h.load_config(fixture["config"])
    cfg["batch"] = True
    cfg_path = str(tmp_path / "cfg.json")
    json.dump(cfg, open(cfg_path, "w"))
    base = ["--live", "--max-usd", "5", "--manifest", fixture["manifest"], "--gold", fixture["gold"],
            "--config", cfg_path]
    for extra, api in (([], "message_batches"), (["--no-batch"], "messages")):
        out = str(tmp_path / ("runs" + api))
        assert h.main(base + extra + ["--out", out]) == 0
        with open(os.path.join(out, "ledger.csv"), newline="") as fh:
            assert {r["api"] for r in csv.DictReader(fh)} == {api}
    capsys.readouterr()


def test_cli_batch_flags(fixture, tmp_path, monkeypatch, capsys):
    base = ["--manifest", fixture["manifest"], "--gold", fixture["gold"], "--config", fixture["config"],
            "--out", str(tmp_path / "runs")]
    for flag in ("--batch", "--no-batch"):
        with pytest.raises(SystemExit):
            h.main(base + [flag])               # dry run never batches
    with pytest.raises(SystemExit):
        h.main(base + ["--live", "--batch", "--no-batch"])


# ── dry run end to end ───────────────────────────────────────────────────────
def test_dry_run_end_to_end_synthetic(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv(h.FRAMES_ENV, raising=False)
    monkeypatch.setattr(la, "send_message", lambda *a, **k: pytest.fail("network in dry run"))
    rc = h.main(["--synth", str(tmp_path / "fx"), "--out", str(tmp_path / "runs"), "--films", "3"])
    run_dir = capsys.readouterr().out.strip().splitlines()[-1]
    assert rc == 0
    for f in ("calls.jsonl", "metrics.json", "cost.json", "scorecard.md"):
        assert os.path.exists(os.path.join(run_dir, f)), f
    assert os.path.isdir(os.path.join(run_dir, "raw", "today-sonnet46"))
    m = json.load(open(os.path.join(run_dir, "metrics.json")))
    assert m["today-sonnet46"]["verdict"] == "BASELINE"
    assert m["sonnet55-low-bt"]["verdict"] == "PASS"
    assert m["haiku55-low"]["verdict"] == "FAIL"
    failed = {b["bar"] for b in m["haiku55-low"]["bars"] if b["status"] == "FAIL"}
    assert any("trunc" in n for n in failed)
    cost = json.load(open(os.path.join(run_dir, "cost.json")))
    assert cost["label"].startswith("DRY-RUN") and cost["spent_live_usd"] == 0.0
    card = open(os.path.join(run_dir, "scorecard.md")).read()
    assert "sonnet55-low-bt" in card and chr(0x2014) not in card   # no em dashes in output


def test_scoreboard_bar_pending_under_three_films(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv(h.FRAMES_ENV, raising=False)
    h.main(["--synth", str(tmp_path / "fx"), "--out", str(tmp_path / "runs"), "--films", "1"])
    run_dir = capsys.readouterr().out.strip().splitlines()[-1]
    m = json.load(open(os.path.join(run_dir, "metrics.json")))
    assert any(b["status"] == "PENDING" for b in m["sonnet55-low-bt"]["bars"])
    assert m["sonnet55-low-bt"]["verdict"] != "FAIL"


def test_plan_prints_worst_case_without_network(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(la, "send_message", lambda *a, **k: pytest.fail("network in --plan"))
    fx = synth.make_fixture(str(tmp_path / "fx"))
    assert h.main(["--plan", "--manifest", fx["manifest"], "--gold", fx["gold"], "--config", fx["config"]]) == 0
    lines = [json.loads(x) for x in capsys.readouterr().out.strip().splitlines()]
    assert lines[-1]["worst_case_live_usd"] > 0
    assert lines[-1]["worst_case_batch_usd"] == pytest.approx(lines[-1]["worst_case_live_usd"] / 2, abs=0.02)
    assert {r["arm"] for r in lines[:-1]} == set(synth.ARMS)


def test_recorded_store_misses_are_counted_not_invented(fixture, tmp_path):
    cfg = h.load_config(fixture["config"])
    man = h.load_manifest(fixture["manifest"], verify=False)
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    res = h.run_arm(cfg["arms"][0], man, sport="basketball", mode="dry-run", store=h.RecordedStore(str(empty)),
                    raw_dir=str(tmp_path / "raw"))
    assert all(c["missing"] and not c["json_valid"] for c in res["calls"])
    assert res["rows"] == []


# ── import hygiene ───────────────────────────────────────────────────────────
def test_package_imports_without_db_network_or_yaml():
    code = ("import sys; import backend.evals.film_model_eval as p; "
            "from backend.evals.film_model_eval import harness, cost_sim, gold, metrics, synth, live_adapter, manifest; "
            "bad = [m for m in ('httpx', 'anthropic', 'yaml', 'sqlalchemy', 'backend.models', 'backend.config', "
            "'requests', 'PIL') if m in sys.modules]; print(bad); sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_stage_can_window_its_own_frame_list(tmp_path):
    zero = "0" * 64
    man = {"frames": [{"path": f"d{i}.jpg", "t_sec": i * 2.0, "sha256": zero, "width": 1568, "height": 882}
                      for i in range(10)],
           "timeline_frames": [{"path": f"t{i}.jpg", "t_sec": i * 5.0, "sha256": zero, "width": 1568,
                                "height": 882} for i in range(12)]}
    mp = tmp_path / "m.json"
    mp.write_text(json.dumps(man))
    man = h.load_manifest(str(mp), verify=False)
    arm = {"name": "a", "stages": {
        "detect": {"model": "claude-sonnet-4-6", "thinking": "none", "max_tokens": 10, "frames_per_call": 5},
        "timeline": {"model": "claude-sonnet-4-6", "thinking": "none", "max_tokens": 10, "frames_per_call": 6,
                     "images": "frame", "frames_key": "timeline_frames"}}}
    rows = h.plan_report({"arms": [arm]}, man, "basketball")
    assert [r["calls"] for r in rows] == [2, 2]
    empty = tmp_path / "e.jsonl"
    empty.write_text("")
    res = h.run_arm(arm, man, sport="basketball", mode="dry-run", store=h.RecordedStore(str(empty)),
                    raw_dir=str(tmp_path / "raw"))
    tl = [c for c in res["calls"] if c["stage"] == "timeline"]
    assert tl[1]["window_start"] == 30.0 and tl[1]["window_end"] == 60.0
    bad = dict(arm, stages={"timeline": dict(arm["stages"]["timeline"], frames_key="nope")})
    with pytest.raises(h.HarnessError):
        h.plan_report({"arms": [bad]}, man, "basketball")


def test_manifest_builder_round_trip(tmp_path, monkeypatch):
    from backend.evals.film_model_eval import manifest as mf
    pytest.importorskip("PIL")
    fx = synth.make_fixture(str(tmp_path / "fx"))
    root = os.path.dirname(fx["frames_dir"])
    out = str(tmp_path / "m.json")
    assert mf.main(["--root", root, "--frames", "frames/*.jpg", "--t-step", "2", "--film-id", "x",
                    "--sport", "basketball", "--out", out]) == 0
    assert mf.main(["--root", root, "--frames", "frames/f000[1-6].jpg", "--t-step", "5",
                    "--key", "timeline_frames", "--out", out, "--append"]) == 0
    monkeypatch.setenv(h.FRAMES_ENV, root)
    man = h.load_manifest(out, verify=True)
    assert len(man["frames"]) == 30 and len(man["timeline_frames"]) == 6
    assert man["frames"][0]["path"] == "frames/f0001.jpg" and man["frames"][0]["width"] == 1280
    assert man["timeline_frames"][1]["t_sec"] == 5.0 and man["film_id"] == "x"


def test_labeled_content_crop_labels(tmp_path):
    for n in ("f.jpg", "lo.jpg", "up.jpg"):
        (tmp_path / n).write_bytes(b"\xff\xd8" + n.encode())
    f = {"path": "f.jpg", "t_sec": 12.7, "crops": [{"path": "lo.jpg"}, {"path": "up.jpg"}]}
    out = h._labeled_content([f], {}, "detect", str(tmp_path))
    texts = [b["text"] for b in out if b["type"] == "text"]
    assert texts == ["Frame 1 (timestamp 12s):", "Frame 1 lower score/overlay crop:",
                     "Frame 1 upper score/overlay crop:"]
    assert [b["type"] for b in out] == ["text", "image", "text", "image", "text", "image"]
    tl = h._labeled_content([f], {}, "timeline", str(tmp_path))
    assert tl[0]["text"] == "Frame 1 (t=12s):" and len(tl) == 5
