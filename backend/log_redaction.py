"""Central redaction of presigned / signed URL query strings.

Presigned R2 GET URLs carry a bearer-style signature in the query string
(X-Amz-Signature, X-Amz-Credential, ...). Anyone who can read a log line, an
``agent_logs.detail`` row, a ``jobs.error_message`` or a Sentry event can replay
the URL until it expires. Everything that might embed such a URL (ffmpeg/ffprobe
stderr, exception text, yt-dlp output) goes through ``redact()`` BEFORE it is
interpolated, truncated, logged or persisted. A logging filter is installed as a
second layer so a missed call site cannot leak into the log stream.
"""
import logging
import re
from typing import Any

REDACTED = "[redacted]"

# Any http(s) URL that has a query string: keep scheme/host/path, drop the query.
# Stops at whitespace and common wrapping punctuation.
_URL_QUERY_RE = re.compile(r"(https?://[^\s?#\"'<>]*)\?[^\s\"'<>]*", re.IGNORECASE)

# Orphaned signed params (e.g. a stderr tail cut mid-URL so the scheme is gone).
_SIGNED_PARAM_RE = re.compile(
    r"(?i)\b(X-Amz-[A-Za-z0-9-]+|Signature|AWSAccessKeyId|Expires|"
    r"X-Goog-[A-Za-z0-9-]+|sig|token|access_token)=[^&\s\"'<>]*"
)
_ORPHAN_QUERY_RE = re.compile(r"(?i)\b(X-Amz-[A-Za-z0-9-]+)=")


def redact(text: Any) -> str:
    """Return ``text`` as a string with signed URL query strings removed."""
    if text is None:
        return ""
    s = text if isinstance(text, str) else str(text)
    if "=" not in s:
        return s
    s = _URL_QUERY_RE.sub(lambda m: f"{m.group(1)}?{REDACTED}", s)
    s = _SIGNED_PARAM_RE.sub(lambda m: f"{m.group(1)}={REDACTED}", s)
    return s


def redact_tail(text: Any, n: int) -> str:
    """Redact FIRST, then keep the last ``n`` chars (truncating first could cut a
    URL in half and defeat the pattern)."""
    return redact(text)[-n:]


def redact_head(text: Any, n: int) -> str:
    return redact(text)[:n]


def redact_obj(value: Any) -> Any:
    """Recursively redact every string inside dict/list/tuple values (for JSON
    columns such as ``agent_logs.detail``)."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: redact_obj(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_obj(v) for v in value]
    return value


class RedactingFilter(logging.Filter):
    """Scrub signed URLs from every record that passes through a handler/logger."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            red = redact(msg)
            if red != msg:
                record.msg = red
                record.args = ()
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = redact(record.exc_text)
        except Exception:  # a logging filter must never break logging
            pass
        return True


_factory_installed = False


def install_log_redaction() -> None:
    """Idempotently install redaction process-wide.

    A LogRecord factory scrubs every record at creation (covers every logger no
    matter which handlers are attached later); handler filters are a second layer
    for the handlers that already exist."""
    global _factory_installed
    if not _factory_installed:
        old = logging.getLogRecordFactory()
        flt = RedactingFilter()

        def factory(*args, **kwargs):
            record = old(*args, **kwargs)
            flt.filter(record)
            return record

        logging.setLogRecordFactory(factory)
        _factory_installed = True
    root = logging.getLogger()
    for lg in (root, logging.getLogger("uvicorn"), logging.getLogger("uvicorn.error"),
               logging.getLogger("uvicorn.access")):
        for h in lg.handlers:
            if not any(isinstance(f, RedactingFilter) for f in h.filters):
                h.addFilter(RedactingFilter())


def _scrub_frames(stacktrace: Any) -> None:
    for fr in (stacktrace or {}).get("frames") or []:
        if fr.get("vars"):
            fr["vars"] = redact_obj(fr["vars"])
        for k in ("context_line",):
            if fr.get(k):
                fr[k] = redact(fr[k])
        for k in ("pre_context", "post_context"):
            if fr.get(k):
                fr[k] = [redact(x) for x in fr[k]]


def scrub_sentry_event(event: dict, hint: Any = None) -> dict:
    """Sentry ``before_send``: redact exception values/messages, stack-frame local
    variables, threads and breadcrumbs. (init_sentry also disables local variable
    capture; this is the second layer.)"""
    try:
        for exc in (event.get("exception") or {}).get("values") or []:
            if exc.get("value"):
                exc["value"] = redact(exc["value"])
            _scrub_frames(exc.get("stacktrace"))
        for th in (event.get("threads") or {}).get("values") or []:
            _scrub_frames(th.get("stacktrace"))
        crumbs = event.get("breadcrumbs")
        if isinstance(crumbs, dict):
            crumbs = crumbs.get("values")
        for b in crumbs or []:
            if b.get("message"):
                b["message"] = redact(b["message"])
            if b.get("data"):
                b["data"] = redact_obj(b["data"])
        if event.get("message"):
            event["message"] = redact(event["message"])
        lm = event.get("logentry")
        if lm:
            for k in ("message", "formatted"):
                if lm.get(k):
                    lm[k] = redact(lm[k])
            if lm.get("params"):
                lm["params"] = redact_obj(lm["params"])
    except Exception:
        pass
    return event
