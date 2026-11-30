"""Presigned-URL redaction + short internal worker TTL. All URLs/secrets are fake."""
import asyncio
import inspect
import logging
import os
import re
import sys
import types

import pytest

from backend import log_redaction as lr
from backend.log_redaction import redact, redact_obj, redact_tail, RedactingFilter

SIG = "deadbeefFAKEsignature0123456789"
CRED = "FAKEKEY%2F20260101%2Fauto%2Fs3%2Faws4_request"
TOKEN = "FAKEsessiontoken"
QUERY = (f"X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential={CRED}&X-Amz-Date=20260101T000000Z"
         f"&X-Amz-Expires=7200&X-Amz-Security-Token={TOKEN}&X-Amz-SignedHeaders=host&X-Amz-Signature={SIG}")
URL = f"https://acct.r2.example.invalid/bucket/games/g1/film.mp4?{QUERY}"


def _clean(s):
    for secret in (SIG, CRED, TOKEN, "20260101T000000Z", "X-Amz-Expires=7200"):
        assert secret not in s, secret


def test_redact_url_keeps_host_and_path():
    out = redact(f"failed opening {URL} (403)")
    _clean(out)
    assert "acct.r2.example.invalid/bucket/games/g1/film.mp4?[redacted]" in out
    assert "403" in out


def test_redact_truncated_orphan_params():
    tail = (URL)[-120:]  # URL cut mid-way: scheme and host are gone
    _clean(redact(tail))


def test_log_line_redacted_via_filter(caplog):
    lr.install_log_redaction()
    log = logging.getLogger("t.redact")
    with caplog.at_level(logging.ERROR):
        log.error("window FAILED err=%s", URL)
        log.error(f"fstring {URL}")
    assert caplog.records
    for r in caplog.records:
        _clean(r.getMessage())


def test_filter_scrubs_exc_text():
    rec = logging.LogRecord("x", logging.ERROR, "f", 1, "boom", (), None)
    try:
        raise RuntimeError(f"open {URL}")
    except RuntimeError:
        rec.exc_info = sys.exc_info()
    RedactingFilter().filter(rec)
    _clean(rec.exc_text)


def test_stderr_redacted_before_truncation():
    stderr = ("x" * 500) + f"\n[https @ 0x1] HTTP error 403 for {URL}\n"
    out = redact_tail(stderr, 300)
    _clean(out)
    assert len(out) <= 300


def test_redact_obj_nested():
    d = redact_obj({"ffmpeg_err": f"err {URL}", "n": 3, "l": [URL]})
    _clean(str(d))
    assert d["n"] == 3


def test_agent_log_detail_not_persisted_with_signed_query(monkeypatch):
    from backend.services import agent_log
    saved = []

    class FakeSession:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def add(self, row): saved.append(row)
        async def commit(self): pass

    monkeypatch.setattr(agent_log, "AsyncSessionLocal", lambda: FakeSession())
    diag = {"ffmpeg_err": f"bad {URL}", "windows_failed": 1}
    asyncio.run(agent_log.log_agent_action(
        action=f"a {URL}", reason=f"r {URL}", detail={"frame_count": 2, **diag}))
    assert saved
    _clean(str(saved[0].detail) + saved[0].action + saved[0].reason)


def test_exception_redacted_in_job_error_logger_and_sentry(monkeypatch, caplog):
    from backend.workers import base
    from backend import observability

    # Sentry: exception args scrubbed before capture; before_send scrubs events.
    monkeypatch.setattr(observability.settings, "SENTRY_DSN", "https://fake@example.invalid/1", raising=False)
    import contextlib
    monkeypatch.setattr(observability.sentry_sdk, "push_scope",
                        lambda: contextlib.nullcontext(types.SimpleNamespace(set_tag=lambda *a: None)),
                        raising=False)
    seen = []
    monkeypatch.setattr(observability.sentry_sdk, "capture_exception", lambda e: seen.append(str(e)))
    observability.capture(RuntimeError(f"ffprobe {URL}"))
    assert seen
    _clean(seen[0])
    ev = lr.scrub_sentry_event({"exception": {"values": [{"value": f"x {URL}"}]}})
    _clean(ev["exception"]["values"][0]["value"])

    # Job.error_message: BaseWorker uses redact(e) for the persisted value.
    src = inspect.getsource(base.BaseWorker._process_one)
    assert "error_message=redact(e)" in src and "str(e)" not in src
    _clean(redact(RuntimeError(f"x {URL}")))


# ── TTLs ──────────────────────────────────────────────────────────────────

def test_worker_ttl_constants_are_600():
    from backend.workers import worker_ai_detect as d, worker_ingest as i
    assert d.R2_WORKER_PRESIGN_TTL_SECONDS == 600
    assert i.R2_WORKER_PRESIGN_TTL_SECONDS == 600


def test_call_sites_use_constant_not_literals():
    from backend.workers import worker_ai_detect as d, worker_ingest as i
    ds, is_ = inspect.getsource(d), inspect.getsource(i)
    assert "expires_in=7200" not in ds and "expires_in=3600" not in is_
    assert "expires_in=R2_WORKER_PRESIGN_TTL_SECONDS" in ds
    assert "expires_in=R2_WORKER_PRESIGN_TTL_SECONDS" in inspect.getsource(i.IngestWorker._ingest_uploaded_file_inner)


def test_player_and_upload_ttls_unchanged():
    from backend.services import r2
    from backend.config import settings
    assert inspect.signature(r2.generate_presigned_download_url).parameters["expires_in"].default == 604800
    assert inspect.signature(r2.safe_download_url).parameters["expires_in"].default == 604800
    assert "ExpiresIn=3600" in inspect.getsource(r2)
    assert settings.R2_PRESIGNED_EXPIRY_SECONDS == 86400
    root = os.path.dirname(os.path.dirname(__file__))
    for rel in ("routers/games.py", "routers/clips.py", "routers/clip_playback.py"):
        p = os.path.join(root, rel)
        if os.path.exists(p):
            assert "R2_PRESIGNED_EXPIRY_SECONDS" not in open(p).read(), rel


# ── Fresh URL per ffmpeg/ffprobe call ─────────────────────────────────────

def test_detect_mints_fresh_600s_url_per_call(monkeypatch, tmp_path):
    from backend.workers import worker_ai_detect as d
    minted, used = [], []

    def fake_presign(key, expires_in=604800):
        u = f"https://h.invalid/{key}?X-Amz-Signature=FAKE{len(minted)}&X-Amz-Expires={expires_in}"
        minted.append((u, expires_in))
        return u

    class FakeProc:
        returncode = 0
        async def communicate(self):
            return b'{"format": {"duration": "900"}}', b""
        def kill(self): pass

    async def fake_exec(*cmd, **kw):
        used.append(next(c for c in cmd if str(c).startswith("https://")))
        return FakeProc()

    monkeypatch.setattr(d, "generate_presigned_download_url", fake_presign)
    monkeypatch.setattr(d.asyncio, "create_subprocess_exec", fake_exec)
    w = d.AiDetectWorker.__new__(d.AiDetectWorker)
    src = d._R2Source("games/g1/film.mp4")

    async def run():
        await w._probe_duration(src, 900)
        await w._extract_windows(src, 900.0, str(tmp_path))  # several 300s windows
        await w._extract_hires_frame(src, 12.0, str(tmp_path / "j.jpg"))  # jersey
        await w._extract_hires_frame(src, 40.0, str(tmp_path / "g.jpg"))  # grade

    asyncio.run(run())
    assert len(used) >= 6
    assert len(set(used)) == len(used), "a URL was reused across ffmpeg/ffprobe calls"
    assert len(minted) == len(used)
    assert all(ttl == 600 for _, ttl in minted)


def test_detect_extract_failure_logs_no_signature(monkeypatch, tmp_path, caplog):
    from backend.workers import worker_ai_detect as d

    class FakeProc:
        returncode = 1
        async def communicate(self):
            return b"", f"Error opening input {URL}: Server returned 403".encode()
        def kill(self): pass

    async def fake_exec(*cmd, **kw):
        return FakeProc()

    monkeypatch.setattr(d.asyncio, "create_subprocess_exec", fake_exec)
    w = d.AiDetectWorker.__new__(d.AiDetectWorker)
    with caplog.at_level(logging.ERROR):
        asyncio.run(w._extract_windows(URL, 400.0, str(tmp_path)))
    _clean(" ".join(r.getMessage() for r in caplog.records))
    _clean(str(w._extract_diag))
    assert w._extract_diag["windows_failed"] >= 1
