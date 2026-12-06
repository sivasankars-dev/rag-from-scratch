"""Allowlisted upload diagnostics; never serialize exceptions or request data."""
from contextvars import ContextVar
from contextlib import contextmanager
import json
import logging
import time

logger = logging.getLogger("uvicorn.error")
_context = ContextVar("upload_log_context", default=None)


@contextmanager
def upload_log_context(request_id):
    token = _context.set((request_id, time.monotonic()))
    try:
        yield
    finally:
        _context.reset(token)


def log_upload_event(event, *, outcome, reason, http_status=None):
    context = _context.get()
    fields = dict(event=event, request_id=context[0] if context else None,
                  outcome=outcome, reason=reason, http_status=http_status,
                  elapsed_ms=round((time.monotonic() - context[1]) * 1000, 2)
                  if context else None)
    try:
        logger.warning(json.dumps(fields, sort_keys=True), extra={"upload_event": fields})
    except Exception:
        # Diagnostics must never replace a storage error or an HTTP outcome.
        # Do not recursively log this failure. Process-control exceptions still
        # propagate; this only suppresses ordinary logging/handler failures.
        pass
