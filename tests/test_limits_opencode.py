"""Tests for AllLimits.opencode — the OpenRouter-budget-backed ProviderLimits.

Covers: _opencode_budget_snapshot()'s threshold/rounding/fail-closed behaviour,
_opencode_reset_epoch()'s three cadences, the AllLimits drift guard across
earliest_reset_sec()/any_available()/has_transient_token_refresh(), and that
a network failure in the new opencode budget check cannot break get_limits().
"""

import dataclasses
import threading
import time
from datetime import UTC, datetime

import pytest

import limits
import openrouter_budget

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _reset_bg_state(monkeypatch):
    """Same helper as tests/test_limits.py — reset background-thread state."""
    monkeypatch.setattr(limits, "_limits_cache", None)
    monkeypatch.setattr(limits, "_bg_thread", None)
    monkeypatch.setattr(limits, "_bg_wake", threading.Event())
    monkeypatch.setattr(limits, "_cache_ready", threading.Event())
    monkeypatch.setattr(limits, "_refresh_failed_until", {})


def _budget(monkeypatch, limit, remaining, reset="daily", usage_daily=0.05):
    """Patch fetch_budget_details(); ``limit``/``remaining`` both None -> no-cap KeyBudget."""
    details = openrouter_budget.KeyBudget(limit, remaining, usage_daily, reset)
    monkeypatch.setattr(openrouter_budget, "fetch_budget_details", lambda timeout=10.0: details)


@pytest.fixture(autouse=True)
def _fixed_min_remaining(monkeypatch):
    """Pin the threshold so these tests don't depend on config.py's default
    (or lack thereof — see final report re: getattr fallback)."""
    monkeypatch.setattr(limits.config, "OPENCODE_MIN_REMAINING_USD", 0.25, raising=False)
    yield


@pytest.fixture(autouse=True)
def _opencode_registered(monkeypatch):
    """Pin opencode as REGISTERED for the budget tests.

    _opencode_budget_snapshot() reports "not_registered" (never available) when the
    dispatcher has no opencode provider, so without this fixture every budget
    test below would silently measure the developer's machine instead of the
    branch it names: green where opencode is installed, green for the WRONG
    reason where it is not. Same hermeticity pattern as conftest's
    _isolate_openrouter_api_key / _isolate_gemini_api_key.

    The snapshot resolves `get_provider_by_name` lazily on each call (module
    import cycle, see its docstring), so patching the dispatcher attribute is
    what the production code will actually read.
    """
    import dispatcher

    monkeypatch.setattr(
        dispatcher, "get_provider_by_name",
        lambda name: object() if name == "opencode" else None,
    )
    yield


def test_snapshot_not_registered_keeps_budget_for_display_but_never_available(monkeypatch):
    """No opencode binary -> no run. The budget is fetched for DISPLAY (usd),
    but available stays False and no reset_at_epoch leaks into the aggregates
    (any_available()/earliest_reset_sec() mean "work can run here")."""
    import dispatcher

    monkeypatch.setattr(dispatcher, "get_provider_by_name", lambda name: None)
    _budget(monkeypatch, 3.0, 2.95, usage_daily=0.05)

    snap = limits._opencode_budget_snapshot()

    assert snap.available is False
    assert snap.error == "not_registered"
    assert snap.reset_at_epoch == 0
    assert snap.usd is not None and snap.usd.limit == 3.0
    assert snap.remaining_pct == pytest.approx(98.33, abs=0.01)
    agg = limits.AllLimits(opencode=snap)
    assert agg.any_available() is False
    assert agg.earliest_reset_sec() == 3600


def test_snapshot_not_registered_without_budget_has_no_usd(monkeypatch):
    import dispatcher

    monkeypatch.setattr(dispatcher, "get_provider_by_name", lambda name: None)
    monkeypatch.setattr(openrouter_budget, "fetch_budget_details", lambda timeout=10.0: None)

    snap = limits._opencode_budget_snapshot()

    assert (snap.available, snap.error, snap.remaining_pct, snap.usd) == (False, "not_registered", 0.0, None)


# ---------------------------------------------------------------------------
# _opencode_budget_snapshot() — threshold, exactly the ">" not ">=" boundary
# ---------------------------------------------------------------------------


def test_snapshot_available_when_remaining_just_above_threshold(monkeypatch):
    _budget(monkeypatch, 5.0, 0.26)
    snap = limits._opencode_budget_snapshot()
    assert snap.available is True


def test_snapshot_unavailable_when_remaining_exactly_at_threshold(monkeypatch):
    """The comparison is strictly '>', not '>=' — exactly at the threshold
    counts as NOT available."""
    _budget(monkeypatch, 5.0, 0.25)
    snap = limits._opencode_budget_snapshot()
    assert snap.available is False


def test_snapshot_unavailable_when_remaining_just_below_threshold(monkeypatch):
    _budget(monkeypatch, 5.0, 0.24)
    snap = limits._opencode_budget_snapshot()
    assert snap.available is False


# ---------------------------------------------------------------------------
# remaining_pct computation
# ---------------------------------------------------------------------------


def test_snapshot_remaining_pct_computed_from_limit_and_remaining(monkeypatch):
    _budget(monkeypatch, 5.0, 4.89)
    snap = limits._opencode_budget_snapshot()
    assert snap.remaining_pct == pytest.approx(97.8, abs=0.01)


def test_snapshot_limit_zero_does_not_raise(monkeypatch):
    """limit=0.0 is a valid (non-None) float — division must be guarded."""
    _budget(monkeypatch, 0.0, 0.0)
    snap = limits._opencode_budget_snapshot()  # must not raise ZeroDivisionError
    assert snap.remaining_pct == 0.0
    assert snap.available is False


# ---------------------------------------------------------------------------
# Fail-closed branches
# ---------------------------------------------------------------------------


def test_snapshot_fail_closed_when_fetch_fails(monkeypatch):
    """fetch_budget_details() returning None — network/auth/parse failure."""
    monkeypatch.setattr(openrouter_budget, "fetch_budget_details", lambda timeout=10.0: None)
    snap = limits._opencode_budget_snapshot()
    assert snap.available is False
    assert snap.remaining_pct == 0.0
    assert snap.error == "budget_unavailable"


def test_snapshot_uncapped_key_when_limit_is_none_but_remaining_present(monkeypatch):
    """Distinct message for the "key has no cap" shape: a real response with
    ``limit: null`` and a numeric ``limit_remaining`` reaches it through
    openrouter_budget.fetch_budget_details()."""
    _budget(monkeypatch, None, 4.89)
    snap = limits._opencode_budget_snapshot()
    assert snap.available is False
    assert snap.remaining_pct == 0.0
    assert snap.error == "uncapped_key"


def test_snapshot_null_limit_response_is_budget_unavailable_but_keeps_usd(monkeypatch):
    """Valid response without cap (limit_remaining null): same fail-closed
    error as before, but usd survives so Telegram can say "kein Limit gesetzt"."""
    _budget(monkeypatch, None, None, reset=None, usage_daily=0.05)
    snap = limits._opencode_budget_snapshot()
    assert snap.available is False
    assert snap.error == "budget_unavailable"
    assert snap.usd is not None and snap.usd.limit is None


def test_live_estimate_keeps_opencode_snapshot(monkeypatch):
    # With the live estimate on and usage accumulated, opencode must survive the
    # serve-time rebuild of AllLimits (it used to fall back to the empty default).
    oc = limits.ProviderLimits(error="not_registered", remaining_pct=98.3,
                               usd=openrouter_budget.KeyBudget(3.0, 2.95, 0.05, "daily"))
    monkeypatch.setattr(limits, "QUOTA_LIVE_ESTIMATE_ENABLED", True)
    monkeypatch.setattr(limits, "_live_estimated_usage", {"claude": {"__provider__": 1.0}})
    served = limits._apply_live_estimate(limits.AllLimits(opencode=oc))
    assert served.opencode is oc
    assert limits.opencode_status_text(served.opencode).startswith("Tageslimit 3.00 $")


def test_snapshot_registered_carries_usd(monkeypatch):
    _budget(monkeypatch, 3.0, 2.95)
    snap = limits._opencode_budget_snapshot()
    assert snap.available is True
    assert snap.usd is not None and snap.usd.remaining == 2.95


# ---------------------------------------------------------------------------
# opencode_status_text() — the five Telegram cases
# ---------------------------------------------------------------------------

_KB = openrouter_budget.KeyBudget


def test_status_text_not_registered_with_limit():
    lim = limits.ProviderLimits(error="not_registered", usd=_KB(3.0, 2.95, 0.05, "daily"))
    assert limits.opencode_status_text(lim) == (
        "Tageslimit 3.00 $, frei 2.95 $ (98 %), heute 0.05 $ (nur Anzeige, nicht installiert)"
    )


def test_status_text_registered_available():
    lim = limits.ProviderLimits(available=True, usd=_KB(3.0, 2.95, 0.05, "daily"))
    assert limits.opencode_status_text(lim) == "✅ Tageslimit 3.00 $, frei 2.95 $ (98 %), heute 0.05 $"


def test_status_text_registered_below_min_remaining(monkeypatch):
    # 0.5 instead of the 0.25 default: the text must read the config, not a literal.
    monkeypatch.setattr(limits.config, "OPENCODE_MIN_REMAINING_USD", 0.5, raising=False)
    lim = limits.ProviderLimits(available=False, error="below OPENCODE_MIN_REMAINING_USD", usd=_KB(3.0, 0.10, 2.9, "daily"))
    assert limits.opencode_status_text(lim) == (
        "❌ Tageslimit 3.00 $, frei 0.10 $ (3 %), heute 2.90 $ (unter Mindestrest 0.50 $)"
    )


def test_status_text_no_limit_set():
    lim = limits.ProviderLimits(error="budget_unavailable", usd=_KB(None, None, 0.05, None))
    assert limits.opencode_status_text(lim) == "❌ kein Limit gesetzt, heute 0.05 $"
    lim = limits.ProviderLimits(error="not_registered", usd=_KB(None, None, 0.05, None))
    assert limits.opencode_status_text(lim) == "❌ kein Limit gesetzt, heute 0.05 $ (nur Anzeige, nicht installiert)"


def test_status_text_budget_unavailable_escapes_underscore():
    assert limits.opencode_status_text(limits.ProviderLimits(error="budget_unavailable")) == "❌ budget\\_unavailable"
    lim = limits.ProviderLimits(error="not_registered")
    assert limits.opencode_status_text(lim) == "❌ budget\\_unavailable (nur Anzeige, nicht installiert)"


def test_status_text_without_usage_daily_or_reset_label():
    lim = limits.ProviderLimits(available=True, usd=_KB(3.0, 2.95, None, "weekly"))
    assert limits.opencode_status_text(lim) == "✅ Limit (weekly) 3.00 $, frei 2.95 $ (98 %)"
    lim = limits.ProviderLimits(available=True, usd=_KB(3.0, 2.95, None, None))
    assert limits.opencode_status_text(lim) == "✅ Limit 3.00 $, frei 2.95 $ (98 %)"
    # An unknown cadence from the API must not break Telegram Markdown V1.
    lim = limits.ProviderLimits(available=True, usd=_KB(3.0, 2.95, None, "per_week"))
    assert limits.opencode_status_text(lim) == "✅ Limit (per\\_week) 3.00 $, frei 2.95 $ (98 %)"


# ---------------------------------------------------------------------------
# _opencode_reset_epoch() — three cadences + unknown/None
# ---------------------------------------------------------------------------


def test_reset_epoch_daily_is_next_utc_midnight():
    now = time.time()
    epoch = limits._opencode_reset_epoch("daily")
    assert now < epoch <= now + 86400 + 5
    dt = datetime.fromtimestamp(epoch, tz=UTC)
    assert (dt.hour, dt.minute, dt.second, dt.microsecond) == (0, 0, 0, 0)


def test_reset_epoch_weekly_is_next_utc_monday_midnight():
    now = time.time()
    epoch = limits._opencode_reset_epoch("weekly")
    assert now < epoch <= now + 7 * 86400 + 5
    dt = datetime.fromtimestamp(epoch, tz=UTC)
    assert dt.weekday() == 0  # Monday
    assert (dt.hour, dt.minute, dt.second, dt.microsecond) == (0, 0, 0, 0)


def test_reset_epoch_monthly_is_first_of_next_month_midnight():
    now = time.time()
    epoch = limits._opencode_reset_epoch("monthly")
    assert now < epoch <= now + 32 * 86400
    dt = datetime.fromtimestamp(epoch, tz=UTC)
    assert dt.day == 1
    assert (dt.hour, dt.minute, dt.second, dt.microsecond) == (0, 0, 0, 0)


def test_reset_epoch_none_for_unknown_or_missing_cadence():
    assert limits._opencode_reset_epoch(None) == 0.0
    assert limits._opencode_reset_epoch("hourly") == 0.0
    assert limits._opencode_reset_epoch("") == 0.0


def test_reset_epoch_only_affects_earliest_reset_sec_not_availability(monkeypatch):
    """Sanity check tying the ASSUMPTION comment to behaviour: an available
    snapshot stays available regardless of the reset guess."""
    _budget(monkeypatch, 5.0, 4.89)
    snap = limits._opencode_budget_snapshot()
    assert snap.available is True
    assert snap.reset_at_epoch > 0


# ---------------------------------------------------------------------------
# Drift guard — the most important test in this file.
#
# Iterates dataclasses.fields(AllLimits) and, for EACH field, sets only that
# field to a recognisable value and checks the aggregate reacts. A field left
# out of any of the three hand-written enumerations fails this test instead
# of silently being ignored (exactly the drift this whole package exists to
# guard against — see the auftrag: two of three were remembered, opencode's
# own has_transient_token_refresh() coverage was found only in this session).
# ---------------------------------------------------------------------------


def test_all_limits_drift_guard_covers_every_field():
    field_names = [f.name for f in dataclasses.fields(limits.AllLimits)]
    assert field_names, "AllLimits has no fields — test setup is broken"

    for name in field_names:
        avail_limits = limits.AllLimits(**{name: limits.ProviderLimits(available=True, remaining_pct=100.0)})
        assert avail_limits.any_available() is True, (
            f"any_available() does not react to AllLimits.{name} — drift"
        )

        future_epoch = time.time() + 999_999
        reset_limits = limits.AllLimits(**{name: limits.ProviderLimits(reset_at_epoch=future_epoch)})
        assert reset_limits.earliest_reset_sec() > 900_000, (
            f"earliest_reset_sec() does not react to AllLimits.{name} — drift"
        )

        token_limits = limits.AllLimits(
            **{name: limits.ProviderLimits(available=False, error="token expired")}
        )
        assert token_limits.has_transient_token_refresh() is True, (
            f"has_transient_token_refresh() does not react to AllLimits.{name} — drift"
        )


def test_all_limits_drift_guard_would_catch_a_field_missing_from_any_available():
    """Meta-test: prove the guard technique actually fails when a field is
    skipped, using a local stand-in class with a deliberately incomplete
    any_available() — otherwise the guard above could be vacuously true."""

    @dataclasses.dataclass
    class _Incomplete:
        claude: limits.ProviderLimits = dataclasses.field(default_factory=limits.ProviderLimits)
        forgotten: limits.ProviderLimits = dataclasses.field(default_factory=limits.ProviderLimits)

        def any_available(self) -> bool:
            return self.claude.available  # "forgotten" not counted — the bug

    field_names = [f.name for f in dataclasses.fields(_Incomplete)]
    failures = []
    for name in field_names:
        inst = _Incomplete(**{name: limits.ProviderLimits(available=True)})
        if not inst.any_available():
            failures.append(name)
    assert failures == ["forgotten"]


# ---------------------------------------------------------------------------
# The new network dependency must not break the refresh path.
# ---------------------------------------------------------------------------


def test_get_limits_survives_opencode_urlopen_raising(monkeypatch):
    """urlopen() blowing up inside the opencode budget check must not prevent
    get_limits() from returning a result for the other providers."""
    _reset_bg_state(monkeypatch)
    monkeypatch.setattr(limits.config, "OPENROUTER_API_KEY", "sk-test-key", raising=False)

    raw = {
        "claude": {"status": "ok", "five_hour": {"remaining": "80%", "resets_in": "2h"},
                   "seven_day": {"remaining": "80%", "resets_in": "3d"}},
        "gemini": {"status": "missing"},
        "codex": {"status": "missing"},
    }
    monkeypatch.setattr(limits, "_run_cclimits", lambda: raw)
    monkeypatch.setattr(limits, "_refresh_token", lambda _provider: False)

    def blow_up(req, timeout):
        raise OSError("network is down")

    monkeypatch.setattr(openrouter_budget.urllib.request, "urlopen", blow_up)

    result = limits.get_limits(force_refresh=True)  # must not raise

    assert result.claude.available is True
    assert result.opencode.available is False
    assert result.opencode.error == "budget_unavailable"


def test_get_limits_fresh_wires_opencode_override_on_success(monkeypatch):
    """Integration check: a healthy opencode budget response actually lands
    in AllLimits.opencode via _get_limits_fresh(), not just the standalone
    snapshot function."""
    monkeypatch.setattr(limits, "_fresh_limits_lock", threading.Lock())
    monkeypatch.setattr(limits, "_refresh_token", lambda _provider: False)
    monkeypatch.setattr(
        limits, "_run_cclimits",
        lambda: {"claude": {"status": "missing"}, "gemini": {"status": "missing"}, "codex": {"status": "missing"}},
    )
    _budget(monkeypatch, 5.0, 4.89)

    result = limits._get_limits_fresh()

    assert result.opencode.available is True
    assert result.opencode.remaining_pct == pytest.approx(97.8, abs=0.01)
