"""Tests for /kette and /kette_render (ADR-008), pattern of test_telegram_freigabe.py.

No real process and no real Telegram message: subprocess.run and send_message are mocked.
"""

import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from telegram_listener import _KETTE_BEREICHE, TelegramListener

TEST_CHAT_ID = "99999999"
KOPF = ["-X", "utf8"]


def _msg(text: str, *, chat_id: str = TEST_CHAT_ID, message_id: int = 4711) -> dict:
    return {"chat": {"id": int(chat_id)}, "text": text, "message_id": message_id}


def _done(returncode: int = 0, stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)


def _wait_idle(listener: TelegramListener, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if listener._kette_lock.acquire(blocking=False):
            listener._kette_lock.release()
            return
        time.sleep(0.01)
    raise AssertionError("worker did not release the lock")


def _texts(mock_send) -> list[str]:
    return [c.args[0] for c in mock_send.call_args_list]


@pytest.fixture
def kette_env(tmp_path, monkeypatch):
    python = tmp_path / "python.exe"
    befehl = tmp_path / "kette.py"
    cwd = tmp_path / "wl"
    python.write_text(""), befehl.write_text(""), cwd.mkdir()
    monkeypatch.setattr("telegram_listener.TELEGRAM_CHAT_ID", TEST_CHAT_ID)
    monkeypatch.setattr("telegram_listener.KETTE_PYTHON", str(python))
    monkeypatch.setattr("telegram_listener.KETTE_BEFEHL", str(befehl))
    monkeypatch.setattr("telegram_listener.KETTE_CWD", str(cwd))
    with patch("telegram_listener.send_message") as send:
        yield SimpleNamespace(python=str(python), befehl=str(befehl), cwd=str(cwd), send=send,
                              listener=TelegramListener(threading.Event()))


def _run(env, text: str, result=None):
    """Send the command, wait for the worker, return the mocked subprocess.run."""
    with patch("telegram_listener.subprocess.run", return_value=result or _done(0)) as run:
        env.listener._handle_message(_msg(text))
        _wait_idle(env.listener)
    return run


# ---------------------------------------------------------------------------
# Wort -> Argument
# ---------------------------------------------------------------------------

def test_kette_without_words_starts_with_base_argv_exactly(kette_env):
    run = _run(kette_env, "/kette")
    run.assert_called_once()
    assert run.call_args.args[0] == [kette_env.python, *KOPF, kette_env.befehl,
                                     "start", "--fern", "--bericht-telegram"]
    kw = run.call_args.kwargs
    assert kw["shell"] is False and kw["cwd"] == kette_env.cwd and kw["timeout"] == 600
    assert kw["capture_output"] is True and kw["encoding"] == "utf-8"
    assert kw["env"]["PYTHONUTF8"] == "1"


@pytest.mark.parametrize("wort,erwartet", [
    ("ja", ["--vermerk", "ja"]),
    ("nein", ["--vermerk", "nein"]),
    ("ohnedocx", ["--ohne-docx"]),
    ("gleicheskleid", ["--gleiches-kleid"]),
    *[(b, ["--bereich", b]) for b in _KETTE_BEREICHE],
])
def test_each_word_maps_to_its_option(kette_env, wort, erwartet):
    run = _run(kette_env, f"/kette {wort}")
    assert run.call_args.args[0][len(KOPF) + 2:] == ["start", "--fern", "--bericht-telegram", *erwartet]


def test_words_are_case_insensitive_and_combined_in_fixed_order(kette_env):
    run = _run(kette_env, "/kette GleichesKleid  OhneDocx Braut JA")
    assert run.call_args.args[0][len(KOPF) + 3:] == [
        "--fern", "--bericht-telegram", "--vermerk", "ja", "--bereich", "braut",
        "--ohne-docx", "--gleiches-kleid"]


@pytest.mark.parametrize("text", [
    "/kette ja nein",
    "/kette braut eventmode",
    "/kette bar",
    "/kette ja hilfe",
    "/kette --vermerk ja",
    "/kette ja; rm",
])
def test_contradiction_or_unknown_word_gives_help_and_starts_nothing(kette_env, text):
    with patch("telegram_listener.subprocess.run") as run:
        kette_env.listener._handle_message(_msg(text))
    run.assert_not_called()
    assert "Kette starten" in _texts(kette_env.send)[-1]
    assert "ohnedocx" in _texts(kette_env.send)[-1]
    assert all(b in _texts(kette_env.send)[-1] for b in _KETTE_BEREICHE)


# ---------------------------------------------------------------------------
# /kette_render
# ---------------------------------------------------------------------------

def test_render_without_word(kette_env):
    run = _run(kette_env, "/kette_render")
    assert run.call_args.args[0] == [kette_env.python, *KOPF, kette_env.befehl,
                                     "render-neu", "--bericht-telegram"]
    assert run.call_args.kwargs["shell"] is False


def test_render_trotzdem_any_case(kette_env):
    run = _run(kette_env, "/KETTE_RENDER@wl_bot Trotzdem")
    assert run.call_args.args[0][-3:] == ["render-neu", "--bericht-telegram", "--trotzdem"]


@pytest.mark.parametrize("text", ["/kette_render ja", "/kette_render trotzdem noch", "/kette_render braut"])
def test_render_other_words_give_help(kette_env, text):
    with patch("telegram_listener.subprocess.run") as run:
        kette_env.listener._handle_message(_msg(text))
    run.assert_not_called()
    assert "kette" in _texts(kette_env.send)[-1] and "trotzdem" in _texts(kette_env.send)[-1]


# ---------------------------------------------------------------------------
# Schutz
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["PYTHON", "BEFEHL", "CWD"])
@pytest.mark.parametrize("text", ["/kette", "/kette_render"])
def test_missing_setting_means_not_set_up(kette_env, monkeypatch, name, text):
    monkeypatch.setattr(f"telegram_listener.KETTE_{name}", "")
    with patch("telegram_listener.subprocess.run") as run:
        kette_env.listener._handle_message(_msg(text))
    run.assert_not_called()
    assert "nicht eingerichtet" in _texts(kette_env.send)[-1]


@pytest.mark.parametrize("wert", ["relativ/pfad", "gibt-es-nicht"])
def test_relative_or_nonexistent_path_means_not_set_up(kette_env, monkeypatch, tmp_path, wert):
    monkeypatch.setattr("telegram_listener.KETTE_BEFEHL",
                        wert if wert.startswith("rel") else str(tmp_path / wert))
    with patch("telegram_listener.subprocess.run") as run:
        kette_env.listener._handle_message(_msg("/kette"))
    run.assert_not_called()
    assert "nicht eingerichtet" in _texts(kette_env.send)[-1]


@pytest.mark.parametrize("key,value", [
    ("forward_origin", {"type": "user"}), ("via_bot", {"id": 2}),
])
@pytest.mark.parametrize("text", ["/kette", "/kette_render"])
def test_forwarded_command_is_refused(kette_env, key, value, text):
    msg = _msg(text)
    msg[key] = value
    with patch("telegram_listener.subprocess.run") as run:
        kette_env.listener._handle_message(msg)
    run.assert_not_called()
    assert "nicht weiterleiten" in _texts(kette_env.send)[-1]


def test_foreign_chat_gets_no_process_and_no_answer(kette_env):
    with patch("telegram_listener.subprocess.run") as run:
        kette_env.listener._handle_message(_msg("/kette", chat_id="123"))
    run.assert_not_called()
    kette_env.send.assert_not_called()


@pytest.mark.parametrize("zweiter", ["/kette", "/kette_render"])
def test_second_command_during_a_run_is_refused(kette_env, zweiter):
    started, release = threading.Event(), threading.Event()

    def _blocking_run(*_a, **_k):
        started.set()
        assert release.wait(5)
        return _done(0)

    with patch("telegram_listener.subprocess.run", side_effect=_blocking_run) as run:
        kette_env.listener._handle_message(_msg("/kette"))
        assert started.wait(5)
        kette_env.listener._handle_message(_msg(zweiter))
        assert "läuft schon" in _texts(kette_env.send)[-1]
        release.set()
        _wait_idle(kette_env.listener)
    assert run.call_count == 1


# ---------------------------------------------------------------------------
# Bestätigung und Ergebnis
# ---------------------------------------------------------------------------

def test_acknowledgement_precedes_the_result_and_is_not_a_command(kette_env):
    order: list[str] = []
    kette_env.send.side_effect = lambda *_a, **_k: order.append("send")

    def _run(*_a, **_k):
        order.append("run")
        return _done(0)

    with patch("telegram_listener.subprocess.run", side_effect=_run):
        kette_env.listener._handle_message(_msg("/kette"))
        _wait_idle(kette_env.listener)
    assert order == ["send", "run"]  # worker waits for the receipt, so the receipt comes first
    assert "Kette wird gestartet" in _texts(kette_env.send)[0]
    assert not _texts(kette_env.send)[0].startswith("/")


def test_no_acknowledgement_when_the_thread_cannot_start(kette_env):
    with patch("telegram_listener.threading.Thread.start", side_effect=RuntimeError("no")), \
            patch("telegram_listener.subprocess.run") as run:
        kette_env.listener._handle_message(_msg("/kette"))
    run.assert_not_called()
    texts = _texts(kette_env.send)
    assert len(texts) == 1 and "nicht gestartet" in texts[0] and "RuntimeError" in texts[0]
    assert kette_env.listener._kette_lock.acquire(blocking=False)  # lock was given back


@pytest.mark.parametrize(("text", "code"), [
    ("/kette", 0), ("/kette", 1), ("/kette", 3), ("/kette_render", 0), ("/kette_render", 3),
])
def test_self_reported_exits_send_no_stderr(kette_env, code, text):
    _run(kette_env, text, _done(code, "Traceback: geheim"))
    assert len(_texts(kette_env.send)) == 1  # only the acknowledgement


def test_render_exit_1_is_not_self_reported(kette_env):
    # render-neu gibt 1 auch bei Lese-/JSON-Fehlern zurueck, bevor es einen Bericht sendet
    _run(kette_env, "/kette_render", _done(1, "FEHLER: steuerung.json ist kein JSON"))
    texts = _texts(kette_env.send)
    assert len(texts) == 2
    assert "Render-Neustart" in texts[-1] and "Exit 1" in texts[-1] and "kein JSON" in texts[-1]


def test_exit_2_reports_the_last_15_stderr_lines(kette_env):
    stderr = "\n".join(f"zeile{i}" for i in range(1, 21)) + "\n\n  \n"
    _run(kette_env, "/kette", _done(2, stderr))
    text = _texts(kette_env.send)[-1]
    assert "Exit 2" in text and "Kette" in text
    assert "zeile20" in text and "zeile6" in text and "zeile5" not in text


def test_exit_2_blackens_secrets_in_the_stderr_tail(kette_env):
    # ADR-008: Geheimnisse gehen nie im stderr-Ende per Telegram zurueck (wie /posten)
    bot = "123456789:" + "A" * 35
    stderr = f"Authorization: Bearer abc.def.ghi\nPOST https://api.telegram.org/bot{bot}/sendMessage\n"
    _run(kette_env, "/kette", _done(2, stderr))
    text = _texts(kette_env.send)[-1]
    assert "abc.def.ghi" not in text and "A" * 35 not in text
    assert text.count("geschwärzt") == 2


def test_exit_2_caps_the_stderr_tail_at_1500_chars(kette_env):
    zeilen = [f"{i:02d}" + "x" * 200 for i in range(15)]  # 15 Zeilen, zusammen 3044 Zeichen
    _run(kette_env, "/kette", _done(2, "\n".join(zeilen)))
    text = _texts(kette_env.send)[-1]
    kopf, tail = text.split("\n", 1)
    assert "Exit 2" in kopf
    assert len(tail) == 1500 and tail.endswith(zeilen[-1]) and zeilen[0] not in tail


def test_timeout_reports_abort_and_frees_the_lock(kette_env):
    err = subprocess.TimeoutExpired(cmd="x", timeout=600)
    with patch("telegram_listener.subprocess.run", side_effect=err):
        kette_env.listener._handle_message(_msg("/kette"))
        _wait_idle(kette_env.listener)
    text = _texts(kette_env.send)[-1]
    assert "10 min abgebrochen" in text and "Stand unklar" in text


def test_start_error_reports_exception_type_only(kette_env):
    with patch("telegram_listener.subprocess.run", side_effect=PermissionError("secret path")):
        kette_env.listener._handle_message(_msg("/kette"))
        _wait_idle(kette_env.listener)
    text = _texts(kette_env.send)[-1]
    assert "PermissionError" in text and "secret path" not in text


def test_help_lists_both_commands(kette_env):
    kette_env.listener._handle_message(_msg("/help"))
    text = _texts(kette_env.send)[-1]
    assert "/kette " in text and "/kette\\_render" in text
