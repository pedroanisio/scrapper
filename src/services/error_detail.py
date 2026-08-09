"""Render driver exceptions as short, redacted, diagnosable strings.

This lives apart from :mod:`src.services.capture` because both capture engines
and the Selenium navigator need it, and ``capture`` imports ``navigation`` —
so the helper cannot sit in ``capture`` without a cycle. It depends on nothing
but :mod:`re`, which is what makes the extraction free of behavioural risk.
"""

from __future__ import annotations

import re

#: Stored once per failed capture, so the rendered detail is bounded.
_MAX_EXCEPTION_DETAIL = 512

#: ``scheme://user:password@host`` — userinfo in any URL the exception echoed.
_URL_CREDENTIALS = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s:@]+(?::[^/\s@]*)?@")

#: ``key=value`` / ``key: value`` for keys that name a secret. Bounded to the
#: rest of the token so redaction removes the value without eating the sentence.
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?P<key>\b(?:credential|credentials|password|passwd|pwd|secret|token|api[_-]?key"
    r"|access[_-]?key|authorization|auth|bearer|cookie|session)\b)"
    r"(?P<sep>\s*[:=]\s*|\s+)"
    r"(?P<value>(?:Bearer\s+)?\S+)",
    re.IGNORECASE,
)

_REDACTED = "[redacted]"


def _redact_secrets(text: str) -> str:
    """Strip credentials from free-form text before it is stored or displayed.

    Exception strings from browser drivers routinely echo the URL that failed,
    which may carry userinfo, and driver errors can quote request headers. This
    keeps the diagnostic shape of the message while removing the secret itself.
    """
    redacted = _URL_CREDENTIALS.sub(lambda match: f"{match.group('scheme')}{_REDACTED}@", text)
    return _CREDENTIAL_ASSIGNMENT.sub(
        lambda match: f"{match.group('key')}{match.group('sep')}{_REDACTED}", redacted
    )


def describe_exception(error: BaseException) -> str:
    """Render an exception as ``Type: message``, retaining diagnosable detail.

    The type name alone is not diagnosable. In production, 51 captures failed
    with the identical string ``"Capture process failed: Exception."`` while the
    actual cause — ``BlockingIOError: [Errno 11] Resource temporarily
    unavailable``, container PID exhaustion — was visible nowhere. Keeping
    ``str(error)`` is what makes a stored failure actionable.

    Detail is retained **only** in redacted form. Browser exceptions echo the
    failing URL and can quote headers, so userinfo and secret-bearing
    ``key=value`` pairs are masked by :func:`_redact_secrets` before the message
    reaches the database, a log line, or the admin UI. The result is truncated
    to :data:`_MAX_EXCEPTION_DETAIL` because it is stored once per failed
    capture.
    """
    name = type(error).__name__
    detail = _redact_secrets(str(error).strip())
    rendered = f"{name}: {detail}" if detail else name
    if len(rendered) <= _MAX_EXCEPTION_DETAIL:
        return rendered
    return rendered[: _MAX_EXCEPTION_DETAIL - 1].rstrip() + "…"
