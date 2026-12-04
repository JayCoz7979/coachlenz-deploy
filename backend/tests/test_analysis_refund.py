"""Finding #4 (refund-on-failure): a detection run that errors or dead-letters
must reverse the coach's usage charge (linked by job_id), so they are never
billed for analysis that didn't deliver."""
import asyncio
import inspect

import backend.workers.worker_ai_detect as w


class _FakeResult:
    def scalar_one_or_none(self):
        return None


class _FakeSession:
    def __init__(self, sink):
        self._sink = sink

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, stmt):
        self._sink.append(stmt)
        return _FakeResult()

    async def commit(self):
        pass


def test_refund_issues_a_delete_for_the_job(monkeypatch):
    executed = []
    monkeypatch.setattr(w, "AsyncSessionLocal", lambda: _FakeSession(executed))
    asyncio.run(w.AiDetectWorker()._refund_usage("job-123"))
    # Reverses BOTH the usage charge and the analysis credit: the DELETE runs first,
    # then a credit-refund lookup (a no-op when no credit was spent, as here).
    assert executed[0].__class__.__name__ == "Delete"  # DELETE FROM analysis_usage ...
    assert any(s.__class__.__name__ == "Select" for s in executed)  # credit refund lookup


def test_refund_is_noop_without_a_job_id(monkeypatch):
    def _boom():
        raise AssertionError("must not open a session when job_id is None")
    monkeypatch.setattr(w, "AsyncSessionLocal", _boom)
    asyncio.run(w.AiDetectWorker()._refund_usage(None))  # returns early, no session


def test_dead_letter_refunds_the_job(monkeypatch):
    worker = w.AiDetectWorker()
    refunded = []

    async def _fake_refund(jid):
        refunded.append(jid)

    monkeypatch.setattr(worker, "_refund_usage", _fake_refund)
    monkeypatch.setattr(w, "AsyncSessionLocal", lambda: _FakeSession([]))
    asyncio.run(worker.on_dead_letter({"_job_id": "j1", "game_id": "g1"}, "gave up"))
    assert refunded == ["j1"]


def test_trigger_links_usage_to_its_job():
    import backend.routers.ai_detect as ai
    src = inspect.getsource(ai.trigger_auto_detect)
    assert "await db.flush()" in src        # job.id assigned before the usage insert
    assert "job_id=job.id" in src           # usage row carries the link for refunds


def test_failure_path_refunds_before_reraise():
    src = inspect.getsource(w.AiDetectWorker._detect_plays)
    # the except block refunds, then re-raises so base.py marks the job errored
    assert "_refund_usage(job_id)" in src


def test_zero_frames_and_all_batches_failed_are_refunded():
    # A run that analyzed nothing must not return as a success. Both cases raise,
    # and the except block above refunds the credit.
    assert w.refund_decision(extracted_frames=0, failed_batches=0, total_batches=0) == "zero_frames"
    assert w.refund_decision(extracted_frames=100, failed_batches=8, total_batches=8) == "all_batches_failed"
    # Fewer than or equal to half the windows failed: keep the charge.
    assert w.refund_decision(extracted_frames=100, failed_batches=3, total_batches=8) is None
    assert w.refund_decision(extracted_frames=100, failed_batches=0, total_batches=8) is None

    src = inspect.getsource(w.AiDetectWorker._detect_plays)
    assert src.count("refund_decision(") >= 2
    assert "No frames extracted; refunding the analysis credit" in src
    assert "All {len(batches)} analysis batches failed; refunding the analysis credit" in src
    # Both branches raise into the refund path instead of returning a success.
    for needle in ("No frames extracted; refunding the analysis credit",
                   "All {len(batches)} analysis batches failed; refunding the analysis credit"):
        idx = src.index(needle)
        assert "raise RuntimeError" in src[max(0, idx - 80):idx + len(needle) + 80]


def test_f5_majority_failed_windows_are_refunded():
    """Jason, 11:43 PM CT Dec 3: full refund when more than half the windows fail.

    50% or fewer failed keeps the charge. All-failed and zero-frames still refund.
    """
    # More than half failed: refund.
    assert w.refund_decision(extracted_frames=100, failed_batches=249, total_batches=250) == "majority_batches_failed"
    assert w.refund_decision(extracted_frames=100, failed_batches=126, total_batches=250) == "majority_batches_failed"
    # Exactly half, or fewer, or none: keep the charge.
    assert w.refund_decision(extracted_frames=100, failed_batches=125, total_batches=250) is None
    assert w.refund_decision(extracted_frames=100, failed_batches=0, total_batches=250) is None
    # Unchanged: every window failed, and zero frames.
    assert w.refund_decision(extracted_frames=100, failed_batches=250, total_batches=250) == "all_batches_failed"
    assert w.refund_decision(extracted_frames=0, failed_batches=0, total_batches=0) == "zero_frames"

    src = inspect.getsource(w.AiDetectWorker._detect_plays)
    assert "refunding the analysis credit" in src
    assert "{failed_batches} of {len(batches)} analysis batches failed" in src
