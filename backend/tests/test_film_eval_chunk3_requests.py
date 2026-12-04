"""Chunk 3 request sites: flags off must send today's bytes (Malcolm addendum 2).

``capture()`` builds every detection-side request that chunk 3 touches, with
fake frames and a fake client, and returns a SHA-256 of each request's JSON.
The GOLDEN hashes below were made by running this same ``capture()`` against
the chunk 2 tree (commit b8f5384, before any chunk 3 change). A flags-off run
of the chunk 3 tree must give the same hashes, so the requests are byte for
byte what production sends today. If a later, intended change to a prompt or
request moves a hash, re-run capture on the tree before that change and
update GOLDEN in the same commit.

No network and no game film: the client is a recorder, frames are tiny fake
image blocks, and the Anthropic client class is replaced while capture runs.
CI uses the dummy key test-anthropic-key.
"""
import asyncio
import hashlib
import json
from types import SimpleNamespace

from backend.config import settings
from backend.services import model_tiering as mt
from backend.workers import worker_ai_detect as w

GOLDEN = {}  # filled in below from the chunk 2 tree

BATCH = [(f"/synthetic/frame{i}.jpg", 12 * i) for i in range(5)]


def _digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _usage():
    return SimpleNamespace(input_tokens=10, output_tokens=5,
                           cache_creation_input_tokens=0, cache_read_input_tokens=0)


DETECT_REPLY = {"plays": [
    {"frame": 2, "side": "offense", "event_type": "shot", "shot_zone": "Paint",
     "result": None, "confidence": 0.4, "player": "12"},
    {"frame": 4, "side": "defense", "event_type": "shot", "shot_zone": "Corner 3",
     "result": "Missed", "confidence": 0.5, "player": "3"},
], "score_reads": []}


class _Recorder:
    def __init__(self, detect_reply=None):
        self.calls = []
        self.messages = self
        self._detect_reply = detect_reply if detect_reply is not None else DETECT_REPLY

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("max_tokens") == 512 or "Re-check" in json.dumps(kwargs.get("messages")):
            text = json.dumps({"results": [{"i": 0, "result": "Made"}]})
        elif kwargs.get("max_tokens") == 1024:
            text = json.dumps({"verdict": "confirm", "confidence": 0.8})
        else:
            text = json.dumps(self._detect_reply)
        return SimpleNamespace(usage=_usage(), stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=text)])

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _worker(attrs=None):
    worker = w.AiDetectWorker()
    worker._usage = {}
    worker._team_context = "TEAM COLORS: home white, away navy.\n"
    worker._run_models = mt.resolve_run_models(settings, {k: False for k in mt.NEXT_FLAGS})
    worker._multipass = False
    worker._bb_score_reads = []
    worker._frame_blocks = lambda path, i: [{"type": "image", "source": {
        "type": "base64", "media_type": "image/jpeg", "data": f"SYNTHETIC{i}"}}]
    for k, v in (attrs or {}).items():
        setattr(worker, k, v)
    return worker


def _with_settings(values, fn):
    old = {k: getattr(settings, k, None) for k in values}
    try:
        for k, v in values.items():
            setattr(settings, k, v)
        return fn()
    finally:
        for k, v in old.items():
            setattr(settings, k, v)


def capture(attrs=None, extra_settings=None, raw=False):
    """Every chunk 3 request site, built with ``attrs`` set on the worker.

    Returns {site: sha256}, or {site: request} when ``raw`` is true.
    """
    import anthropic
    out = {}

    def run():
        # 1. Fast-path Batch requests (detect), basketball with and without the
        #    made/miss re-check, and football.
        for verify in (False, True):
            def one(verify=verify):
                worker = _worker(attrs)
                return worker._fast_detect_request(BATCH, "basketball", "detect-0000")
            out[f"batch_detect_bb_verify{int(verify)}"] = _with_settings(
                {"DETECT_FAST_RESULT_VERIFY": verify}, one)
        out["batch_detect_fb"] = _worker(attrs)._fast_detect_request(BATCH, "football", "detect-0000")

        # 2. Batch made/miss verify requests.
        worker = _worker(attrs)
        sent = []

        async def fake_collect(client, requests):
            sent.extend(requests)
            return {}
        worker._collect_message_batch = fake_collect
        plays = json.loads(json.dumps(DETECT_REPLY["plays"]))
        _with_settings({"DETECT_FAST_RESULT_VERIFY": True},
                       lambda: asyncio.run(worker._batch_fast_verify(None, [BATCH], [plays])))
        out["batch_verify_bb"] = sent

        # 3. Live detect + live made/miss verify (basketball), live football detect.
        for sport in ("basketball", "football"):
            rec = _Recorder()
            orig = anthropic.AsyncAnthropic
            anthropic.AsyncAnthropic = lambda **kw: rec
            try:
                worker = _worker(attrs)
                _with_settings({"DETECT_FAST_RESULT_VERIFY": True, "ANTHROPIC_API_KEY": "test-anthropic-key"},
                               lambda: asyncio.run(worker._analyze_batch(BATCH, 0, 1, sport=sport)))
            finally:
                anthropic.AsyncAnthropic = orig
            out[f"live_{sport}"] = rec.calls

        # 4. Deep basketball: detect + Opus verify.
        rec = _Recorder()
        worker = _worker(attrs)
        asyncio.run(worker._analyze_batch_basketball_deep(rec, BATCH, 0))
        out["deep_basketball"] = rec.calls

    _with_settings(extra_settings or {}, run)
    if raw:
        return out
    return {k: _digest(v) for k, v in out.items()}


GOLDEN.update({
    "batch_detect_bb_verify0": "a06c182ecf6b0840b2602993681028e25e8f29180330e89a0028f69f223ef2c0",
    "batch_detect_bb_verify1": "eb1df1c1e749f09e7f73838312a961e1b1fe99806a0ff52cc2fd7fd2bf6841e2",
    "batch_detect_fb": "1f9fb930b3949abe0f62c2d31a9083bb38d4ecf8b21d92261689176be455755e",
    "batch_verify_bb": "bf1d5f60d781f73f769cb1a232ee4762e7ed73c765a440d5cd912b7115a91487",
    "deep_basketball": "ce8ccd4a016f7f756e2f6aea4252bbc9337dd063c5764870d443cd8b19b7b7a6",
    "live_basketball": "1f77a884e091606de1353c68d5381ca5c20bc83ca2fba71cec422b6918535478",
    "live_football": "8f018848cab4b7b88ca8ff1eebf026162ae7434fc2dc30750f9a7047121d3280",
})


def test_flags_off_requests_are_byte_identical_to_chunk_2():
    assert GOLDEN, "golden hashes missing"
    assert capture() == GOLDEN
    # The three flags read as off, set explicitly, give the same bytes too.
    off = {"_compact_json": False, "_verify_shared_prefix": False}
    assert capture(off, {"DETECT_BATCH_CACHE_TTL": "5m"}) == GOLDEN


def test_shipped_defaults_keep_the_new_flags_off():
    from backend.services import feature_flags as ff
    assert settings.DETECT_COMPACT_JSON is False
    assert settings.DETECT_VERIFY_SHARED_PREFIX is False
    assert settings.REPORT_COMPUTED_STATS is False
    assert settings.DETECT_BATCH_CACHE_TTL == "5m"
    for key, attr in (("detect_compact_json", "DETECT_COMPACT_JSON"),
                      ("detect_verify_shared_prefix", "DETECT_VERIFY_SHARED_PREFIX"),
                      ("report_computed_stats", "REPORT_COMPUTED_STATS")):
        assert ff.FLAGS[key]["env_default"] == attr
        assert ff.FLAGS[key]["category"] == "Analysis cost"
        assert ff.env_default(key) is False


def _system_text(req):
    return "".join(b["text"] for b in req["system"])


def test_compact_on_adds_the_addendum_after_the_unchanged_prompt_and_decodes():
    from backend.services import compact_detect
    raw = capture({"_compact_json": True}, raw=True)
    sys_text = _system_text(raw["batch_detect_bb_verify0"]["params"])
    assert sys_text.startswith("TEAM COLORS: home white, away navy.\n" + w.DETECTION_PROMPT_BASKETBALL)
    assert sys_text.endswith(compact_detect.addendum("basketball"))
    fb = _system_text(raw["batch_detect_fb"]["params"])
    assert fb.endswith(compact_detect.addendum("football"))
    # Only the system text changes; the frames are the same blocks.
    base = capture(raw=True)
    assert (raw["batch_detect_bb_verify1"]["params"]["messages"]
            == base["batch_detect_bb_verify1"]["params"]["messages"])

    # A compact reply decodes to the verbose play list the rest of the worker reads.
    # A real verbose reply writes every template key, so compare against that form.
    compact_reply = compact_detect.encode(DETECT_REPLY, "basketball")
    full_verbose = compact_detect.decode(compact_reply, "basketball")
    assert compact_detect.encode(full_verbose, "basketball") == compact_reply
    rec = _Recorder(detect_reply=compact_reply)
    worker = _worker({"_compact_json": True})
    plays = asyncio.run(worker._analyze_batch_basketball_deep(rec, BATCH, 0))
    rec2 = _Recorder(detect_reply=full_verbose)
    worker2 = _worker()
    plays2 = asyncio.run(worker2._analyze_batch_basketball_deep(rec2, BATCH, 0))
    assert plays == plays2


def test_shared_prefix_on_reuses_the_detect_system_and_keeps_verify_words():
    raw = capture({"_verify_shared_prefix": True}, raw=True)
    detect_call, verify_call = raw["live_basketball"][0], raw["live_basketball"][1]
    assert verify_call["system"] == detect_call["system"]
    tail = verify_call["messages"][0]["content"][-1]["text"]
    assert tail.startswith(w.RESULT_VERIFY_PROMPT_BB + "\n\nRe-check made/miss")
    # Frames (everything before the tail) are the same cached blocks as detect.
    assert verify_call["messages"][0]["content"][:-1] == detect_call["messages"][0]["content"]
    batch_verify = raw["batch_verify_bb"][0]["params"]
    batch_detect = capture({"_verify_shared_prefix": True}, {"DETECT_FAST_RESULT_VERIFY": True}, raw=True)
    assert batch_verify["system"] == batch_detect["batch_detect_bb_verify1"]["params"]["system"]
    # Football and deep paths do not change.
    base = capture()
    on = capture({"_verify_shared_prefix": True})
    for site in ("batch_detect_fb", "live_football", "deep_basketball",
                 "batch_detect_bb_verify0", "batch_detect_bb_verify1"):
        assert on[site] == base[site]


def test_one_hour_ttl_marks_every_batch_breakpoint_and_leaves_live_alone():
    raw = capture(extra_settings={"DETECT_BATCH_CACHE_TTL": "1h"}, raw=True)
    marks = []

    def walk(o):
        if isinstance(o, dict):
            if "cache_control" in o:
                marks.append(o["cache_control"])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk([raw["batch_detect_bb_verify1"], raw["batch_detect_fb"], raw["batch_verify_bb"]])
    assert marks and all(m == {"type": "ephemeral", "ttl": "1h"} for m in marks)
    base = capture()
    on = capture(extra_settings={"DETECT_BATCH_CACHE_TTL": "1h"})
    for site in ("live_basketball", "live_football", "deep_basketball"):
        assert on[site] == base[site]
