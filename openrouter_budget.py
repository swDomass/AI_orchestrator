"""Live budget snapshot for the OpenRouter API key, via GET /api/v1/key.

Separate module instead of living in ``providers/opencode.py``, for two reasons:

1. ``limits.py`` currently imports nothing from ``providers/``, and opening that
   import direction just for this one call would be an avoidable coupling —
   ``limits.py`` stays a leaf that only reaches into small, dependency-free
   helper modules like this one.
2. The budget is a property of the **OpenRouter key**, not of the opencode CLI.
   opencode happens to route through OpenRouter (its credential file's
   ``auth.json.openrouter.key`` equals ``config.OPENROUTER_API_KEY``, measured
   2026-09-04), but the $/day cap this module reports belongs to the key, and
   would apply just as much to a hypothetical second consumer of the same key.

stdlib ``urllib`` only, no ``requests`` — same choice as ``providers/openrouter.py``.
"""

import http.client
import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass

import config

logger = logging.getLogger(__name__)

_BudgetTriple = tuple[float | None, float | None, str | None]
_FAIL: _BudgetTriple = (None, None, None)


@dataclass(frozen=True)
class KeyBudget:
    """Budget snapshot of the OpenRouter key. ``limit``/``remaining`` are None
    for a key without spending cap; ``usage_daily`` is display-only (None when
    the API did not report it)."""

    limit: float | None
    remaining: float | None
    usage_daily: float | None
    reset: str | None

    @property
    def remaining_pct(self) -> float | None:
        """Remaining share of the limit in percent; None without limit/remaining."""
        if self.limit is None or self.remaining is None:
            return None
        if self.limit == 0:
            return 0.0
        return self.remaining / self.limit * 100.0


def fetch_budget(timeout: float = 10.0) -> _BudgetTriple:
    """Return ``(limit, limit_remaining, limit_reset)`` from ``GET /api/v1/key``.

    JEDER Fehlerfall liefert ``(None, None, None)`` — der Aufrufer ist fail-closed.
    That includes: no API key configured, any network/timeout error, any non-2xx
    HTTP status (401 on an invalid key included), malformed/undecodable JSON, a
    missing ``data``/``limit_remaining`` field, and a structurally valid response
    where ``limit_remaining`` is JSON ``null`` (observed together with
    ``limit: null`` for a key with no configured spending cap — OpenRouter has
    nothing to report "remaining" against without a limit to subtract usage
    from). This function never raises: the helpers below return ``None``
    on every failure and this thin wrapper over :func:`fetch_budget_details`
    (which does the single HTTP call) turns that into the fail triple.

    Measured against the production key (2026-09-04): a valid, capped key
    returns HTTP 200 with ``{"data": {"limit": 5, "limit_remaining": 4.89,
    "limit_reset": "daily", "usage_daily": 0.108, ...}}`` (note: the payload
    lives under the top-level ``"data"`` key); an invalid key returns HTTP 401.
    """
    details = fetch_budget_details(timeout)
    if details is None or details.remaining is None:
        return _FAIL
    return (details.limit, details.remaining, details.reset)


def fetch_budget_details(timeout: float = 10.0) -> "KeyBudget | None":
    """Return the key's :class:`KeyBudget` from ``GET /api/v1/key`` (the ONLY
    HTTP call). ``None`` for every failure listed in :func:`fetch_budget`.

    Unlike ``fetch_budget``, a valid response with ``limit_remaining: null`` is
    NOT a failure but ``KeyBudget(limit=None, remaining=None, ...)``, and a
    missing/non-numeric ``usage_daily`` only sets that field to None. Never raises.
    """
    if not config.OPENROUTER_API_KEY:
        logger.debug("openrouter_budget.fetch_budget_details: no OPENROUTER_API_KEY configured, skipping")
        return None

    raw = _fetch_key_endpoint(timeout)
    if raw is None:
        return None
    return _parse_budget_response(raw)


def _fetch_key_endpoint(timeout: float) -> "str | None":
    """GET /api/v1/key and return the raw response body, or None on any
    network/transport failure (never raises)."""
    url = f"{config.OPENROUTER_BASE_URL.rstrip('/')}/key"
    try:
        # Inside the try: Request() itself raises ValueError on a URL without scheme.
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {config.OPENROUTER_API_KEY}"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body: bytes = resp.read()
            return body.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        logger.warning("openrouter_budget.fetch_budget: HTTP %s from %s", e.code, url)
    except urllib.error.URLError as e:
        logger.warning("openrouter_budget.fetch_budget: unreachable (%s)", getattr(e, "reason", e))
    except TimeoutError:
        logger.warning("openrouter_budget.fetch_budget: timed out after %.0fs", timeout)
    except http.client.HTTPException as e:
        # Not an OSError: IncompleteRead (body cut off), BadStatusLine (proxy), ...
        logger.warning("openrouter_budget.fetch_budget: broken HTTP response (%r)", e)
    except OSError as e:
        # Broad on purpose: urllib can surface raw socket/OSErrors beyond
        # URLError depending on platform/proxy setup, and this contract must
        # never propagate an exception to the caller (limits.py's refresh loop).
        logger.warning("openrouter_budget.fetch_budget: network error (%s)", e)
    except ValueError as e:
        # Misconfigured OPENROUTER_BASE_URL (no scheme), same as providers/openrouter.py.
        logger.warning("openrouter_budget.fetch_budget: bad base URL (%s)", e)
    return None


def _parse_budget_response(raw: str) -> "KeyBudget | None":
    """Parse a successful GET /api/v1/key response body into a KeyBudget, or
    None on any malformed/incomplete shape."""
    try:
        parsed = json.loads(raw)
        key_data = parsed["data"]
        limit = key_data.get("limit")
        limit_remaining = key_data["limit_remaining"]  # absent -> KeyError; JSON null -> uncapped key
        limit_reset = key_data.get("limit_reset")
        usage_daily = key_data.get("usage_daily")
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as e:
        logger.warning("openrouter_budget.fetch_budget: malformed response (%s)", e)
        return None

    try:
        limit_f = float(limit) if limit is not None else None
        remaining_f = float(limit_remaining) if limit_remaining is not None else None
    except (TypeError, ValueError, OverflowError) as e:
        logger.warning("openrouter_budget.fetch_budget: non-numeric limit fields (%s)", e)
        return None

    try:
        usage_f = float(usage_daily) if usage_daily is not None else None
    except (TypeError, ValueError, OverflowError):
        usage_f = None  # display-only field: never a reason to fail

    reset_cadence = limit_reset if isinstance(limit_reset, str) else None
    return KeyBudget(limit=limit_f, remaining=remaining_f, usage_daily=usage_f, reset=reset_cadence)
