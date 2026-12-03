"""Dead-time skip: the local motion scorer distinguishes static windows from action,
and FAILS SAFE (+inf = keep) so a scoring error never drops a real basketball window."""
import os
import tempfile

from backend.config import settings
from backend.workers.worker_ai_detect import AiDetectWorker


def _jpg(dir_, name, color):
    from PIL import Image
    p = os.path.join(dir_, name)
    Image.new("RGB", (80, 80), color).save(p, "JPEG")
    return (p, 0.0)


def test_static_window_scores_low_action_scores_high():
    with tempfile.TemporaryDirectory() as d:
        static = [_jpg(d, f"s{i}.jpg", (120, 120, 120)) for i in range(4)]        # identical frames
        action = [_jpg(d, "a0.jpg", (0, 0, 0)), _jpg(d, "a1.jpg", (255, 255, 255)),
                  _jpg(d, "a2.jpg", (0, 0, 0)), _jpg(d, "a3.jpg", (255, 255, 255))]  # flipping
        s_static = AiDetectWorker._batch_motion_score(static)
        s_action = AiDetectWorker._batch_motion_score(action)
        assert s_static < 1.0          # near-zero motion
        assert s_action > 100.0        # big frame-to-frame change
        assert s_static < s_action


def test_unscorable_batch_fails_safe_to_inf():
    # Missing file / too few frames -> +inf so the window is KEPT, never skipped.
    assert AiDetectWorker._batch_motion_score([("/no/such/frame.jpg", 0.0)]) == float("inf")
    assert AiDetectWorker._batch_motion_score([]) == float("inf")


def test_flag_defaults_on():
    assert settings.DETECT_DEADTIME_SKIP is True
    assert settings.DETECT_DEADTIME_MOTION_MIN == 2.0


def test_deadtime_skip_runs_before_the_cap():
    """20 static windows then 240 action windows, cap 250.

    Skip-first keeps every action window (240, under the cap). Cap-first would
    thin all 260 windows down to 250, dropping some action, then discard the
    static ones that survived, so the kept set would not be exactly the action.
    """
    from backend.workers.worker_ai_detect import select_analysis_batches

    batches = list(range(260))

    def score(batch):
        return 0.0 if batch < 20 else 10.0

    kept, stats = select_analysis_batches(
        batches, cap=250, skip_deadtime=True, motion_min=2.0, score_fn=score)
    assert kept == list(range(20, 260))
    assert stats["skipped_static"] == 20
    assert stats["after_skip"] == 240
    assert stats["capped"] is False


def test_cap_thins_only_the_windows_deadtime_kept():
    """100 static + 300 action, cap 250. Static windows are gone before the cap,
    and the 250 that remain are all action."""
    from backend.workers.worker_ai_detect import select_analysis_batches

    batches = list(range(400))

    def score(batch):
        return 0.0 if batch < 100 else 50.0

    kept, stats = select_analysis_batches(
        batches, cap=250, skip_deadtime=True, motion_min=2.0, score_fn=score)
    assert stats["skipped_static"] == 100
    assert stats["after_skip"] == 300
    assert len(kept) == 250
    assert all(batch >= 100 for batch in kept)
    assert stats["capped"] is True


def test_full_coverage_does_not_skip_dead_time():
    from backend.workers.worker_ai_detect import select_analysis_batches

    batches = list(range(30))

    def score(batch):
        return 0.0 if batch < 10 else 10.0

    kept, stats = select_analysis_batches(
        batches, cap=5, full_coverage=True, skip_deadtime=True, motion_min=2.0, score_fn=score)
    assert kept == batches
    assert stats["skipped_static"] == 0
    assert stats["capped"] is False


def test_deadtime_skip_never_drops_every_window():
    from backend.workers.worker_ai_detect import select_analysis_batches

    def always_static(_batch):
        return 0.0

    kept, stats = select_analysis_batches(
        [1, 2, 3], cap=250, skip_deadtime=True, motion_min=2.0, score_fn=always_static)
    assert kept == [1, 2, 3]
    assert stats["skipped_static"] == 0
