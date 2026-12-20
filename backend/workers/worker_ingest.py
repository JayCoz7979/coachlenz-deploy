import asyncio
import logging
import os
import signal
import subprocess
import tempfile
from backend.workers.base import BaseWorker
from backend.models.base import AsyncSessionLocal
from backend.models.game import Game
from backend.models.job import Job
from backend.services.r2 import generate_presigned_download_url, save_local_file, _use_local
from sqlalchemy import select, update, func

logger = logging.getLogger(__name__)

# Appended to a failed URL import's error so the coach knows the trial is intact.
TRIAL_REFUND_NOTE = "This import did not use your trial game."


def _friendly_download_error(raw: str) -> str:
    """Map a raw yt-dlp/ffmpeg download failure to a plain-English message a coach
    can act on. The technical detail is still logged; this is only what we SHOW.
    The most common real-world cause is an expired/private link (Hudl download links
    time out fast), so we lead the coach toward a fresh link or a direct upload."""
    r = (raw or "").lower()
    if any(s in r for s in ("403", "forbidden", "expired", "access denied", "signature", "token has expired")):
        return ("This film link looks expired or private. Links from Hudl and similar sites "
                "time out quickly, so reopen the film, copy a fresh link, and import again. "
                "Or use the Upload File tab, which never expires.")
    if any(s in r for s in ("sign in", "log in", "login required", "private video", "members-only",
                            "authentication", "cookies", "not authorized", "401")):
        return ("This film needs a sign-in we don't have. For Hudl, connect your Hudl account "
                "under Connected Accounts, or download the film and use the Upload File tab.")
    if any(s in r for s in ("404", "not found", "410", "no longer available", "removed")):
        return ("We couldn't find a film at that link. It may have been moved or deleted. "
                "Double-check the URL, or upload the file directly.")
    if any(s in r for s in ("500", "502", "503", "504", "server error", "bad gateway", "temporarily")):
        return ("The site hosting this film returned a temporary error. Wait a few minutes and "
                "try again, or upload the file directly.")
    if any(s in r for s in ("drm", "geo", "not available in your country", "region")):
        return ("This film is protected or region-locked and can't be imported by link. "
                "Download it and use the Upload File tab instead.")
    return ("We couldn't download the film from that link. The usual causes: the link expired "
            "(Hudl links do this fast), it's private, or the host is down. Grab a fresh link, "
            "or use the Upload File tab.")


class IngestWorker(BaseWorker):
    job_type = "ingest"

    async def handle(self, payload: dict) -> dict:
        game_id = payload["game_id"]
        source_url = payload.get("source_url")

        if source_url:
            return await self._ingest_from_url(game_id, source_url, payload.get("source_type", "generic"))
        else:
            return await self._ingest_uploaded_file(game_id)

    async def on_dead_letter(self, payload: dict, reason: str) -> None:
        """A crash mid-ingest (e.g. an OOM-killed ffmpeg on a huge file) kills the
        worker before handle()'s except can set status='error', leaving the game
        stuck in 'downloading'/'processing' forever with a spinner. When the job is
        finally given up on, mark the game failed — but never clobber a game that
        already finished ('ready') or already recorded an error. Mirrors the
        ReportsWorker dead-letter recovery."""
        game_id = payload.get("game_id")
        if not game_id:
            return
        async with AsyncSessionLocal() as db:
            game = await db.get(Game, game_id)
            if game is None or game.status in ("ready", "error"):
                return
            game.status = "error"
            game.error_message = (reason or "Film import failed after repeated attempts.")[:480]
            await db.commit()
        # A URL import that never stored film gives its trial slot back. An
        # uploaded file's game already has its film, so it is left alone.
        if payload.get("source_url"):
            await self._refund_failed_import(game_id)

    async def _ingest_uploaded_file(self, game_id: str) -> dict:
        try:
            return await self._ingest_uploaded_file_inner(game_id)
        except Exception as e:
            # Mirror the URL path: a corrupt upload or ffprobe failure must not
            # leave the game stuck mid-processing with nothing shown to the coach.
            async with AsyncSessionLocal() as db:
                await db.execute(
                    update(Game).where(Game.id == game_id).values(
                        status="error", error_message=str(e)[:480]
                    )
                )
                await db.commit()
            raise

    async def _ingest_uploaded_file_inner(self, game_id: str) -> dict:
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Game).where(Game.id == game_id))
            game = result.scalar_one_or_none()
            if not game:
                raise ValueError(f"Game {game_id} not found")
            if not game.r2_key:
                raise ValueError("Game has no R2 key — upload may not be complete yet")

        download_url = generate_presigned_download_url(game.r2_key, expires_in=3600)
        duration, width, height = await asyncio.to_thread(self._probe, download_url)
        self._log_resolution(game_id, "upload", width, height)

        async with AsyncSessionLocal() as db:
            # Don't clobber a good stored duration (e.g. the one captured client-side
            # at upload) with 0 when the ffprobe-over-R2 read fails — the stored value
            # is the detector's duration fallback, so preserve it on probe failure.
            vals = dict(status="ready", film_width=width, film_height=height)
            if duration and duration > 0:
                vals["duration_seconds"] = int(duration)
            await db.execute(
                update(Game).where(Game.id == game_id).values(**vals)
            )
            # Auto-chain detection so an uploaded game analyzes itself end-to-end
            # (upload -> ingest -> ready -> multi-pass detection) with no extra click.
            db.add(Job(
                organization_id=game.organization_id,
                job_type="ai_detect",
                # Default auto-runs to the cheap single-pass engine; users opt into
                # the 3x-cost deep engine explicitly from the game page.
                payload={"game_id": str(game_id), "dry_run": False, "detection_mode": "fast"},
            ))
            await db.commit()

        return {"game_id": game_id, "duration_seconds": int(duration)}

    async def _ingest_from_url(self, game_id: str, source_url: str, source_type: str) -> dict:
        try:
            return await self._ingest_from_url_inner(game_id, source_url, source_type)
        except Exception as e:
            # Don't leave the game stuck in "downloading" — surface the failure.
            async with AsyncSessionLocal() as db:
                await db.execute(
                    update(Game).where(Game.id == game_id).values(
                        status="error", error_message=str(e)[:480]
                    )
                )
                await db.commit()
            # The film never arrived, so the import must not cost the trial
            # game (login-gated Hudl, expired link, dead host). handle()'s
            # failure is terminal for this job, so the slot cannot be refunded
            # and then used by a retry of the same import.
            await self._refund_failed_import(game_id)
            raise

    async def _refund_failed_import(self, game_id: str) -> None:
        """Refund the trial slot of a URL import that failed with no stored film.
        Never raises: the game is already marked failed, and a refund error must
        not hide the original import failure."""
        from backend.services.trial import refund_failed_import_slot
        try:
            async with AsyncSessionLocal() as db:
                refunded = await refund_failed_import_slot(db, game_id)
                if refunded:
                    await db.execute(
                        update(Game).where(Game.id == game_id).values(
                            error_message=func.concat(
                                func.coalesce(Game.error_message, ""),
                                " " + TRIAL_REFUND_NOTE,
                            )
                        )
                    )
                await db.commit()
            if refunded:
                logger.info(f"[ingest] game {game_id}: import failed, trial game slot refunded")
        except Exception as e:
            logger.warning(f"[ingest] game {game_id}: trial slot refund failed: {e}")

    async def _ingest_from_url_inner(self, game_id: str, source_url: str, source_type: str) -> dict:
        logger.info(f"[ingest] downloading {source_type} for game {game_id}")

        # SSRF guard, re-checked at the sink (defense in depth vs. a tampered job
        # payload or a future caller that skipped the API-boundary check).
        from backend.utils.url_guard import validate_public_http_url
        validate_public_http_url(source_url)

        async with AsyncSessionLocal() as db:
            await db.execute(update(Game).where(Game.id == game_id).values(status="downloading"))
            await db.commit()

        # Dropbox: force direct download
        if source_type == "dropbox":
            source_url = source_url.replace("?dl=0", "?dl=1").replace("www.dropbox.com", "dl.dropboxusercontent.com")

        with tempfile.TemporaryDirectory() as tmpdir:
            out_template = os.path.join(tmpdir, "video.%(ext)s")

            # Cookies (Netscape format) authenticate the download so YouTube serves
            # HD (720p/1080p) instead of throttling a datacenter IP to 360p — the
            # difference between readable and unreadable jersey numbers. Precedence:
            # the org's connected YouTube account (per-org, in-app) > global env.
            cookies_path = None
            cookies_content = ""
            if source_type == "youtube":
                cookies_content = await self._org_cookies(game_id, "youtube")
            if not cookies_content:
                cookies_content = os.environ.get("YOUTUBE_COOKIES", "").strip()
            if cookies_content:
                cookies_path = os.path.join(tmpdir, "cookies.txt")
                with open(cookies_path, "w", encoding="utf-8") as cf:
                    cf.write(cookies_content)
                logger.info(f"[ingest] game {game_id}: applying {source_type} cookies for HD auth")

            # A residential proxy routes the download through a non-datacenter IP,
            # which is the ONE server-side switch that gives every coach HD YouTube
            # with zero action on their part (YouTube throttles datacenter IPs to
            # 360p). Also applied to the Hudl browser capture below.
            proxy = os.environ.get("YTDLP_PROXY", "").strip()
            if proxy:
                logger.info(f"[ingest] game {game_id}: routing {source_type} through YTDLP_PROXY (residential IP)")

            base_cmd = [
                "yt-dlp",
                "--no-playlist",
                # HD-first: `-S res,fps` sorts candidates by resolution DESC so we take the
                # highest available (1080p when reachable) instead of the 360p combined
                # stream. The permissive `--format` still guarantees a download when only
                # low-res is reachable; the low-res flag then tells the coach the film is
                # too small for jersey reads (which is what starves EAGLE EYE).
                "--format", "bv*+ba/b",
                "-S", "res,fps,vcodec:h264,ext:mp4:m4a",
                "--merge-output-format", "mp4",
                "--output", out_template,
                "--no-warnings",
                "--quiet",
                "--retries", "5",
                "--fragment-retries", "10",
                "--socket-timeout", "30",
            ]
            if proxy:
                base_cmd += ["--proxy", proxy]

            # ── Hudl / NFHS: capture the stream with a headless browser ──────
            # These serve token-gated (non-DRM) HLS/MP4 that yt-dlp can't reach
            # directly. We drive Chromium to load the page, capture the stream
            # URL + session cookies, then download it.
            download_target = source_url
            # ── Hudl bulk-download / "Download" email link (NO account needed) ──
            # These wrap a pre-signed direct MP4 (vtemp.hudl.com) that any coach the
            # film was shared with can fetch without logging in. Unwrap it and take
            # the plain-download path — no browser, no cookies, no connected account.
            if source_type == "hudl":
                from backend.services.hudl_capture import (
                    unwrap_hudl_direct_url, _looks_like_direct_video,
                )
                # (a) Emailed Download/bulk wrapper -> unwrap to its pre-signed file.
                # (b) A directly-pasted Hudl direct file (vtemp/vg/vcloud.hudl.com or a
                #     video-extension URL) is ALREADY the file — download it as-is.
                # Both are the no-login path; keep this in lockstep with is_hudl_no_login().
                direct_url = unwrap_hudl_direct_url(source_url)
                if not direct_url and _looks_like_direct_video(source_url):
                    direct_url = source_url
                if direct_url:
                    validate_public_http_url(direct_url)  # SSRF re-check on the unwrapped target
                    download_target = direct_url
                    source_type = "generic"  # download it like any direct file
                    logger.info(
                        f"[ingest] game {game_id}: Hudl direct-file link — "
                        f"importing without login/capture"
                    )

            if source_type in ("hudl", "nfhs"):
                cookies_env = "NFHS_COOKIES" if source_type == "nfhs" else "HUDL_COOKIES"
                logger.info(f"[ingest] capturing {source_type} stream for game {game_id}")

                # Use the org's connected account login, if one exists.
                credentials = None
                try:
                    async with AsyncSessionLocal() as db:
                        from backend.models.source_connection import SourceConnection
                        from backend.services.encryption import decrypt_json
                        gres = await db.execute(select(Game).where(Game.id == game_id))
                        g = gres.scalar_one_or_none()
                        if g:
                            cres = await db.execute(
                                select(SourceConnection).where(
                                    SourceConnection.organization_id == g.organization_id,
                                    SourceConnection.provider == source_type,
                                )
                            )
                            conn = cres.scalar_one_or_none()
                            if conn:
                                credentials = decrypt_json(conn.encrypted_credentials)
                                logger.info(f"[ingest] using connected {source_type} account for capture")
                except Exception as e:
                    logger.warning(f"[ingest] could not load {source_type} connection: {e}")

                from backend.services.hudl_capture import capture_hudl_stream, HudlCaptureError
                try:
                    cap = await capture_hudl_stream(
                        source_url, timeout_s=90, cookies_env=cookies_env,
                        credentials=credentials, provider=source_type, proxy=proxy,
                    )
                except HudlCaptureError as e:
                    site = "NFHS Network" if source_type == "nfhs" else "Hudl"
                    raise ValueError(
                        f"Could not capture this {site} film: {e}. It likely requires "
                        f"a paid/login account — add your {site} login, or download the "
                        f"film and use Upload File instead."
                    )
                download_target = cap["manifest_url"]
                # Use the session cookies captured from the browser.
                cookies_path = os.path.join(tmpdir, "hudl_cookies.txt")
                with open(cookies_path, "w", encoding="utf-8") as cf:
                    cf.write(cap["cookies"])
                for hk, hv in cap["headers"].items():
                    base_cmd += ["--add-header", f"{hk}:{hv}"]

            if cookies_path:
                base_cmd += ["--cookies", cookies_path]

            # For YouTube, datacenter IPs frequently get "Requested format is not
            # available" because the default web client requires a PO token. We try
            # several player clients that often bypass this. Each attempt is a full
            # download try; we stop at the first success.
            if source_type == "youtube":
                client_attempts = [
                    ["--extractor-args", "youtube:player_client=tv,ios,web_safari"],
                    ["--extractor-args", "youtube:player_client=android,ios"],
                    ["--extractor-args", "youtube:player_client=web_safari"],
                    [],  # plain (works if cookies/proxy are set)
                ]
            else:
                client_attempts = [[]]

            proc = None
            last_error = "unknown error"
            for extra in client_attempts:
                # `--` terminates option parsing so a URL beginning with "-" can't
                # be misread by yt-dlp as a flag (argument injection).
                cmd = base_cmd + extra + ["--", download_target]
                try:
                    # Run yt-dlp OFF the event loop. This worker process shares one
                    # asyncio loop with the co-located AiDetectWorker; a synchronous
                    # subprocess.run (up to 1800s) here would freeze both workers'
                    # heartbeats and watchdogs and stall any in-flight detection —
                    # whose lock then goes stale and can be double-run by a replica.
                    proc = await asyncio.to_thread(
                        subprocess.run, cmd, capture_output=True, text=True, timeout=1800
                    )
                except subprocess.TimeoutExpired:
                    raise ValueError("Download timed out after 30 minutes")
                if proc.returncode == 0:
                    break
                last_error = (proc.stderr or proc.stdout or "unknown error").strip()
                logger.warning(f"[ingest] yt-dlp attempt failed ({extra}): {last_error[:200]}")

            if proc is None or proc.returncode != 0:
                # Raw yt-dlp detail was already logged above; show the coach a friendly,
                # actionable message (expired/private link, host down, etc.).
                raise ValueError(_friendly_download_error(last_error))

            video_file = None
            for fname in os.listdir(tmpdir):
                if fname.startswith("video."):
                    video_file = os.path.join(tmpdir, fname)
                    break

            if not video_file:
                raise ValueError("yt-dlp completed but produced no output file")

            file_size = os.path.getsize(video_file)
            ext = os.path.splitext(video_file)[1] or ".mp4"
            r2_key = f"games/{game_id}/film{ext}"

            duration, width, height = await asyncio.to_thread(self._probe, video_file)
            self._log_resolution(game_id, source_type, width, height)

            logger.info(f"[ingest] uploading {file_size} bytes for game {game_id}")
            async with AsyncSessionLocal() as db:
                await db.execute(update(Game).where(Game.id == game_id).values(status="processing"))
                await db.commit()

            if _use_local():
                with open(video_file, "rb") as f:
                    save_local_file(r2_key, f.read())
            else:
                import boto3
                from botocore.config import Config
                from backend.config import settings as cfg
                s3 = boto3.client(
                    "s3",
                    endpoint_url=f"https://{cfg.R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
                    aws_access_key_id=cfg.R2_ACCESS_KEY_ID,
                    aws_secret_access_key=cfg.R2_SECRET_ACCESS_KEY,
                    config=Config(signature_version="s3v4"),
                    region_name="auto",
                )
                s3.upload_file(video_file, cfg.R2_BUCKET_NAME, r2_key)

        async with AsyncSessionLocal() as db:
            # Preserve a good stored duration on probe failure (see upload path above);
            # it is the detector's fallback and must not be overwritten with 0.
            vals = dict(status="ready", r2_key=r2_key, file_size_bytes=file_size,
                        film_width=width, film_height=height)
            if duration and duration > 0:
                vals["duration_seconds"] = int(duration)
            await db.execute(
                update(Game).where(Game.id == game_id).values(**vals)
            )
            await db.commit()

        # Auto-queue AI play detection now that the film is ready
        await self._queue_ai_detect(game_id)

        logger.info(f"[ingest] game {game_id} ready, duration={int(duration)}s")
        return {"game_id": game_id, "duration_seconds": int(duration), "source_type": source_type}

    async def _queue_ai_detect(self, game_id: str) -> None:
        from backend.config import settings as cfg
        if not cfg.ANTHROPIC_API_KEY:
            logger.info(f"[ingest] skipping auto-detect for {game_id}: ANTHROPIC_API_KEY not set")
            return
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Game).where(Game.id == game_id))
            game = result.scalar_one_or_none()
            if not game:
                return
            job = Job(
                organization_id=game.organization_id,
                job_type="ai_detect",
                payload={"game_id": game_id},
            )
            db.add(job)
            await db.commit()
        logger.info(f"[ingest] auto-detect job queued for game {game_id}")

    async def _org_cookies(self, game_id: str, provider: str) -> str:
        """Return the game's org connected-account cookies for a provider (empty if
        none). Lets a coach paste YouTube/Hudl cookies in-app instead of a global env."""
        try:
            from backend.models.source_connection import SourceConnection
            from backend.services.encryption import decrypt_json
            async with AsyncSessionLocal() as db:
                gres = await db.execute(select(Game).where(Game.id == game_id))
                g = gres.scalar_one_or_none()
                if not g:
                    return ""
                cres = await db.execute(select(SourceConnection).where(
                    SourceConnection.organization_id == g.organization_id,
                    SourceConnection.provider == provider,
                ))
                conn = cres.scalar_one_or_none()
                if conn:
                    creds = decrypt_json(conn.encrypted_credentials)
                    return (creds.get("cookies") or "").strip()
        except Exception as e:
            logger.warning(f"[ingest] could not load {provider} connection: {e}")
        return ""

    HD_MIN_HEIGHT = 720  # below this, jersey-number reading is unreliable

    def _probe_duration(self, path_or_url: str) -> float:
        return self._probe(path_or_url)[0]

    def _probe(self, path_or_url: str) -> tuple:
        """Return (duration_seconds, width, height). Resolution drives the low-res
        flag: jersey reading is gated by pixels (a 360p number renders ~15px), so we
        record and surface it — the missing upstream piece EAGLE EYE can't fix."""
        try:
            import json
            probe = subprocess.run(
                ["ffprobe", "-v", "quiet", "-rw_timeout", "30000000", "-print_format", "json",
                 "-show_format", "-show_streams", path_or_url],
                capture_output=True, text=True, timeout=90,
            )
            info = json.loads(probe.stdout)
            from backend.utils.media import duration_from_probe
            # format.duration is empty on some containers (webm/mkv, some MP4/HLS);
            # fall back to the stream duration / DURATION tag so we never store 0 for a
            # perfectly good video.
            duration = duration_from_probe(info)
            w = h = None
            for s in info.get("streams", []):
                if s.get("codec_type") == "video" and s.get("width"):
                    w, h = int(s["width"]), int(s["height"])
                    break
            return duration, w, h
        except Exception:
            return 0.0, None, None

    def _log_resolution(self, game_id: str, source_type: str, width, height) -> None:
        """UATP transparency: record the ingested resolution and flag low-res film
        so a coach knows jersey reading is limited before trusting the numbers."""
        if not height:
            logger.warning(f"[ingest] game {game_id}: could not read film resolution")
            return
        low = height < self.HD_MIN_HEIGHT
        band = f"{width}x{height}"
        logger.info(f"[ingest] game {game_id} ({source_type}) resolution {band}"
                    + (f"  LOW-RES (<{self.HD_MIN_HEIGHT}p) — jersey reads limited" if low else "  (HD)"))
        try:
            from backend.services.agent_log import log_agent_action
            asyncio.create_task(log_agent_action(
                action="film_resolution",
                game_id=str(game_id),
                phase="ingest",
                reason=(f"Ingested film is {band}. "
                        + ("LOW-RES: jersey numbers render too small to read reliably — "
                           "re-ingest in 720p+ (HD) for player-level tracking." if low
                           else "HD: sufficient resolution for jersey-number reading.")),
                level="warning" if low else "info",
                detail={"width": width, "height": height, "low_res": low, "source": source_type},
            ))
        except Exception as e:
            logger.warning(f"[ingest] resolution log failed: {e}")


async def _run_ingest_and_detect():
    """Run the ingest worker AND the AI detection worker in one process.

    Detection has no dedicated Railway service, and this service already holds the
    exact environment detection needs (ANTHROPIC_API_KEY, R2_*, DATABASE_URL, and
    ffmpeg in the image). Co-locating them here is what makes auto-detect actually
    execute in production. Each worker's run_forever loop isolates its own errors.

    GRACEFUL SHUTDOWN: handle SIGTERM/SIGINT so the container EXITS on deploy. Without
    this the old container ignored SIGTERM, lingered through every rolling deploy, and
    kept grabbing jobs off the queue with stale code — which silently defeated every
    detection fix. Exiting on signal lets Railway swap containers cleanly.
    """
    from backend.workers.worker_ai_detect import AiDetectWorker

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # e.g. Windows
            pass

    tasks = [
        asyncio.create_task(IngestWorker().run_forever()),
        asyncio.create_task(AiDetectWorker().run_forever()),
    ]
    await stop.wait()
    logger.info("[worker] shutdown signal received — exiting cleanly for container swap")
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_run_ingest_and_detect())
