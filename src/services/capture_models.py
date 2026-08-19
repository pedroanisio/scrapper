"""Capture evidence models and rendered-page classification."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class CaptureOutcome(StrEnum):
    """Terminal classification for one bounded capture attempt."""

    CAPTURED = "captured"
    NOT_MODIFIED = "not_modified"
    CHALLENGE_DETECTED = "challenge_detected"
    BLOCKED_BY_POLICY = "blocked_by_policy"
    NAVIGATION_FAILED = "navigation_failed"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    CAPTURE_FAILED = "capture_failed"


@dataclass(frozen=True)
class CaptureConfig:
    """Pickle-safe browser configuration passed into the capture child."""

    headless: bool = True
    page_load_timeout: int = 20
    navigation_retries: int = 3
    retry_delay: float = 1.0
    conditional_headers: tuple[tuple[str, str], ...] = ()
    # Retain a screenshot of a successfully captured page, not only a failed
    # one. Travels with the config because the capture child is a separate
    # process with no access to the caller's settings.
    screenshot_on_success: bool = False


@dataclass(frozen=True)
class CaptureObservation:
    """Bounded evidence retained from one terminal capture outcome.

    ``engine`` and ``attempts`` carry dual-track provenance: which rendering
    engine produced this observation, and what every earlier engine returned.
    Both default to empty so single-engine callers are unaffected.
    """

    outcome: CaptureOutcome
    requested_url: str
    final_url: str | None = None
    title: str = ""
    elapsed_seconds: float = 0.0
    content_sha256: str | None = None
    content: str | None = None
    error_code: str | None = None
    message: str | None = None
    engine: str | None = None
    attempts: tuple[Any, ...] = ()
    unresolved_resources: tuple[str, ...] = ()
    http_status: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    # Capture evidence. Always retained for a non-success outcome: a challenge
    # or error body is discarded because it is not the document we wanted, which
    # also destroys the only record of what blocked us, and the screenshot is
    # what survives that discard. On a successful capture it is retained only
    # when the operator enabled ``screenshot_on_success``, since that page
    # already stores its HTML.
    screenshot: bytes | None = None


_CHALLENGE_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "security verification",
)
_CHALLENGE_BODY_MARKERS = (
    # Cloudflare
    "_cf_chl_opt",
    "cf-chl-",
    "/cdn-cgi/challenge-platform/",
    "challenge-platform",
    # AWS WAF. Every marker is an identifier the interstitial defines or a host
    # it loads from — never ordinary prose about the product, so an article
    # discussing AWS WAF is not misclassified as one.
    "awswafcookiedomainlist",
    "window.gokuprops",
    ".token.awswaf.com",
    "awswafintegration.",
    # Vendor-neutral: the interstitial's own container element.
    'id="challenge-container"',
    "id='challenge-container'",
)

# A body this small cannot be a real document; combined with a "turn on
# JavaScript to continue" notice it is an interstitial regardless of vendor.
# The size bound is what keeps a real article about bot-blocking from matching.
_INTERSTITIAL_MAX_CHARS = 8192
_JS_REQUIRED_MARKERS = (
    "javascript is disabled",
    "enable javascript and then reload",
    "enable javascript and reload",
)


def classify_rendered_page(
    *,
    requested_url: str,
    final_url: str,
    title: str,
    content: str,
    elapsed_seconds: float,
    http_status: int | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
    screenshot: bytes | None = None,
    keep_on_success: bool = False,
) -> CaptureObservation:
    """Classify rendered evidence and discard challenge bodies.

    ``screenshot`` is always retained on a non-success outcome: it is the
    evidence that outlives the discarded body.

    On a successful capture it is retained only when ``keep_on_success`` is set.
    That page already stores its HTML, so the image is a pure addition paid on
    every captured page — worth it when an operator wants to see what a page
    looked like, but not something to spend by default across a whole crawl.
    """
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    lowered_title = title.lower()
    lowered_content = content.lower()
    challenged = (
        any(marker in lowered_title for marker in _CHALLENGE_TITLE_MARKERS)
        or any(marker in lowered_content for marker in _CHALLENGE_BODY_MARKERS)
        or (
            len(content) <= _INTERSTITIAL_MAX_CHARS
            and any(marker in lowered_content for marker in _JS_REQUIRED_MARKERS)
        )
    )
    if challenged:
        return CaptureObservation(
            outcome=CaptureOutcome.CHALLENGE_DETECTED,
            requested_url=requested_url,
            final_url=final_url,
            title=title[:200],
            elapsed_seconds=elapsed_seconds,
            content_sha256=digest,
            error_code="challenge_detected",
            message="An anti-bot challenge blocked capture.",
            http_status=http_status,
            etag=etag,
            last_modified=last_modified,
            screenshot=screenshot,
        )
    return CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=requested_url,
        final_url=final_url,
        title=title[:200],
        elapsed_seconds=elapsed_seconds,
        content_sha256=digest,
        content=content,
        http_status=http_status,
        etag=etag,
        last_modified=last_modified,
        screenshot=screenshot if keep_on_success else None,
    )


logger = logging.getLogger(__name__)

#: Upper bound on a retained screenshot. Evidence is only useful if storing it
#: stays cheap; a viewport PNG is far below this, so exceeding it means
#: something unexpected and the evidence is dropped rather than allowed to
#: dominate a failure row.
_MAX_SCREENSHOT_BYTES = 3 * 1024 * 1024


def grab_screenshot(source: Any) -> bytes | None:
    """Return a PNG of the current viewport, or None if one cannot be taken.

    Evidence collection must never turn a capture into a failure, so every
    error here is swallowed: a missing screenshot is a worse diagnosis, not a
    worse outcome. Accepts any object exposing Selenium's
    ``get_screenshot_as_png`` or Playwright's ``screenshot``.
    """
    if source is None:
        return None
    try:
        grab = getattr(source, "get_screenshot_as_png", None) or getattr(source, "screenshot", None)
        if grab is None:
            return None
        shot = grab()
    except Exception:
        logger.debug("Screenshot capture failed; continuing without evidence", exc_info=True)
        return None
    if not isinstance(shot, bytes | bytearray) or not shot:
        return None
    if len(shot) > _MAX_SCREENSHOT_BYTES:
        logger.debug("Screenshot exceeded %d bytes; dropping", _MAX_SCREENSHOT_BYTES)
        return None
    return bytes(shot)
