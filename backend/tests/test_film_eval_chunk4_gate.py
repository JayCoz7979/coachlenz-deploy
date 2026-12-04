"""Chunk 4, focus item 4: every production model caller sits behind the settings gate.

Boot path: config.Settings with a bad new model id still boots and records the
problem in model_tiering.STARTUP_PROBLEM. Every model caller then refuses before
it sends anything: the detect worker and report prose (chunk 3), and now the
live game report, report chat, the operator agent loop, the structured account
summary and suggest_tags. With good settings the gate does nothing and those
callers send the same request as before.

Finding H3: ANTHROPIC_MODEL and DETECT_SCOREBOARD_MODEL existed at 5b14dc8, so an
id production already holds there is a warning, never a refusal.

No network: every client is a recorder that fails the test if it is called while
refused. CI uses the dummy key test-anthropic-key.
"""
import ast
import asyncio
import pathlib
from types import SimpleNamespace

import pytest

from backend import config
from backend.services import live_game_report, model_tiering as mt, report_chat, report_writer
from backend.agent import loop as agent_loop, structured

BACKEND = pathlib.Path(__file__).resolve().parents[1]


class _Recorder:
    def __init__(self, text="[]", stop_reason="end_turn"):
        self.calls = []
        self.messages = self
        self._text = text
        self._stop = stop_reason

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self._text)],
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1,
                                                     cache_creation_input_tokens=0,
                                                     cache_read_input_tokens=0),
                               stop_reason=self._stop)


@pytest.fixture
def gate_state():
    saved = (mt.STARTUP_PROBLEM, list(mt.LEGACY_WARNINGS))
    yield
    mt.STARTUP_PROBLEM = saved[0]
    mt.LEGACY_WARNINGS[:] = saved[1]


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_boot_with_a_bad_new_id_starts_and_records_the_problem(gate_state):
    s = config.Settings(DETECT_MODEL_ID="claude-made-up-1")     # must not raise
    assert s.DETECT_MODEL_ID == "claude-made-up-1"
    assert mt.STARTUP_PROBLEM and "DETECT_MODEL_ID" in mt.STARTUP_PROBLEM
    with pytest.raises(mt.ModelConfigError):
        mt.require_ready("test")


def test_boot_with_shipped_defaults_has_no_problem_and_no_warning(gate_state):
    config.Settings()
    assert mt.STARTUP_PROBLEM is None
    assert mt.LEGACY_WARNINGS == []
    mt.require_ready("test")          # does nothing


@pytest.mark.parametrize("name", ["ANTHROPIC_MODEL", "DETECT_SCOREBOARD_MODEL"])
def test_boot_with_a_legacy_id_warns_and_refuses_nothing(gate_state, name):
    # .planning/PROJECT.md line 56 says production once pinned claude-sonnet-4-5.
    config.Settings(**{name: "claude-sonnet-4-5"})
    assert mt.STARTUP_PROBLEM is None
    assert len(mt.LEGACY_WARNINGS) == 1 and name in mt.LEGACY_WARNINGS[0]
    mt.require_ready("test")


def test_legacy_ids_pass_through_resolve_run_models_with_flags_off():
    s = SimpleNamespace(ANTHROPIC_MODEL="claude-sonnet-4-5", DETECT_SCOREBOARD_MODEL="claude-sonnet-4-5",
                        REPORT_MODEL_ID="")
    run = mt.resolve_run_models(s, {})
    assert run["scoreboard_sonnet"] == "claude-sonnet-4-5"
    assert run["report"] == "claude-sonnet-4-5"
    # The report flag on sends REPORT_MODEL_NEXT_ID, which is still checked strictly.
    run = mt.resolve_run_models(s, {mt.FLAG_REPORT: True})
    assert run["report"] == "claude-sonnet-5-5"
    with pytest.raises(mt.ModelConfigError):
        mt.resolve_run_models(SimpleNamespace(REPORT_MODEL_ID="claude-made-up-1"), {})


def test_legacy_report_id_skips_the_thinking_check_but_report_model_id_does_not():
    # report_writer sends no thinking fields when the model is MODEL (ANTHROPIC_MODEL),
    # so a 5.x id there cannot fail on thinking. REPORT_MODEL_ID does get the fields.
    assert mt.validate_settings(SimpleNamespace(ANTHROPIC_MODEL="claude-opus-5-5")) == []
    with pytest.raises(mt.ModelConfigError):
        mt.validate_settings(SimpleNamespace(REPORT_MODEL_ID="claude-opus-5-5"))


def _play(**kw):
    base = dict(event_type="play", side="offense", play_type="run", down=1, distance=10,
                field_position="OWN 30", formation=None, result=None, yards_gained=4,
                coverage=None, blitz=None, defensive_front=None, player=None, extra_data={})
    base.update(kw)
    return SimpleNamespace(**base)


def _refused(monkeypatch):
    # Production keeps STARTUP_PROBLEM and the settings in step; so do the tests.
    monkeypatch.setattr(config.settings, "DETECT_MODEL_ID", "claude-made-up-1")
    mt.STARTUP_PROBLEM = "DETECT_MODEL_ID='claude-made-up-1' is not an allowed production model"
    rec = _Recorder()
    monkeypatch.setattr(report_chat, "client", rec)
    monkeypatch.setattr(report_writer, "client", rec)
    monkeypatch.setattr(live_game_report, "client", rec)
    return rec


def test_report_chat_refuses(gate_state, monkeypatch):
    rec = _refused(monkeypatch)
    with pytest.raises(mt.ModelConfigError):
        _run(report_chat.answer_question(report_context="ctx", cutups=[], history=[], question="q"))
    assert rec.calls == []


def test_suggest_tags_refuses(gate_state, monkeypatch):
    rec = _refused(monkeypatch)
    with pytest.raises(mt.ModelConfigError):
        _run(report_writer.suggest_tags("a pick and roll"))
    assert rec.calls == []


def test_live_game_report_refuses(gate_state, monkeypatch):
    rec = _refused(monkeypatch)
    with pytest.raises(mt.ModelConfigError):
        _run(live_game_report.generate_live_game_sections(
            sport="football", events=[_play(), _play(play_type="pass"), _play()],
            params={"scope": "full"}, tendency_summary={}))
    assert rec.calls == []


def test_report_prose_refuses(gate_state, monkeypatch):
    rec = _refused(monkeypatch)
    with pytest.raises(mt.ModelConfigError):
        _run(report_writer._create_report_message(system="s", prompt="p", max_tokens=10,
                                                  report_next=False))
    assert rec.calls == []


def _no_sdk(monkeypatch):
    import anthropic

    def boom(*a, **k):
        raise AssertionError("no client may be built while refused")
    monkeypatch.setattr(anthropic, "AsyncAnthropic", boom)


def test_agent_loop_refuses_with_an_honest_error(gate_state, monkeypatch):
    _refused(monkeypatch)
    _no_sdk(monkeypatch)
    out = _run(agent_loop.run_agent(None, "how are accounts doing?", is_admin=True))
    assert out["final_text"] is None and out["action_log"] == []
    assert "refused" in out["error"] and "DETECT_MODEL_ID" in out["error"]


def test_structured_summary_refuses_without_raising(gate_state, monkeypatch):
    _refused(monkeypatch)
    calls = []

    class _Client:
        def __init__(self, **k):
            self.messages = self

        async def create(self, **k):
            calls.append(k)

    import anthropic
    monkeypatch.setattr(anthropic, "AsyncAnthropic", _Client)
    out = _run(structured.summarize_account_health({"x": 1}))
    assert out["ok"] is False and "refused" in out["error"]
    assert calls == []


def test_gate_open_sends_the_same_requests_as_before(gate_state, monkeypatch):
    mt.STARTUP_PROBLEM = None
    rec = _Recorder(text='["a", "b"]')
    monkeypatch.setattr(report_chat, "client", rec)
    monkeypatch.setattr(report_writer, "client", rec)
    assert _run(report_writer.suggest_tags("a pick and roll")) == ["a", "b"]
    assert rec.calls[0] == {
        "model": report_writer.MODEL, "max_tokens": 200,
        "messages": [{"role": "user", "content": "Suggest 3-5 short tags for this football/sports "
                                                 "play: a pick and roll. Return only a JSON array "
                                                 "of strings."}]}
    _run(report_chat.answer_question(report_context="ctx", cutups=[], history=[], question="q"))
    sent = rec.calls[1]
    assert sent["model"] == report_chat.MODEL and sent["max_tokens"] == 700
    assert sorted(sent) == ["max_tokens", "messages", "model", "system"]


def _calls_model(path: pathlib.Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in ("create", "stream") \
                and isinstance(node.func.value, ast.Attribute) \
                and node.func.value.attr in ("messages", "batches"):
            return True
    return False


def test_every_production_model_caller_is_gated():
    """A new model call site must use the gate too (or be added here on purpose)."""
    callers = []
    for p in BACKEND.rglob("*.py"):
        rel = p.relative_to(BACKEND).as_posix()
        if rel.startswith(("tests/", "evals/")):
            continue
        if _calls_model(p):
            callers.append(rel)
            src = p.read_text(encoding="utf-8")
            assert ("require_ready(" in src or "require_valid_settings(" in src), rel
    assert sorted(callers) == sorted([
        "agent/loop.py", "agent/structured.py", "services/live_game_report.py",
        "services/report_chat.py", "services/report_writer.py", "workers/worker_ai_detect.py"])


def test_v3_report_prompts_stay_eval_only():
    """Focus item 6: nothing outside backend/evals reads the v3 report prompts.

    Production reports use report_writer's own prompt (plus computed_stats.prompt_block
    when report_computed_stats is on). The v3 prompts under film_report_eval/prompts are
    for the eval only until a live report eval passes.
    """
    prompts = BACKEND / "evals" / "film_report_eval" / "prompts"
    names = [p.name for p in prompts.iterdir()]
    assert names, "v3 prompts moved; update this test"
    # Long lines of each v3 prompt, to catch a copy pasted into production code.
    lines = []
    for p in prompts.glob("*_v3.txt"):
        lines += [ln.strip() for ln in p.read_text(encoding="utf-8").splitlines() if len(ln.strip()) > 60]
    assert lines
    for p in BACKEND.rglob("*.py"):
        rel = p.relative_to(BACKEND).as_posix()
        if rel.startswith(("tests/", "evals/")):
            continue
        src = p.read_text(encoding="utf-8")
        assert "film_report_eval" not in src, rel
        for n in names:
            assert n not in src, (rel, n)
        for ln in lines:
            assert ln not in src, (rel, ln[:60])


def test_report_prose_logs_truncation(gate_state, monkeypatch, caplog):
    mt.STARTUP_PROBLEM = None
    monkeypatch.setattr(report_writer, "client", _Recorder(stop_reason="max_tokens"))
    with caplog.at_level("WARNING"):
        _run(report_writer._create_report_message(system="s", prompt="p", max_tokens=10,
                                                  report_next=False))
    assert any("hit max_tokens" in r.getMessage() for r in caplog.records)
    caplog.clear()
    monkeypatch.setattr(report_writer, "client", _Recorder())
    with caplog.at_level("WARNING"):
        _run(report_writer._create_report_message(system="s", prompt="p", max_tokens=10,
                                                  report_next=False))
    assert not any("hit max_tokens" in r.getMessage() for r in caplog.records)
