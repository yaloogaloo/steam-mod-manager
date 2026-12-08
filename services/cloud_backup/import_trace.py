"""Metadata-only tracing for the OAuth client import request."""
import logging
import os
import re
import time


log = logging.getLogger("smm.oauth_import")


def safe_request_id(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value) else ""


def trace(request_id, phase, status, *, started=None, code="-"):
    request_id = safe_request_id(request_id)
    if request_id:
        elapsed = 0 if started is None else round((time.monotonic() - started) * 1000)
        log.info("oauth_import id=%s pid=%d phase=%s status=%s code=%s elapsed_ms=%d",
                 request_id, os.getpid(), phase, status, code, elapsed)
