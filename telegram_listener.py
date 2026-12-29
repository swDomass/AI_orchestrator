"""
Bidirectional Telegram listener for the AI Orchestrator.

Runs as a daemon thread during --watch mode. Uses long-polling (getUpdates)
to receive messages — no webhooks, no extra dependencies.

Supported commands:
  /help              — list all commands
  /status            — queue size + per-provider limit summary
  /limits            — detailed per-provider limits
  /pause             — pause orchestrator task processing
  /resume            — resume orchestrator task processing
  /abo               — bill Claude via the subscription
  /api               — bill Claude via API credits (lifts a block)
  /approve [cat]     — approve pending approval request
  /approve-all <cat> — session-wide preapproval for category
  /deny              — deny pending approval request
  /skip              — skip risky action, continue task
  /pick N            — pick usage suggestion (1-3)
  /decline           — dismiss usage suggestions
  /cancel-shutdown   — cancel pending shutdown countdown
  /task              — append free-form task to queue
  /review [cwd]      — queue review-loop task
  /security [cwd]    — queue security-audit task
  /audit [cwd]       — queue deep-security-audit task
  /dev <desc>        — queue dev-loop task
  /critique <plan>   — queue critical-review task
  /brainstorm <topic>— queue brainstorm task
  /pr-fix <key>      — queue dev-loop for PR <owner/repo#N> (used by PR-Babysitter report-only)
  /pr-ignore <key>   — suppress PR <owner/repo#N> until its state changes
  /posten_<Kennung>[_<plattform>] — Freigabe: startet den konfigurierten Upload-Befehl (ADR-007)
  /kette [Wörter]    — startet die Verarbeitungskette fern (ADR-008)
  /kette_render [trotzdem] — startet nur den Render-Schritt neu (ADR-008)

Any other text is forwarded to the best available AI provider and the
response is sent back to the same chat.
"""

import collections
import json
import logging
import os
import re
import subprocess
import threading
import urllib.parse
import urllib.request
from pathlib import Path

import claude_billing
import idempotency
import memory as memory_module
from config import (
    FREIGABE_POSTEN_BEFEHL,
    FREIGABE_POSTEN_CWD,
    FREIGABE_POSTEN_PYTHON,
    KETTE_BEFEHL,
    KETTE_CWD,
    KETTE_PYTHON,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    TELEGRAM_CHAT_THINKING_SEC,
    TELEGRAM_CHAT_TIMEOUT_SEC,
    TELEGRAM_ENABLED,
    TELEGRAM_MAX_TASK_LENGTH,
    get_system_prompt,
)
from dispatcher import select_provider
from limits import display_provider_names, get_limits, opencode_status_text
from notifier import send_message
from providers.base import BaseProvider
from queue_manager import CWD_RE, append_task, extract_cwd, read_queue

logger = logging.getLogger("telegram-listener")

_API_BASE = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
_SHUTDOWN_TAG_RE = re.compile(r"(?i)(?<!\S)#shutdown(?=\s|$)")

# /posten_<12 Hex>[_<plattform>] — Freigabe-Befehl (ADR-007). Telegram-Befehle bestehen
# aus [a-z0-9_]; _parse_command hat den Text schon kleingeschrieben.
_POSTEN_RE = re.compile(r"/posten_([0-9a-f]{12})(?:_(google|facebook|youtube|pinterest|instagram))?")
_POSTEN_TIMEOUT_SEC = 1800
# Ergebnis-Codes des Posten-Prozesses, der sein Ergebnis selbst meldet (Telegram-Bericht
# kommt vom Tor): 0 ok, 3 abgelehnt, 4 unklar, 5 Fehler gemeldet. Exit 1 ist ein Absturz
# (Traceback) und jeder andere Code ebenso: dann meldet der Listener das Ende von stderr.
_POSTEN_SELF_REPORTED_EXITS = frozenset({0, 3, 4, 5})
# Der Kindprozess schreibt UTF-8 (Emoji im Bericht); ohne das nimmt er unter Windows cp1252.
_POSTEN_ENV_UTF8 = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
# A forwarded or bot-relayed message is never a direct approval (R4-O 1).
_POSTEN_FORWARD_KEYS = ("forward_origin", "forward_date", "forward_from", "forward_from_chat", "via_bot")
# Secrets that must not travel back through Telegram in the stderr tail (R4-O 2).
_POSTEN_SECRET_RE = re.compile(
    r"Bearer\s+\S+"
    r"|access_token=[^&\s]+"
    r"|ya29\.[\w.-]+"
    r"|1//[\w-]{20,}"
    r"|EAA[A-Za-z0-9]{20,}"
    r"|pina_[A-Za-z0-9]{20,}"
    r"|\d{6,}:[A-Za-z0-9_-]{30,}"
)


def _redact_posten_secrets(text: str) -> str:
    return _POSTEN_SECRET_RE.sub("<geschwärzt>", text)


# /kette und /kette_render — Kettenstart von unterwegs (ADR-008). Gleiche Schutzregeln
# wie /posten (nur Haupt-Chat, nicht weitergeleitet, Single-Flight, kein Shell, kein KI).
_KETTE_TIMEOUT_SEC = 600
# Bereichswerte der Gegenstelle. Quelle (nur gelesen, nicht importiert):
# WL-SocialMedia/src/wl_socialmedia/kette/bereich.py, BEREICHE. Ändert sich dort etwas, hier nachziehen.
_KETTE_BEREICHE = ("braut", "eventmode", "brautmutter", "brautjungfern")
_KETTE_BEREICHE_TXT = " / ".join(_KETTE_BEREICHE)
# Exits, die der Zielbefehl selbst per Telegram meldet (--bericht-telegram), je Befehl:
# `start` meldet 0, 1, 3 selbst (auch Ausnahmen); `render-neu` gibt 1 auch bei Lese-/JSON-
# Fehlern und bei Ausnahmen in cli.main zurueck, OHNE Telegram-Bericht -> dort nur 0 und 3.
# Jeder andere Exit (2 Aufruffehler, Absturz) meldet der Listener mit dem Ende von stderr.
_KETTE_SELF_REPORTED_EXITS = {"Kette": frozenset({0, 1, 3}), "Render-Neustart": frozenset({0, 3})}
_KETTE_STDERR_LINES = 15
_KETTE_NOT_SET_UP = "❌ Kettenstart ist auf diesem Rechner nicht eingerichtet."
_KETTE_HELP = (
    "ℹ️ *Kette starten:* /kette \\[Wörter\\]\n"
    "Wörter \\(Groß\\-/Kleinschreibung egal\\):\n"
    "ja / nein — Vermerk setzen bzw\\. nicht setzen\n"
    f"{_KETTE_BEREICHE_TXT} — Bereich festlegen \\(nur einer\\)\n"
    "ohnedocx — ohne Word\\-Bericht\n"
    "gleicheskleid — gleiches Kleid wie zuletzt\n\n"
    "Nur Render neu: /kette\\_render \\[trotzdem\\]"
)


# ---- Slash command catalog (task-creation commands) ----
# Layout per entry:
#   tool_tag:        the #tool:<name> to inject into the queue line
#   subject_is_cwd:  True = positional arg IS the cwd (e.g. /review D:\foo)
#                    False = positional arg is description/topic; cwd comes from
#                    explicit cwd: tag or per-chat last-cwd memory
#   subject_is_file: True = positional arg is a file path; cwd = parent dir
#                    (only used for /critique)
#   template:        Markdown template for the task line. Placeholders:
#                    {subject} = positional arg (or stripped description)
_SLASH_TOOL_COMMANDS: dict[str, dict] = {
    "/review": {
        "tool_tag": "review-loop",
        "subject_is_cwd": True,
        "subject_is_file": False,
        "template": "Review pending changes in {subject}",
    },
    "/security": {
        "tool_tag": "security-audit",
        "subject_is_cwd": True,
        "subject_is_file": False,
        "template": "Security scan {subject}",
    },
    "/audit": {
        "tool_tag": "deep-security-audit",
        "subject_is_cwd": True,
        "subject_is_file": False,
        "template": "Deep security audit {subject}",
    },
    "/dev": {
        "tool_tag": "dev-loop",
        "subject_is_cwd": False,
        "subject_is_file": False,
        "template": "{subject}",
    },
    "/critique": {
        "tool_tag": "critical-review",
        "subject_is_cwd": False,
        "subject_is_file": True,
        "template": "Critical review of {subject}",
    },
    "/brainstorm": {
        "tool_tag": "brainstorm",
        "subject_is_cwd": False,
        "subject_is_file": False,
        "template": "Brainstorm: {subject}",
    },
}


def _fmt_time(seconds: int) -> str:
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    if s or not parts:
        parts.append(f"{s}s")
    return " ".join(parts)


def _escape_telegram_markdown(text: str) -> str:
    """Escape Telegram legacy Markdown control chars in dynamic text."""
    escaped = []
    for ch in str(text):
        if ch in "\\_*`[]()":
            escaped.append("\\")
        escaped.append(ch)
    return "".join(escaped)


def _escape_legacy_markdown(text: str) -> str:
    """Escape only what legacy Markdown knows (backslash, underscore, asterisk,
    backtick, opening bracket); a backslash before ``(`` or ``)`` stays visible."""
    return "".join("\\" + ch if ch in "\\_*`[" else ch for ch in str(text))


def _parse_command(text: str) -> tuple[str, str] | None:
    """Parse a Telegram command and optional argument string.

    Returns (command, args) with the command lowercased and any @bot suffix removed.
    For non-command text, returns None.
    """
    if not text.startswith("/"):
        return None

    head, sep, tail = text.partition(" ")
    command = head.split("@", 1)[0].lower()
    args = tail if sep else ""
    return command, args


def _api_get(method: str, params: dict) -> dict | None:
    """Call a Telegram Bot API GET method. Returns parsed JSON or None on error."""
    url = f"{_API_BASE}/{method}?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=35) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        logger.warning("API error (%s): %s", method, e)
        return None


class _SlashCommandError(Exception):
    """Raised when a slash command cannot be resolved into a valid task line."""


def _validate_cwd(path: str) -> str | None:
    """Validate a cwd-like path via queue_manager.extract_cwd (which checks
    existence + ALLOWED_CWD_ROOTS membership). Returns the canonical resolved
    path or None if invalid."""
    return extract_cwd(f"x cwd:{path}")


class _RateLimiter:
    """Simple sliding-window rate limiter (per-action)."""

    def __init__(self, max_calls: int, window_sec: float) -> None:
        self._max_calls = max_calls
        self._window = window_sec
        self._timestamps: collections.deque[float] = collections.deque(maxlen=max_calls)
        self._lock = threading.Lock()

    def allow(self) -> bool:
        import time
        now = time.time()
        with self._lock:
            # Remove expired timestamps from the front
            while self._timestamps and now - self._timestamps[0] >= self._window:
                self._timestamps.popleft()
            if len(self._timestamps) >= self._max_calls:
                return False
            self._timestamps.append(now)
            return True


class TelegramListener:
    """
    Long-poll Telegram for incoming messages and dispatch them.

    Thread safety:
    - pause_event is set/cleared only from the listener thread.
    - _chat_sem limits concurrent AI chat calls to 1.
    - select_provider / get_limits are safe after the base.py lock fix.
    """

    def __init__(self, pause_event: threading.Event) -> None:
        self._pause_event = pause_event
        self._stop_event = threading.Event()
        self._chat_sem = threading.Semaphore(1)
        self._thread = threading.Thread(target=self._poll_loop, name="TelegramListener", daemon=True)
        # Rate limiters: 20 commands/min, 5 AI chats/min, 10 task adds/min
        self._cmd_limiter = _RateLimiter(max_calls=20, window_sec=60)
        self._chat_limiter = _RateLimiter(max_calls=5, window_sec=60)
        self._task_limiter = _RateLimiter(max_calls=10, window_sec=60)
        # Per-chat last-used cwd (RAM only) for slash commands that may omit it.
        self._last_cwd_per_chat: dict[str, str] = {}
        # Single-Flight fuer /posten_...: hoechstens ein Upload-Prozess gleichzeitig.
        self._posten_lock = threading.Lock()
        # Single-Flight fuer /kette und /kette_render (gemeinsam): hoechstens ein Kettenprozess.
        self._kette_lock = threading.Lock()

    def start(self) -> None:
        if not TELEGRAM_ENABLED:
            logger.info("Telegram nicht konfiguriert, Listener wird nicht gestartet.")
            return
        self._thread.start()
        logger.info("Gestartet (long-polling).")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1)

    # ------------------------------------------------------------------
    # Internal: polling loop
    # ------------------------------------------------------------------

    def _poll_loop(self) -> None:
        offset = self._sync_to_latest_offset()
        if offset is None:
            return

        while not self._stop_event.is_set():
            resp = _api_get("getUpdates", {
                "offset": offset,
                "timeout": 30,
                "allowed_updates": json.dumps(["message"]),
            })
            if resp is None or not resp.get("ok"):
                # Wait briefly before retrying to avoid hammering on persistent errors
                self._stop_event.wait(5)
                continue

            for update in resp.get("result", []):
                offset = update["update_id"] + 1
                msg = update.get("message")
                if msg:
                    try:
                        self._handle_message(msg)
                    except Exception as e:
                        logger.error("Unhandled error while processing Telegram message: %s", e, exc_info=True)

    def _sync_to_latest_offset(self) -> int | None:
        """Drop pending backlog once on startup so only new commands are processed."""
        while not self._stop_event.is_set():
            resp = _api_get("getUpdates", {
                "offset": -1,
                "limit": 1,
                "timeout": 0,
                "allowed_updates": json.dumps(["message"]),
            })
            if resp is None or not resp.get("ok"):
                self._stop_event.wait(5)
                continue

            updates = resp.get("result", [])
            if updates:
                return updates[-1]["update_id"] + 1
            return 0
        return None

    # ------------------------------------------------------------------
    # Internal: message dispatch
    # ------------------------------------------------------------------

    def _handle_message(self, msg: dict) -> None:
        """Route an incoming message to command handler or AI chat."""
        # Security: only accept messages from the configured chat
        chat_id = str(msg.get("chat", {}).get("id", ""))
        if chat_id != str(TELEGRAM_CHAT_ID):
            return

        text = (msg.get("text") or "").strip()
        if not text:
            return

        parsed_command = _parse_command(text)

        # Cancel any pending shutdown on ANY incoming message
        try:
            from shutdown import cancel_shutdown
            from shutdown import shutdown_pending as _sp
            if _sp.is_set():
                cancel_shutdown()
                send_message("✋ Shutdown abgebrochen.")
                # If it's a command, let it proceed to command handling.
                # If it's just plain text, return early to avoid it being sent to AI chat.
                if not parsed_command:
                    return
        except Exception:
            pass

        # Detect #shutdown in plain text (not a command)
        if not parsed_command and _SHUTDOWN_TAG_RE.search(text):
            self._handle_shutdown_request()
            # Still process as chat if the message also contains other text
            # (but not as AI chat — shutdown is the action)
            return

        # Commands (rate-limited)
        if parsed_command:
            command, command_args = parsed_command
            if command == "/task":
                if not self._task_limiter.allow():
                    send_message("⏳ Zu viele Task-Anfragen. Bitte kurz warten.")
                    return
                if not command_args.strip():
                    send_message("ℹ️ Verwendung: `/task Beschreibung des Tasks`")
                else:
                    self._cmd_add_task(command_args)
            elif command in _SLASH_TOOL_COMMANDS:
                if not self._task_limiter.allow():
                    send_message("⏳ Zu viele Task-Anfragen. Bitte kurz warten.")
                    return
                self._cmd_slash_tool(command, command_args, msg)
            elif not self._cmd_limiter.allow():
                send_message("⏳ Zu viele Befehle. Bitte kurz warten.")
            elif command.startswith("/posten"):
                self._cmd_posten(command, command_args, msg)
            elif command in ("/kette", "/kette_render"):
                self._cmd_kette(command, command_args, msg)
            elif command == "/help":
                self._cmd_help()
            elif command == "/status":
                self._cmd_status()
            elif command == "/limits":
                self._cmd_limits()
            elif command == "/pause":
                self._cmd_pause()
            elif command == "/resume":
                self._cmd_resume()
            elif command in ("/abo", "/api"):
                self._cmd_billing(command[1:])
            elif command == "/approve":
                self._cmd_approve(command_args)
            elif command == "/approve-all":
                self._cmd_approve_all(command_args)
            elif command == "/deny":
                self._cmd_deny()
            elif command == "/reject":
                self._cmd_reject(command_args)
            elif command == "/skip":
                self._cmd_skip()
            elif command == "/pick":
                self._cmd_pick(command_args)
            elif command == "/decline":
                self._cmd_decline()
            elif command == "/cancel-shutdown":
                self._cmd_cancel_shutdown()
            elif command == "/unblock":
                self._cmd_unblock(command_args)
            elif command == "/drop":
                self._cmd_drop(command_args)
            elif command == "/retry":
                self._cmd_retry(command_args)
            elif command == "/pr-fix":
                self._cmd_pr_fix(command_args, msg)
            elif command == "/pr-ignore":
                self._cmd_pr_ignore(command_args, msg)
            return

        # AI chat (rate-limited, spawned in worker thread)
        if not self._chat_limiter.allow():
            send_message("⏳ Zu viele KI-Anfragen. Bitte kurz warten.")
            return
        t = threading.Thread(target=self._handle_chat, args=(text,), daemon=True)
        t.start()

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Slash tool-commands (#32 — task creation shortcuts)
    # ------------------------------------------------------------------

    def _cmd_slash_tool(self, command: str, args: str, msg: dict) -> None:
        """Translate a slash-command into a queue task line."""
        spec = _SLASH_TOOL_COMMANDS[command]
        chat_id = str(msg.get("chat", {}).get("id", ""))

        subject_raw, explicit_cwd = self._extract_subject_and_cwd(args)

        try:
            cwd, subject = self._resolve_cwd_and_subject(
                spec=spec,
                subject_raw=subject_raw,
                explicit_cwd=explicit_cwd,
                chat_id=chat_id,
                command=command,
            )
        except _SlashCommandError as e:
            send_message(f"❌ {_escape_telegram_markdown(str(e))}")
            return

        # Build the task line. The trailing #tool: tag drives orchestrator routing.
        task_line = (
            spec["template"].format(subject=subject)
            + f" cwd:{cwd} #tool:{spec['tool_tag']}"
        )

        if len(task_line) > TELEGRAM_MAX_TASK_LENGTH:
            send_message(f"❌ Task zu lang ({len(task_line)} Zeichen, max {TELEGRAM_MAX_TASK_LENGTH}).")
            return

        # Idempotency: Telegram message_id is the natural bucket. A redelivered
        # update (rare with offset-tracking) gets dropped here.
        message_id = msg.get("message_id")
        if message_id is not None:
            new = idempotency.check_and_record(
                source="telegram_slash",
                payload=task_line,
                bucket_ts=message_id,
            )
            if not new:
                send_message("ℹ️ Task wurde bereits verarbeitet (Duplikat ignoriert).")
                return

        if not append_task(task_line):
            send_message("❌ Task konnte nicht zur Queue hinzugefügt werden (Schreibfehler).")
            logger.error("Slash-Task konnte nicht gespeichert werden: %s", task_line[:80])
            return

        # Remember the cwd for this chat — enables `/review` (no args) next time.
        self._last_cwd_per_chat[chat_id] = cwd

        safe = task_line[:200].replace("`", "'")
        send_message(f"✅ Task zur Queue hinzugefügt:\n`{safe}`")
        logger.info("Slash-Task hinzugefügt (%s): %s", command, task_line[:80])

    def _extract_subject_and_cwd(self, args: str) -> tuple[str, str | None]:
        """Split args into (subject, explicit_cwd). Explicit cwd: tag wins."""
        cwd_match = CWD_RE.search(args)
        if not cwd_match:
            return args.strip(), None
        explicit_cwd = (cwd_match.group(1) or cwd_match.group(2) or "").strip()
        subject = CWD_RE.sub("", args).strip()
        return subject, explicit_cwd

    def _resolve_cwd_and_subject(
        self,
        *,
        spec: dict,
        subject_raw: str,
        explicit_cwd: str | None,
        chat_id: str,
        command: str,
    ) -> tuple[str, str]:
        """Resolve cwd and final subject for the slash command. Raises _SlashCommandError."""
        cwd: str | None = None
        subject = subject_raw

        # Priority 1: explicit cwd: tag wins over everything else.
        if explicit_cwd:
            cwd = _validate_cwd(explicit_cwd)
            if not cwd:
                raise _SlashCommandError(
                    f"cwd '{explicit_cwd}' ist ungültig (existiert nicht oder außerhalb ALLOWED_CWD_ROOTS)"
                )
            # For description/file-required commands, an empty subject after stripping
            # cwd: is still a usage error.
            if not subject and not spec["subject_is_cwd"]:
                if spec["subject_is_file"]:
                    raise _SlashCommandError(f"Verwendung: `{command} <plan.md> cwd:<pfad>`")
                raise _SlashCommandError(f"Verwendung: `{command} <beschreibung> cwd:<pfad>`")
            # Subject-is-cwd commands with an explicit cwd: tag use the cwd in the template.
            if spec["subject_is_cwd"]:
                subject = cwd

        # Priority 2: subject IS the cwd (/review, /security, /audit).
        elif spec["subject_is_cwd"]:
            if not subject:
                # Fall back to per-chat last-cwd
                cwd = self._last_cwd_per_chat.get(chat_id)
                if not cwd:
                    raise _SlashCommandError(
                        f"Verwendung: `{command} <pfad>` oder vorher `/review <pfad>` für last-cwd."
                    )
            else:
                cwd = _validate_cwd(subject)
                if not cwd:
                    raise _SlashCommandError(
                        f"cwd '{subject}' ist ungültig (existiert nicht oder außerhalb ALLOWED_CWD_ROOTS)"
                    )
                # Subject for these commands is the cwd itself — used in template
                subject = cwd

        # Priority 3: subject is a file path (/critique) — cwd = parent dir.
        elif spec["subject_is_file"]:
            if not subject:
                raise _SlashCommandError(f"Verwendung: `{command} <plan.md>`")
            from pathlib import Path
            plan_path = Path(subject)
            if not plan_path.is_absolute() or not plan_path.exists():
                raise _SlashCommandError(f"Plan-Datei '{subject}' nicht gefunden (absoluten Pfad angeben)")
            cwd = _validate_cwd(str(plan_path.parent))
            if not cwd:
                raise _SlashCommandError(
                    f"Verzeichnis der Plan-Datei ist außerhalb ALLOWED_CWD_ROOTS: {plan_path.parent}"
                )

        # Priority 4: description-only commands (/dev, /brainstorm) — use last-cwd.
        else:
            if not subject:
                raise _SlashCommandError(f"Verwendung: `{command} <beschreibung> cwd:<pfad>`")
            cwd = self._last_cwd_per_chat.get(chat_id)
            if not cwd:
                raise _SlashCommandError(
                    "Kein cwd. Setze einen mit `cwd:<pfad>` oder vorher `/review <pfad>` für last-cwd."
                )

        return cwd, subject

    # ------------------------------------------------------------------
    # Help
    # ------------------------------------------------------------------

    def _cmd_help(self) -> None:
        send_message(
            "🤖 *AI Orchestrator – Befehle*\n\n"
            "/task \\<beschreibung\\> — Task zur Queue hinzufügen\n"
            "/review \\[pfad\\] — Review\\-Loop Task einreihen\n"
            "/security \\[pfad\\] — Security\\-Audit Task einreihen\n"
            "/audit \\[pfad\\] — Deep\\-Security\\-Audit Task einreihen\n"
            "/dev \\<desc\\> cwd:\\<pfad\\> — Dev\\-Loop Task einreihen\n"
            "/critique \\<plan\\.md\\> — Critical\\-Review Task einreihen\n"
            "/brainstorm \\<topic\\> — Brainstorm Task einreihen\n"
            "/status — Queue\\-Größe \\+ Provider\\-Übersicht\n"
            "/limits — Detaillierte Provider\\-Limits\n"
            "/pause  — Task\\-Verarbeitung pausieren\n"
            "/resume — Task\\-Verarbeitung fortsetzen\n"
            "/abo — Claude übers Abo abrechnen\n"
            "/api — Claude übers API\\-Guthaben \\(hebt Sperre auf\\)\n"
            "/approve \\[kategorie\\] — Ausstehende Aktion genehmigen\n"
            "/approve\\-all \\<kategorie\\> — Session\\-Freigabe für Kategorie\n"
            "/deny  — Ausstehende Aktion ablehnen\n"
            "/reject \\<run_id\\> \\[criterion\\] \\[grund\\] — Investigation\\-Approval ablehnen\n"
            "/skip  — Aktion überspringen, Task fortsetzen\n"
            "/pick N — Vorschlag N auswählen \\(1\\-3\\)\n"
            "/decline — Vorschläge ablehnen\n"
            "/cancel\\-shutdown — Geplanten Shutdown abbrechen\n"
            "/pr\\-fix \\<owner/repo\\#N\\> — PR\\-Fix zur Queue \\(dev\\-loop\\)\n"
            "/pr\\-ignore \\<owner/repo\\#N\\> — PR bis zur nächsten Statusänderung ignorieren\n"
            "/posten\\_\\<Kennung\\>\\[\\_\\<plattform\\>\\] — Freigabe: Upload der Vorschau starten\n"
            "/kette \\[wörter\\] — Verarbeitungskette starten \\(Hilfe: /kette hilfe\\)\n"
            "/kette\\_render \\[trotzdem\\] — Nur den Render\\-Schritt neu starten\n"
            "/help   — Diese Hilfe\n\n"
            "\\#shutdown in Text → Shutdown einplanen\n"
            "Beliebiger Text → sofortige KI\\-Antwort"
        )

    def _cmd_status(self) -> None:
        tasks = read_queue()
        limits = get_limits()

        lines = [f"📊 *Status*\n\nQueue: {len(tasks)} offene Task(s)\n"]
        # Derived from AllLimits' fields, filtered by policy — see
        # limits.display_provider_names(). A hand-written tuple stood here and
        # showed gemini (retired 2026-08-15) while never showing opencode.
        for name in display_provider_names():
            lim = getattr(limits, name, None)
            if lim is None:
                continue
            if name == "opencode":
                # Dollar display; text is already Markdown-safe (no extra escape).
                lines.append(f"  {name}: {opencode_status_text(lim)}")
            elif lim.available:
                status = f"✅ {lim.remaining_pct:.1f}%"
                reset = f" (reset ~{_fmt_time(lim.resets_in_sec)})" if lim.resets_in_sec else ""
                lines.append(f"  {name}: {status}{reset}")
            else:
                err = _escape_telegram_markdown(lim.error or "nicht verfügbar")
                lines.append(f"  {name}: ❌ {err}")

        try:
            lines.append("\n" + _escape_legacy_markdown(
                claude_billing.describe(claude_billing.status())))
        except Exception:
            logger.exception("Claude-Abrechnung fuer /status nicht ermittelbar")
        paused = " ⏸️ PAUSIERT" if self._pause_event.is_set() else ""
        lines.append(f"Orchestrator: {'läuft' + paused}")
        send_message("\n".join(lines))

    def _cmd_limits(self) -> None:
        limits = get_limits()
        lines = ["📋 *Provider Limits*\n"]
        # See _cmd_status() — same derived list, same reason.
        for name in display_provider_names():
            lim = getattr(limits, name, None)
            if lim is None:
                continue
            if name == "opencode":
                lines.append(f"  *{name}*: {opencode_status_text(lim)}")
            elif lim.available:
                reset = f", reset in {_fmt_time(lim.resets_in_sec)}" if lim.resets_in_sec else ""
                lines.append(f"  *{name}*: {lim.remaining_pct:.1f}% remaining{reset}")
            else:
                err = _escape_telegram_markdown(lim.error or "nicht verfügbar")
                lines.append(f"  *{name}*: ❌ {err}")
            # Per-window breakdown (Claude: five_hour + seven_day, Codex: primary + secondary)
            for wname, wdata in sorted(lim.windows.items()):
                label = wname.replace("_", "\\_")
                reset_w = f", reset in {_fmt_time(wdata.resets_in_sec)}" if wdata.resets_in_sec else ""
                lines.append(f"    {label}: {wdata.remaining_pct:.1f}%{reset_w}")
        send_message("\n".join(lines))

    def _cmd_pause(self) -> None:
        self._pause_event.set()
        send_message("⏸️ Orchestrator *pausiert*.\nNeue Tasks werden nicht verarbeitet.\n/resume zum Fortsetzen.")
        logger.info("Orchestrator durch Telegram pausiert.")

    def _cmd_billing(self, mode: str) -> None:
        try:
            st = claude_billing.set_mode(mode, source="telegram")
            text = _escape_legacy_markdown(claude_billing.describe(st))
            if st.get("lifted_block"):
                text += "\nSperre aufgehoben."
            send_message(text + "\nGilt ab dem nächsten Claude-Lauf.")
        except Exception:
            logger.exception("Claude-Abrechnungsschalter nicht gesetzt")
            send_message("❌ Schalter nicht gespeichert.")

    def _cmd_resume(self) -> None:
        self._pause_event.clear()
        send_message("▶️ Orchestrator *läuft wieder*.")
        logger.info("Orchestrator durch Telegram fortgesetzt.")

    # ------------------------------------------------------------------
    # Freigabe-Befehl /posten_<Kennung>[_<plattform>] (ADR-007)
    # ------------------------------------------------------------------

    @staticmethod
    def _posten_paths() -> tuple[tuple[str, str, str] | None, str]:
        """Configured paths, resolved per call (the checked values are the started values).

        Returns (paths, "") or (None, reason suffix).
        """
        raw = (FREIGABE_POSTEN_PYTHON, FREIGABE_POSTEN_BEFEHL, FREIGABE_POSTEN_CWD)
        if not all(raw):
            return None, ""
        if not all(Path(p).is_absolute() for p in raw):
            return None, " (Pfad muss absolut sein)"
        python, befehl, cwd = (str(Path(p).resolve()) for p in raw)
        if not (Path(python).is_file() and Path(befehl).is_file() and Path(cwd).is_dir()):
            return None, ""
        return (python, befehl, cwd), ""

    def _cmd_posten(self, command: str, args: str, msg: dict) -> None:
        """Start the configured upload command for one preview ID. No AI, no shell."""
        if any(msg.get(key) for key in _POSTEN_FORWARD_KEYS):
            send_message("❌ Freigabe nur direkt tippen, nicht weiterleiten.")
            return
        match = _POSTEN_RE.fullmatch(command)
        if not match:
            send_message("❌ Unbekannte Freigabe-Kennung.")
            return
        if args.strip():
            send_message("❌ Freigabe-Befehl ohne Zusatz senden.")
            return
        kennung, plattform = match.group(1), match.group(2)
        paths, problem = self._posten_paths()
        if paths is None:
            send_message(f"❌ Freigabe-Befehl nicht eingerichtet{problem}.")
            return
        python, befehl, cwd = paths
        if not self._posten_lock.acquire(blocking=False):
            send_message("⏳ Upload läuft schon – warte auf die Rückmeldung.")
            return
        argv = [python, "-X", "utf8", befehl, "freigabe", kennung]
        if plattform:
            argv += ["--plattform", plattform]
        argv += ["--nachricht-id", str(msg.get("message_id", 0))]
        # Start the worker first, acknowledge afterwards (R4-O 5): the receipt must not
        # claim a start that did not happen. Once started, the worker owns the lock; it
        # waits for the receipt so that a result never arrives before it.
        acknowledged = threading.Event()
        try:
            threading.Thread(
                target=self._run_posten, args=(kennung, plattform, argv, cwd, acknowledged),
                daemon=True,
            ).start()
        except BaseException as e:
            self._posten_lock.release()
            if not isinstance(e, Exception):
                raise
            logger.warning("Freigabe %s: Thread-Start fehlgeschlagen (%s)", kennung, type(e).__name__)
            send_message(f"❌ Freigabe {kennung}: Upload konnte nicht gestartet werden "
                         f"({_escape_telegram_markdown(type(e).__name__)}).")
            return
        suffix = f" – nur {plattform}" if plattform else ""
        try:
            send_message(f"Freigabe {kennung} erhalten – Upload startet{suffix}.")
        finally:
            acknowledged.set()

    def _run_posten(self, kennung: str, plattform: str | None, argv: list[str], cwd: str,
                    acknowledged: threading.Event | None = None) -> None:
        """Worker thread: run the upload command, report only unexpected outcomes."""
        try:
            if acknowledged is not None:
                acknowledged.wait(10)  # bounded: a hung receipt must not block the upload forever
            try:
                res = subprocess.run(
                    argv, cwd=cwd, timeout=_POSTEN_TIMEOUT_SEC, shell=False, check=False,
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    env={**os.environ, **_POSTEN_ENV_UTF8},
                )
            except subprocess.TimeoutExpired:
                logger.warning("Freigabe %s (%s): Timeout", kennung, plattform or "alle")
                send_message(f"❌ Freigabe {kennung}: nach 30 min abgebrochen – "
                             "Stand unklar, bitte in den Apps nachsehen.")
                return
            except Exception as e:
                logger.warning("Freigabe %s (%s): Start fehlgeschlagen (%s)",
                               kennung, plattform or "alle", type(e).__name__)
                send_message(f"❌ Freigabe {kennung}: Start fehlgeschlagen "
                             f"({_escape_telegram_markdown(type(e).__name__)}).")
                return
            logger.info("Freigabe %s (%s): Exit %s", kennung, plattform or "alle", res.returncode)
            if res.returncode in _POSTEN_SELF_REPORTED_EXITS:
                return
            stderr = _redact_posten_secrets(res.stderr or "")
            lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
            tail = "\n".join(lines[-5:])[-800:]
            text = f"❌ Freigabe {kennung}: Befehl endete mit Exit {res.returncode}"
            if tail:
                text += "\n" + _escape_telegram_markdown(tail)
            send_message(text)
        finally:
            self._posten_lock.release()

    # ------------------------------------------------------------------
    # Kettenstart /kette [Wörter] und /kette_render [trotzdem] (ADR-008)
    # ------------------------------------------------------------------

    @staticmethod
    def _kette_paths() -> tuple[str, str, str] | None:
        """Configured (python, befehl, cwd), resolved per call; None = nicht eingerichtet."""
        raw = (KETTE_PYTHON, KETTE_BEFEHL, KETTE_CWD)
        if not all(raw) or not all(Path(p).is_absolute() for p in raw):
            return None
        python, befehl, cwd = (str(Path(p).resolve()) for p in raw)
        if not (Path(python).is_file() and Path(befehl).is_file() and Path(cwd).is_dir()):
            return None
        return python, befehl, cwd

    @staticmethod
    def _kette_start_args(words: list[str]) -> list[str] | None:
        """Map the typed words to the target command's options; None = invalid (help)."""
        low = {w.lower() for w in words}
        vermerk = low & {"ja", "nein"}
        bereiche = low & set(_KETTE_BEREICHE)
        if len(vermerk) > 1 or len(bereiche) > 1:
            return None
        if low - {"ja", "nein", "ohnedocx", "gleicheskleid"} - set(_KETTE_BEREICHE):
            return None
        out: list[str] = []
        if vermerk:
            out += ["--vermerk", next(iter(vermerk))]
        if bereiche:
            out += ["--bereich", next(iter(bereiche))]
        if "ohnedocx" in low:
            out.append("--ohne-docx")
        if "gleicheskleid" in low:
            out.append("--gleiches-kleid")
        return out

    def _cmd_kette(self, command: str, args: str, msg: dict) -> None:
        """Start the configured chain command (start --fern / render-neu). No AI, no shell."""
        if any(msg.get(key) for key in _POSTEN_FORWARD_KEYS):
            send_message("❌ Kettenstart nur direkt tippen, nicht weiterleiten.")
            return
        words = args.split()
        render = command == "/kette_render"
        if render:
            if [w.lower() for w in words] not in ([], ["trotzdem"]):
                send_message(_KETTE_HELP)
                return
            options = ["--trotzdem"] if words else []
            sub = ["render-neu", "--bericht-telegram", *options]
            what, ack = "Render-Neustart", "🔄 Render-Neustart angestoßen …"
        else:
            options = self._kette_start_args(words)
            if options is None:
                send_message(_KETTE_HELP)
                return
            sub = ["start", "--fern", "--bericht-telegram", *options]
            what, ack = "Kette", (
                "🔄 Kette wird gestartet – wartet erst, bis input/ eine Minute ruhig ist, "
                "höchstens 7 Minuten …"
            )
        paths = self._kette_paths()
        if paths is None:
            send_message(_KETTE_NOT_SET_UP)
            return
        python, befehl, cwd = paths
        if not self._kette_lock.acquire(blocking=False):
            send_message("⏳ Kette läuft schon – warte auf die Rückmeldung.")
            return
        argv = [python, "-X", "utf8", befehl, *sub]
        # Start the worker first, acknowledge afterwards (as /posten): the receipt must not
        # claim a start that did not happen; the worker owns the lock once started.
        acknowledged = threading.Event()
        try:
            threading.Thread(
                target=self._run_kette, args=(what, argv, cwd, acknowledged), daemon=True,
            ).start()
        except BaseException as e:
            self._kette_lock.release()
            if not isinstance(e, Exception):
                raise
            logger.warning("%s: Thread-Start fehlgeschlagen (%s)", what, type(e).__name__)
            send_message(f"❌ {what}: konnte nicht gestartet werden "
                         f"({_escape_telegram_markdown(type(e).__name__)}).")
            return
        try:
            send_message(ack)
        finally:
            acknowledged.set()

    def _run_kette(self, what: str, argv: list[str], cwd: str,
                   acknowledged: threading.Event | None = None) -> None:
        """Worker thread: run the chain command, report only unexpected outcomes."""
        try:
            if acknowledged is not None:
                acknowledged.wait(10)  # bounded: a hung receipt must not block the start forever
            try:
                res = subprocess.run(
                    argv, cwd=cwd, timeout=_KETTE_TIMEOUT_SEC, shell=False, check=False,
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    env={**os.environ, **_POSTEN_ENV_UTF8},
                )
            except subprocess.TimeoutExpired:
                logger.warning("%s: Timeout", what)
                send_message(f"❌ {what}: nach {_KETTE_TIMEOUT_SEC // 60} min abgebrochen – "
                             "Stand unklar, bitte nachsehen.")
                return
            except Exception as e:
                logger.warning("%s: Start fehlgeschlagen (%s)", what, type(e).__name__)
                send_message(f"❌ {what}: Start fehlgeschlagen "
                             f"({_escape_telegram_markdown(type(e).__name__)}).")
                return
            logger.info("%s: Exit %s", what, res.returncode)
            if res.returncode in _KETTE_SELF_REPORTED_EXITS.get(what, frozenset()):
                return
            stderr = _redact_posten_secrets(res.stderr or "")
            lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
            tail = "\n".join(lines[-_KETTE_STDERR_LINES:])[-1500:]
            text = f"❌ {what}: Befehl endete mit Exit {res.returncode}"
            if tail:
                text += "\n" + _escape_telegram_markdown(tail)
            send_message(text)
        finally:
            self._kette_lock.release()

    def _cmd_approve(self, category: str) -> None:
        # First check whether the args refer to a scientific-investigation
        # pre-reg / final approval. Manager-handled approvals route directly
        # to the matching event so the existing PolicyEngine flow is unaffected.
        if self._route_to_si_manager(category, response="approved"):
            return
        try:
            from policy import get_engine
            engine = get_engine()
            if not engine.has_pending_approval():
                send_message("ℹ️ Keine ausstehende Genehmigungsanfrage.")
                return
            cat = category.strip()
            if cat:
                engine.add_preapproval(cat)
            engine._respond("approved")
            send_message("✅ Genehmigt.")
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _cmd_reject(self, args: str) -> None:
        """Reject a scientific-investigation approval (pre-reg threshold or final).

        Format: ``/reject <run_id> [criterion_id] [reason...]``. Falls back to
        the legacy ``/deny`` semantics (PolicyEngine) when the args don't match
        a pending SI approval.
        """
        if self._route_to_si_manager(args, response="rejected"):
            return
        # Fallback — same shape as legacy /deny
        try:
            from policy import get_engine
            engine = get_engine()
            if not engine.has_pending_approval():
                send_message("ℹ️ Keine ausstehende Genehmigungsanfrage.")
                return
            engine._respond("denied")
            send_message("❌ Abgelehnt.")
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _route_to_si_manager(self, args: str, *, response: str) -> bool:
        """Try to deliver ``response`` to a pending scientific-investigation
        approval. Returns True iff a pending entry was matched and woken.

        Args format: ``<run_id> [criterion_id] [reason...]``. When
        ``criterion_id`` is omitted, the Phase 8 sentinel ``__investigation__``
        is used (final investigation-level approval).
        """
        parts = args.strip().split(maxsplit=2)
        if not parts:
            return False
        try:
            from tools.scientific_investigation_approvals import (
                INVESTIGATION_CRITERION,
                get_manager,
            )
        except ImportError:
            return False
        run_id = parts[0]
        criterion_id = parts[1] if len(parts) > 1 else INVESTIGATION_CRITERION
        reason = parts[2] if len(parts) > 2 else ""
        manager = get_manager()
        if not manager.has_pending(run_id, criterion_id):
            return False
        delivered = manager.respond(
            run_id=run_id,
            criterion_id=criterion_id,
            response=response,
            approver=str(TELEGRAM_CHAT_ID),
            reason=reason,
        )
        if delivered:
            label = "Investigation" if criterion_id == INVESTIGATION_CRITERION else criterion_id
            mark = "✅" if response == "approved" else "❌"
            send_message(
                f"{mark} {label} ({run_id[:8]}…) → "
                f"{_escape_telegram_markdown(response)}."
            )
        return delivered

    def _cmd_approve_all(self, category: str) -> None:
        cat = category.strip()
        if not cat:
            send_message("ℹ️ Verwendung: `/approve-all <kategorie>`  (z.B. `push`)")
            return
        try:
            from policy import get_engine
            engine = get_engine()
            engine.add_preapproval(cat)
            send_message(f"✅ Session\\-Freigabe für *{_escape_telegram_markdown(cat)}* gesetzt.")
            # Also respond to any pending approval
            if engine.has_pending_approval():
                engine._respond("approved")
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _cmd_deny(self) -> None:
        try:
            from policy import get_engine
            engine = get_engine()
            if not engine.has_pending_approval():
                send_message("ℹ️ Keine ausstehende Genehmigungsanfrage.")
                return
            engine._respond("denied")
            send_message("❌ Abgelehnt.")
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _cmd_skip(self) -> None:
        try:
            from policy import get_engine
            engine = get_engine()
            if not engine.has_pending_approval():
                send_message("ℹ️ Keine ausstehende Genehmigungsanfrage.")
                return
            engine._respond("skipped")
            send_message("⏭️ Übersprungen. Riskante Aktion blockiert.")
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _cmd_cancel_shutdown(self) -> None:
        try:
            from shutdown import cancel_shutdown
            from shutdown import shutdown_pending as _sp
            if not _sp.is_set():
                send_message("ℹ️ Kein Shutdown ausstehend.")
                return
            cancel_shutdown()
            send_message("✋ Shutdown abgebrochen.")
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    # Queue-Healing (#38) ----------------------------------------------------

    def _cmd_unblock(self, args: str) -> None:
        task_id = (args or "").strip().split()[0] if args.strip() else ""
        if not task_id:
            send_message("ℹ️ Verwendung: `/unblock <task-id>`")
            return
        try:
            from queue_healing import apply_unblock
            ok, msg = apply_unblock(task_id)
            send_message(("✅ " if ok else "❌ ") + _escape_telegram_markdown(msg))
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _cmd_drop(self, args: str) -> None:
        task_id = (args or "").strip().split()[0] if args.strip() else ""
        if not task_id:
            send_message("ℹ️ Verwendung: `/drop <task-id>`")
            return
        try:
            from queue_healing import apply_drop
            ok, msg = apply_drop(task_id)
            send_message(("✅ " if ok else "❌ ") + _escape_telegram_markdown(msg))
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _cmd_retry(self, args: str) -> None:
        dep_ids = [d.strip() for d in (args or "").replace(",", " ").split() if d.strip()]
        if not dep_ids:
            send_message("ℹ️ Verwendung: `/retry <dep-id> [dep-id ...]`")
            return
        try:
            from queue_healing import apply_retry_dep
            ok, msg = apply_retry_dep(dep_ids)
            send_message(("✅ " if ok else "❌ ") + _escape_telegram_markdown(msg))
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _cmd_pr_fix(self, args: str, msg: dict) -> None:
        """`/pr-fix owner/repo#42` — queue a dev-loop task for that PR.

        cwd defaults to the chat's last-known cwd (set by prior /review etc.).
        Designed as the action button replacement for PR-Babysitter report-only mode.
        """
        from pathlib import Path
        pr_key = args.strip()
        if not pr_key:
            send_message("ℹ️ Verwendung: `/pr-fix <owner/repo#N>`")
            return
        chat_id = str(msg.get("chat", {}).get("id", ""))
        cwd_str = self._last_cwd_per_chat.get(chat_id)
        if not cwd_str:
            send_message(
                "❌ Kein cwd bekannt. Setze einen vorher mit `/review <pfad>`."
            )
            return
        try:
            from tools.pr_babysitter import cmd_pr_fix
            ok, message = cmd_pr_fix(pr_key, Path(cwd_str))
            send_message(("✅ " if ok else "❌ ") + _escape_telegram_markdown(message))
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _cmd_pr_ignore(self, args: str, msg: dict) -> None:
        """`/pr-ignore owner/repo#42` — suppress this PR until its state changes."""
        from pathlib import Path
        pr_key = args.strip()
        if not pr_key:
            send_message("ℹ️ Verwendung: `/pr-ignore <owner/repo#N>`")
            return
        chat_id = str(msg.get("chat", {}).get("id", ""))
        cwd_str = self._last_cwd_per_chat.get(chat_id)
        if not cwd_str:
            send_message(
                "❌ Kein cwd bekannt. Setze einen vorher mit `/review <pfad>`."
            )
            return
        try:
            from tools.pr_babysitter import cmd_pr_ignore
            ok, message = cmd_pr_ignore(pr_key, Path(cwd_str))
            send_message(("✅ " if ok else "❌ ") + _escape_telegram_markdown(message))
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _cmd_pick(self, args: str) -> None:
        try:
            from usage_suggester import get_suggester
            suggester = get_suggester()
            pending_count = suggester.pending_suggestion_count()
            if pending_count == 0:
                send_message("ℹ️ Keine ausstehenden Vorschläge.")
                return
            n = args.strip()
            if not n or not n.isdigit():
                send_message(f"ℹ️ Verwendung: `/pick N` mit `N = 1..{pending_count}`")
                return
            pick = int(n)
            if pick < 1 or pick > pending_count:
                send_message(f"ℹ️ Ungültige Auswahl. Erlaubt ist `1..{pending_count}`.")
                return
            if suggester.respond(str(pick)):
                send_message(f"👍 Vorschlag {pick} angenommen…")
            else:
                send_message("ℹ️ Vorschlag ist nicht mehr aktiv.")
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _cmd_decline(self) -> None:
        try:
            from usage_suggester import get_suggester
            suggester = get_suggester()
            if not suggester.has_pending_suggestion():
                send_message("ℹ️ Keine ausstehenden Vorschläge.")
                return
            if suggester.respond("decline"):
                send_message("👍 Vorschläge abgelehnt.")
            else:
                send_message("ℹ️ Vorschlag ist nicht mehr aktiv.")
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _handle_shutdown_request(self) -> None:
        """Handle #shutdown in plain text message."""
        try:
            from shutdown import request_shutdown

            if not request_shutdown():
                send_message("ℹ️ Shutdown bereits ausstehend.")
                return

            send_message("⏾ Shutdown geplant nach aktuellem Task.")

            # Don't start countdown here — let the main orchestrator loop handle it.
            # Starting on a daemon thread would get killed when main() exits.
        except Exception as e:
            send_message(f"❌ Fehler: {_escape_telegram_markdown(str(e))}")

    def _cmd_add_task(self, task_text: str) -> None:
        task_text = task_text.strip()
        if not task_text:
            send_message("ℹ️ Verwendung: `/task Beschreibung des Tasks`")
            return
        if "\n" in task_text or "\r" in task_text:
            send_message("❌ `/task` unterstützt nur einzeilige Aufgaben.")
            return
        if len(task_text) > TELEGRAM_MAX_TASK_LENGTH:
            send_message(f"❌ Task zu lang ({len(task_text)} Zeichen, max {TELEGRAM_MAX_TASK_LENGTH}).")
            return
        # Reject tasks containing control characters (except normal whitespace)
        if any(ord(ch) < 32 and ch not in ("\n", "\r", "\t") for ch in task_text):
            send_message("❌ Task enthält ungültige Zeichen.")
            return
        if not append_task(task_text):
            send_message("❌ Task konnte nicht zur Queue hinzugefügt werden (Schreibfehler).")
            logger.error("Task konnte nicht gespeichert werden: %s", task_text[:60])
            return
        safe = task_text[:100].replace("`", "'")
        send_message(f"✅ Task zur Queue hinzugefügt:\n`{safe}`")
        logger.info("Task hinzugefügt: %s", task_text[:60])

    # ------------------------------------------------------------------
    # AI chat
    # ------------------------------------------------------------------

    def _handle_chat(self, text: str) -> None:
        """Forward text to best available provider and reply. Runs in worker thread."""
        acquired = self._chat_sem.acquire(blocking=False)
        if not acquired:
            send_message("⏳ Bereits eine KI-Anfrage läuft – bitte kurz warten...")
            return

        logger.info("Chat-Anfrage erhalten: %s", text[:80])

        try:
            limits = get_limits()
            tried_providers: set[str] = set()

            while True:
                provider = select_provider(text, limits, exclude=tried_providers, tool_name=None)

                if provider is None:
                    if not tried_providers:
                        logger.warning("Kein Provider verfügbar")
                        send_message("❌ Kein Provider verfügbar (alle voll oder im Cooldown).")
                    else:
                        logger.warning("Alle Provider fehlgeschlagen: %s", tried_providers)
                        send_message("❌ Alle Provider fehlgeschlagen.")
                    return

                # Defensive guard: avoid infinite retry loops if select_provider
                # ignores the exclude set (e.g. in tests/mocks or future regressions).
                if provider.name in tried_providers:
                    logger.error("Provider-Auswahl wiederholt sich: %s", provider.name)
                    send_message("❌ Interner Fehler: Provider-Auswahl wiederholt sich (Retry abgebrochen).")
                    return

                tried_providers.add(provider.name)
                logger.info("Versuche Provider: %s", provider.name)
                send_message(f"⏳ Frage {provider.name}...")

                # Send a delayed "thinking" notification without offloading provider.run
                # to another worker thread. This keeps the semaphore tied to actual work
                # and avoids orphaned provider worker threads on timeout/hangs.
                provider_done = threading.Event()

                # Bound as defaults, not closed over: cancel() cannot stop a callback
                # that has already started, and a closure would then read the event
                # and provider of the NEXT round (B023, lint-baseline D2).
                def _send_thinking_if_pending(
                    _done: threading.Event = provider_done, _p: BaseProvider = provider,
                ) -> None:
                    if _done.is_set():
                        return
                    logger.info("%s denkt noch nach (>%ss)", _p.name, TELEGRAM_CHAT_THINKING_SEC)
                    send_message(f"⏳ {_p.name} denkt noch nach...")

                thinking_timer = threading.Timer(max(0, TELEGRAM_CHAT_THINKING_SEC), _send_thinking_if_pending)
                thinking_timer.daemon = True
                thinking_timer.start()
                try:
                    # Build chat prompt with system rules and temporal context
                    core = get_system_prompt(provider.name)
                    daily = memory_module.get_daily_context()
                    prompt = f"{core}\n\n## Aktueller Verlauf (Gedaechtnis)\n{daily}\n\n## Benutzer-Frage\n{text}"

                    result = provider.run(prompt, timeout=TELEGRAM_CHAT_TIMEOUT_SEC)
                finally:
                    provider_done.set()
                    thinking_timer.cancel()

                if result.success:
                    logger.info("Antwort von %s erhalten (%d Zeichen)", provider.name, len(result.output))
                    provider_name = _escape_telegram_markdown(provider.name)
                    reply = _escape_telegram_markdown(result.output)
                    header = f"🤖 *{provider_name}*:\n\n"
                    reply = reply[: max(0, 4096 - len(header))]
                    send_message(f"{header}{reply}")
                    return
                else:
                    error = str(result.error)
                    if error == "unreachable":
                        provider.set_cooldown()
                    elif error != "rate_limit":
                        provider.set_cooldown(5 * 60)

                    logger.warning("%s fehlgeschlagen: %s", provider.name, error)
                    err = _escape_telegram_markdown(error)
                    send_message(f"⚠️ {provider.name} fehlgeschlagen: {err} – versuche anderen Provider...")
        except Exception as e:
            logger.error("Interner Fehler bei Chat-Verarbeitung: %s", e, exc_info=True)
            send_message(f"❌ Interner Fehler: {_escape_telegram_markdown(str(e))}")
        finally:
            self._chat_sem.release()
