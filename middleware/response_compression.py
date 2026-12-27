"""Outbound response compression.

JSON read projections dominate this service's egress: a 100-row page of event
or observation rows costs several times its payload when sent uncompressed, and
the same status payloads are re-fetched by health checks and dashboards all day.

This installs Starlette's ``GZipMiddleware`` with the guards that keep it safe:

* only bodies at or above ``minimum_size`` are compressed, so health-check and
  error responses stay byte-identical;
* responses that already set ``Content-Encoding`` are passed through, so a
  handler that compressed its own body is never compressed twice;
* Starlette's default exclusion list already covers ``text/event-stream`` (this
  service streams SSE) plus image, video, audio, zip and woof/font types.

``KDO_RESPONSE_GZIP_ENABLED`` (default on) is the operator kill switch and
``KDO_RESPONSE_GZIP_MIN_BYTES`` (default 1024) the size floor. Killing it
restores the previous behaviour exactly.
"""

from __future__ import annotations

import logging
import os

from fastapi import FastAPI

logger = logging.getLogger(__name__)

ENABLED_ENV = "KDO_RESPONSE_GZIP_ENABLED"
MIN_SIZE_ENV = "KDO_RESPONSE_GZIP_MIN_BYTES"
DEFAULT_MIN_SIZE_BYTES = 1024
# 9 costs noticeably more CPU per byte for a small ratio gain on JSON.
COMPRESS_LEVEL = 6


def _enabled(environ) -> bool:
    return (environ.get(ENABLED_ENV, "1") or "").strip().lower() not in {
        "0", "false", "no", "off",
    }


def _minimum_size(environ) -> int:
    try:
        return max(0, int(environ.get(MIN_SIZE_ENV, DEFAULT_MIN_SIZE_BYTES) or 0))
    except (TypeError, ValueError):
        return DEFAULT_MIN_SIZE_BYTES


def configure_response_compression(app: FastAPI, environ=None) -> bool:
    """Install gzip compression on ``app``. Returns whether it was installed."""
    environ = os.environ if environ is None else environ
    if not _enabled(environ):
        logger.info("Response compression disabled by %s.", ENABLED_ENV)
        return False
    minimum_size = _minimum_size(environ)
    try:
        from starlette.middleware.gzip import GZipMiddleware

        app.add_middleware(
            GZipMiddleware,
            minimum_size=minimum_size,
            compresslevel=COMPRESS_LEVEL,
        )
    except Exception:  # pragma: no cover - ships with Starlette
        logger.warning("Response compression unavailable.", exc_info=True)
        return False
    logger.info("Response compression enabled (minimum_size=%d).", minimum_size)
    return True


__all__ = ["configure_response_compression", "DEFAULT_MIN_SIZE_BYTES"]
