"""opencode dollar display in /status, /limits, heartbeat text and capacity log.

Without a registered opencode provider (container 112) the OpenRouter budget is
still shown, flagged "nur Anzeige, nicht installiert", while ``available``
stays False; the capacity log records the real remaining % with avail=false.
"""

import threading

import pytest

import heartbeat
import telegram_listener
from limits import AllLimits, ProviderLimits
from openrouter_budget import KeyBudget

LINE = "Tageslimit 3.00 $, frei 2.95 $ (98 %), heute 0.05 $ (nur Anzeige, nicht installiert)"
ERR = "❌ budget\\_unavailable (nur Anzeige, nicht installiert)"


def _not_registered(usd: KeyBudget | None) -> ProviderLimits:
    return ProviderLimits(
        available=False,
        error="not_registered",
        remaining_pct=usd.remaining_pct if usd and usd.remaining_pct is not None else 0.0,
        usd=usd,
    )


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Never touch the real logs/capacity-log.md; show only opencode."""
    monkeypatch.setattr(heartbeat, "CAPACITY_LOG_FILE", tmp_path / "capacity-log.md")
    monkeypatch.setattr(heartbeat, "_last_capacity_cleanup", None)
    monkeypatch.setattr(heartbeat, "display_provider_names", lambda: ("opencode",))
    monkeypatch.setattr(telegram_listener, "display_provider_names", lambda: ("opencode",))
    monkeypatch.setattr(telegram_listener, "read_queue", lambda: [])


def _run_status(monkeypatch, oc: ProviderLimits) -> str:
    monkeypatch.setattr(telegram_listener, "get_limits", lambda: AllLimits(opencode=oc))
    sent: list[str] = []
    monkeypatch.setattr(telegram_listener, "send_message", lambda m, **kw: sent.append(m))
    telegram_listener.TelegramListener(threading.Event())._cmd_status()
    return next(ln for ln in sent[0].splitlines() if "opencode" in ln)


def _run_limits(monkeypatch, oc: ProviderLimits) -> str:
    monkeypatch.setattr(telegram_listener, "get_limits", lambda: AllLimits(opencode=oc))
    sent: list[str] = []
    monkeypatch.setattr(telegram_listener, "send_message", lambda m, **kw: sent.append(m))
    telegram_listener.TelegramListener(threading.Event())._cmd_limits()
    return next(ln for ln in sent[0].splitlines() if "opencode" in ln)


def _run_heartbeat(oc: ProviderLimits) -> str:
    out = heartbeat._check_limits(lambda: AllLimits(opencode=oc))
    assert out is not None
    return next(ln for ln in out.splitlines() if "opencode" in ln)


def _capacity_rows(tmp_path) -> list[str]:
    text = (tmp_path / "capacity-log.md").read_text(encoding="utf-8")
    return [ln.split("| ", 1)[1] for ln in text.splitlines() if "| opencode |" in ln]


# --- budget known, provider not registered ----------------------------------

def test_status_shows_dollar_line_without_registered_provider(monkeypatch):
    oc = _not_registered(KeyBudget(3.0, 2.95, 0.05, "daily"))
    line = _run_status(monkeypatch, oc)
    assert f"  opencode: {LINE}" in line
    assert "not_registered" not in line and "not\\_registered" not in line
    assert "\\(" not in line
    assert oc.available is False


def test_limits_shows_bold_dollar_line_without_registered_provider(monkeypatch):
    line = _run_limits(monkeypatch, _not_registered(KeyBudget(3.0, 2.95, 0.05, "daily")))
    assert f"  *opencode*: {LINE}" in line
    assert "not_registered" not in line and "not\\_registered" not in line


def test_heartbeat_text_shows_dollar_line_without_registered_provider():
    line = _run_heartbeat(_not_registered(KeyBudget(3.0, 2.95, 0.05, "daily")))
    assert f"opencode: {LINE}" in line
    assert "not_registered" not in line and "not\\_registered" not in line


# --- budget unavailable ------------------------------------------------------

def test_budget_unavailable_line_in_all_three_outputs(monkeypatch):
    oc = _not_registered(None)
    assert f"  opencode: {ERR}" in _run_status(monkeypatch, oc)
    assert f"  *opencode*: {ERR}" in _run_limits(monkeypatch, oc)
    assert f"opencode: {ERR}" in _run_heartbeat(oc)


# --- capacity log ------------------------------------------------------------

def test_capacity_log_writes_real_rest_percent_with_avail_false(tmp_path):
    heartbeat._append_capacity_log(AllLimits(opencode=_not_registered(KeyBudget(3.0, 2.95, 0.05, "daily"))))
    assert _capacity_rows(tmp_path) == ["opencode | 98.3 | false"]


def test_capacity_log_keeps_minus_one_without_budget(tmp_path):
    heartbeat._append_capacity_log(AllLimits(opencode=_not_registered(None)))
    assert _capacity_rows(tmp_path) == ["opencode | -1.0 | false"]


def test_capacity_log_keeps_minus_one_for_key_without_limit(tmp_path):
    heartbeat._append_capacity_log(AllLimits(opencode=_not_registered(KeyBudget(None, None, 0.05, None))))
    assert _capacity_rows(tmp_path) == ["opencode | -1.0 | false"]


def test_capacity_log_available_registered_row_unchanged(tmp_path):
    oc = ProviderLimits(available=True, remaining_pct=80.0, usd=KeyBudget(3.0, 2.4, 0.6, "daily"))
    heartbeat._append_capacity_log(AllLimits(opencode=oc))
    assert _capacity_rows(tmp_path) == ["opencode | 80.0 | true"]


def test_capacity_log_registered_below_min_writes_real_rest(tmp_path):
    # Registered but under OPENCODE_MIN_REMAINING_USD: real rest with avail false (was -1.0).
    oc = ProviderLimits(available=False, remaining_pct=3.3, error="below OPENCODE_MIN_REMAINING_USD",
                        usd=KeyBudget(3.0, 0.1, 2.9, "daily"))
    heartbeat._append_capacity_log(AllLimits(opencode=oc))
    assert _capacity_rows(tmp_path) == ["opencode | 3.3 | false"]
