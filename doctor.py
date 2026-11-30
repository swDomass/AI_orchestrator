"""
AI Orchestrator — Doctor / Onboarding Validator

Checks the full setup and reports pass/warn/fail status for each component.

Usage:
    python orchestrator.py --doctor
    python orchestrator.py --doctor --fix
    python orchestrator.py --doctor --fix --yes
"""

import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import claude_billing
import path_map
from config import QUEUE_FILE, VAULT_PATH
from queue_manager import CWD_RE, OPEN_TASK_RE, QUEUE_SECTION_RE

# ── ANSI colours (stripped on non-TTY) ────────────────────────────────────────

def _c(text: str, code: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"\033[{code}m{text}\033[0m"

GREEN  = lambda t: _c(t, "32")
RED    = lambda t: _c(t, "31")
YELLOW = lambda t: _c(t, "33")
BOLD   = lambda t: _c(t, "1")


# ── Check result ───────────────────────────────────────────────────────────────

PASS = "PASS"
FAIL = "FAIL"
WARN = "WARN"


class CheckResult:
    def __init__(self, status: str, label: str, message: str, fix_hint: str = "", fix_fn=None):
        self.status = status       # PASS | FAIL | WARN
        self.label = label         # Short label, e.g. "Claude CLI"
        self.message = message     # One-line detail
        self.fix_hint = fix_hint   # e.g. "npm install -g @anthropic-ai/claude-code"
        self.fix_fn = fix_fn       # Optional callable that applies the fix

    def __repr__(self) -> str:
        return f"CheckResult({self.status}, {self.label!r}, {self.message!r})"


# ── Individual checks ──────────────────────────────────────────────────────────

def _check_cli(label: str, cmd: str, install_hint: str = "") -> CheckResult:
    """Check if a CLI binary is available in PATH."""
    found = shutil.which(cmd) or shutil.which(cmd + ".cmd") or shutil.which(cmd + ".exe")
    if found:
        # Try to get version
        try:
            r = subprocess.run(
                [cmd, "--version"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            )
            version = (r.stdout or r.stderr).strip().splitlines()[0][:60]
        except Exception:
            version = found
        return CheckResult(PASS, label, version)
    return CheckResult(
        FAIL, label,
        "not found in PATH",
        fix_hint=install_hint,
    )


# Provider -> label of its CLI check. The dispatcher chain decides which of these
# are required (see _dispatcher_chain / _apply_chain_rule).
_CLI_LABELS = {"claude": "Claude CLI", "gemini": "Gemini CLI", "codex": "Codex CLI"}


def _dispatcher_chain() -> tuple[str, ...]:
    """Providers of the dispatcher's default chain (``dispatcher._PRIORITY``).

    Lazy import (dispatcher is heavy; same pattern as limits.display_provider_names).
    """
    try:
        from dispatcher import _PRIORITY

        return tuple(_PRIORITY)
    except Exception:  # doctor must never crash on its own lookup
        return ("claude", "codex")


# Never downgraded: test-loop runs on Claude only and the safety hook only
# guards Claude, so a missing Claude CLI is a FAIL even if Codex is present.
_REQUIRED_PROVIDERS = {"claude"}


def _apply_chain_rule(results: list) -> None:
    """A *missing* (not found in PATH) CLI of an optional chain member is only a
    WARN while another member is PASS; if every chain member is missing it stays
    FAIL, and Claude (``_REQUIRED_PROVIDERS``) and any FAIL other than "not found
    in PATH" keep their status (``_check_cli`` reports found programs as PASS). Mutates ``results`` in place."""
    chain = [p for p in _dispatcher_chain() if p in _CLI_LABELS]
    members = [r for r in results if r.label in {_CLI_LABELS[p] for p in chain}]
    if not any(r.status == PASS for r in members):
        return
    optional = {_CLI_LABELS[p] for p in chain if p not in _REQUIRED_PROVIDERS}
    for r in members:
        if r.status == FAIL and r.label in optional and "not found in PATH" in r.message:
            r.status = WARN
            r.message += " — optional, another provider in the chain is available"


def check_claude_cli() -> CheckResult:
    r = _check_cli(
        "Claude CLI", "claude",
        "npm install -g @anthropic-ai/claude-code  (or see https://code.claude.com/docs/en/setup)",
    )
    if r.status != PASS:
        return r
    # Doctor currently checks CLI presence/version only; it does not validate auth.
    return CheckResult(PASS, "Claude CLI", f"{r.message} (auth not verified)")


def check_gemini_cli() -> CheckResult:
    """Gemini left the dispatcher chain (2026-08-15): while it is not in
    ``dispatcher._PRIORITY`` a missing CLI is a WARN "provider disabled" without
    install advice; any other problem is a WARN with the real message. While Gemini
    is in the chain the plain ``_check_cli`` result stands (FAIL if missing, then
    the chain rule applies)."""
    r = _check_cli("Gemini CLI", "gemini", "npm install -g @google/gemini-cli")
    if r.status == PASS or "gemini" in _dispatcher_chain():
        return r
    if "not found in PATH" not in r.message:
        # Broken install etc.: keep the real message; WARN only because Gemini is
        # not in the chain (same as the missing case, never a doctor FAIL).
        return CheckResult(WARN, "Gemini CLI", r.message, fix_hint=r.fix_hint)
    return CheckResult(
        WARN, "Gemini CLI", "not installed — provider disabled (not in dispatcher._PRIORITY)",
    )


def check_codex_cli() -> CheckResult:
    return _check_cli("Codex CLI", "codex", "npm install -g @openai/codex")


def check_vibe_cli() -> CheckResult:
    """Vibe is optional: a missing binary is a WARN, not a FAIL — the #vibe tag
    just stays inert. Any FAIL other than "not found in PATH" keeps its status
    (``_check_cli`` itself reports every found program as PASS, even when
    ``--version`` fails)."""
    r = _check_cli("Vibe CLI", "vibe", "uv tool install mistral-vibe")
    if r.status != FAIL or "not found in PATH" not in r.message:
        return r
    return CheckResult(
        WARN, "Vibe CLI",
        "not installed — #vibe / #second_opinion:vibe unavailable (optional)",
        fix_hint="uv tool install mistral-vibe",
    )


def check_opencode_cli() -> CheckResult:
    """opencode is optional (Stufe 2, tag-activated) — every finding here is a
    WARN, never a FAIL, same posture as check_vibe_cli(). Seven independent
    checks, because the point of this one is opencode's real ZDR/budget
    contract, not just "is the binary there":

    1. ``opencode.exe`` resolvable — not just the ``.CMD``/``.ps1`` npm shim
       (see providers/opencode.py's module docstring for why the shim alone
       cannot be spawned safely).
    2. Both agents this repo depends on (extern-review/extern-dev) configured
       in opencode.json.
    3. Every ``config.OPENCODE_MODEL_ALIASES`` entry exists in opencode.json's
       ``provider.<name>.models`` map AND carries
       ``options.provider.data_collection == "deny"`` and
       ``options.provider.zdr == true`` — measured against the real
       opencode.json 2026-09-04, that nested path is where the ZDR
       restriction actually lives (on the alias, not the raw model id), so a
       tag resolving straight to a bare model id would ship without it.
    3b. ``config.OPENCODE_DEFAULT_MODEL`` (what a ``#opencode`` task without an
       alias tag actually uses, but only while ``OPENCODE_MODEL_PICKER`` is
       unset) passes the same contract check as the tag
       aliases above — a target opencode cannot resolve does not error, it
       hangs at init (measured 2026-09-04: no exit, no output, watchdog
       idle-kill instead of a diagnosable failure). Skipped when it is
       byte-identical to an already-checked alias target, so a broken shared
       id is reported once, not twice.
    4. Top-level ``small_model`` is set and points at an ``openrouter/``
       alias — unset, opencode picks its own small-model path, which
       measured 2026-09-04 went straight to Google/opencode Zen: past both
       the $5 cap and ZDR.
    5. The OpenRouter key behind opencode has a spending cap at all
       (``openrouter_budget.fetch_budget()``) — without one,
       ``AllLimits.opencode`` is permanently ``available=False`` and opencode
       never routes (see ``limits._opencode_budget_snapshot()``'s
       ``"uncapped_key"`` branch).

    6. ``config.OPENCODE_MODEL_PICKER``, when set, points at an existing
       file — otherwise ``python <path>`` exits 2 on every run and (under either
       profile) each ``#opencode`` task without a tag ends without a start.
       Under zdr the first rung aborts, under open ``_next_pick`` walks all
       rungs and ends ``unreachable``. While a
       picker is set, the default-model finding of 3b says "unused".

    opencode.json is READ ONLY here — same as providers/opencode.py's own
    ``_load_opencode_config()`` — never written to (machine-local setup stays
    with the user).
    """
    import config
    import openrouter_budget
    from providers.opencode import _load_opencode_config, _resolve_exe, _zdr_contract_violation

    findings: list[str] = []

    if _resolve_exe() is None:
        shim = shutil.which("opencode")
        if shim:
            base = Path(shim).parent / "node_modules"
            expected = " oder ".join(str(base / pkg / "bin" / "opencode.exe") for pkg in ("@opencode/cli", "opencode-ai"))
            findings.append(f"nur npm-Shim gefunden ({shim}), erwartete Datei fehlt: {expected}")
        else:
            findings.append("opencode nicht im PATH gefunden")

    cfg = _load_opencode_config()  # never raises, {} on any read/parse failure

    agents = cfg.get("agent")
    agents = agents if isinstance(agents, dict) else {}
    missing_agents = [a for a in ("extern-review", "extern-dev") if a not in agents]
    if missing_agents:
        findings.append(f"opencode.json: Agent(en) fehlen: {', '.join(missing_agents)}")

    alias_problems = [
        f"{alias} ({full_id}) {problem}"
        for alias, full_id in config.OPENCODE_MODEL_ALIASES.items()
        if (problem := _zdr_contract_violation(cfg, full_id))
    ]
    if alias_problems:
        findings.append("ZDR-Alias-Vertrag verletzt: " + "; ".join(alias_problems))

    # config.OPENCODE_DEFAULT_MODEL is what every #opencode task WITHOUT an
    # alias tag actually resolves to, but only while OPENCODE_MODEL_PICKER is
    # unset (with a picker it is unused, see `use` below) — unlike the three checks above, an
    # unresolvable target here does not surface as an error at all: measured
    # 2026-09-04, three otherwise-identical runs in the same empty directory —
    # a nonexistent `--model` produced no exit and no output (last log line
    # `message=init`, observation aborted after 120s/150s), while the same run
    # with `openrouter/zdr-review` printed OK and exited in 8s. In the
    # orchestrator that non-error is a silent hang: OPENCODE_IDLE_TIMEOUT_SEC
    # elapses, the watchdog kills it, error="hang", requeue with backoff to
    # MAX_HANG_RETRIES, then blocked — a dead task with no diagnostic pointing
    # at the cause. Skip when the default is byte-identical to an already-
    # checked alias target (today: default == OPENCODE_MODEL_ALIASES["opencode_
    # deepseek"] == "openrouter/zdr-review") — _zdr_contract_violation() is a
    # pure function of (cfg, full_id), so re-running it here would
    # either duplicate a finding already in alias_problems or duplicate a
    # silent pass, never add information.
    default_model = config.OPENCODE_DEFAULT_MODEL
    if default_model not in config.OPENCODE_MODEL_ALIASES.values():
        if (default_problem := _zdr_contract_violation(cfg, default_model)):
            use = (
                "greift nur ohne OPENCODE_MODEL_PICKER (heute gesetzt, also ungenutzt)"
                if config.OPENCODE_MODEL_PICKER
                else "jeder #opencode-Task ohne Alias-Tag nutzt genau dieses Modell"
            )
            findings.append(
                f"Standardmodell OPENCODE_DEFAULT_MODEL ({default_model}) {default_problem} "
                f"— {use}; ein nicht "
                "aufloesbares Modell haengt (kein Fehler, Idle-Timeout + Hang-Retry bis "
                "MAX_HANG_RETRIES, dann blockiert), statt sauber zu scheitern"
            )

    # A set-but-missing picker script makes `python <path>` exit 2 on every run;
    # under either profile each #opencode task without a tag then ends as
    # unreachable without a start (zdr aborts at the first rung, open walks all).
    picker = config.OPENCODE_MODEL_PICKER
    if picker and not Path(picker).is_file():
        findings.append(
            f"Waehler OPENCODE_MODEL_PICKER ({picker}) fehlt — jeder #opencode-Auftrag "
            "ohne Tag endet ohne Start"
        )

    # The small model is THE documented bypass: opencode picks it itself when
    # `small_model` is unset, and 9 measured runs went straight to Google resp.
    # opencode Zen — past the $5 cap AND past ZDR. So the prefix is only half the
    # check: `openrouter/whatever` routes through the capped key but says nothing
    # about data protection, and this is the one path where that matters most
    # (customer code, unattended). Run the target through the SAME contract check
    # as the tag aliases above rather than trusting the prefix.
    small_model = cfg.get("small_model")
    if not isinstance(small_model, str) or not small_model.startswith("openrouter/"):
        findings.append(
            "small_model nicht gesetzt oder zeigt nicht auf einen openrouter/-Alias — "
            "der Klein-Modell-Pfad kann Deckel und ZDR umgehen (gemessen: 4x Google, "
            "5x opencode Zen direkt)"
        )
    elif (problem := _zdr_contract_violation(cfg, small_model)):
        findings.append(
            f"small_model ({small_model}) {problem} — der Klein-Modell-Pfad laeuft "
            f"damit zwar ueber den gedeckelten Key, aber ohne Datenschutz-Zusage"
        )

    # Kein Hänger: fetch_budget() kapselt ihren eigenen Timeout, hier trotzdem
    # kurz gehalten, damit ein hängender Netzcall --doctor nicht blockiert.
    _limit, remaining, _reset = openrouter_budget.fetch_budget(timeout=5.0)
    if remaining is None:
        findings.append(
            "OpenRouter-Key hinter opencode traegt keinen abfragbaren Deckel (oder "
            "die Abfrage schlug fehl) — AllLimits.opencode bleibt dauerhaft "
            "available=False, opencode routet nie"
        )

    if not findings:
        return CheckResult(
            PASS, "opencode CLI",
            "exe + Agenten + ZDR-Aliase + small_model + Budget-Deckel OK",
        )
    return CheckResult(
        WARN, "opencode CLI", "; ".join(findings),
        fix_hint="opencode ist optional — Details im CLAUDE.md-Abschnitt zu opencode",
    )


def check_node() -> CheckResult:
    """Missing Node is only a WARN: ``check_cclimits`` reports the real root problem."""
    r = _check_cli("Node.js", "node", "https://nodejs.org")
    if r.status != FAIL:
        return r
    return CheckResult(
        WARN, "Node.js",
        "not found in PATH — needed for npm-installed CLIs such as cclimits "
        "(required unless Claude runs on API credits); the native Claude CLI needs no Node",
        fix_hint=r.fix_hint,
    )


def check_git() -> CheckResult:
    return _check_cli("Git", "git", "https://git-scm.com")


def _cclimits_missing() -> CheckResult:
    # Without cclimits limits.py reports every subscription provider as
    # unavailable ("cclimits timeout"); only API-credit Claude still dispatches.
    if claude_billing.key_configured() and claude_billing.get_mode() == "api":
        return CheckResult(WARN, "cclimits", "not installed — Claude runs on API credits; "
                           "Codex still needs cclimits", fix_hint="npm install -g cclimits")
    return CheckResult(FAIL, "cclimits", "not installed — without it no subscription provider "
                       "(Claude/Codex) gets capacity and tasks wait",
                       fix_hint="npm install -g cclimits (needs Node)")


def check_cclimits() -> CheckResult:
    if not (shutil.which("cclimits") or shutil.which("cclimits.cmd")):
        return _cclimits_missing()
    cmd_suffix = ".cmd" if os.name == "nt" else ""
    cclimits_cmd = f"cclimits{cmd_suffix}"
    try:
        r = subprocess.run(
            [cclimits_cmd, "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            shell=os.name == "nt",
        )
        if r.returncode == 0:
            return CheckResult(PASS, "cclimits", "cclimits --json succeeded")
        return CheckResult(WARN, "cclimits", f"exited {r.returncode}: {(r.stderr or r.stdout).strip()[:80]}")
    except FileNotFoundError:
        return CheckResult(WARN, "cclimits", "not found in PATH or failed to execute (install: npm install -g cclimits)")
    except subprocess.TimeoutExpired:
        return CheckResult(WARN, "cclimits", "timed out after 15s")
    except Exception as e:
        return CheckResult(WARN, "cclimits", str(e)[:80])


def check_vault_path() -> CheckResult:
    if not VAULT_PATH or str(VAULT_PATH) in ("", "."):
        return CheckResult(FAIL, "Vault path", "ORCH_VAULT_PATH not set",
                           fix_hint="Set ORCH_VAULT_PATH in .env")
    if VAULT_PATH.is_dir():
        return CheckResult(PASS, "Vault path", str(VAULT_PATH))
    return CheckResult(FAIL, "Vault path", f"directory not found: {VAULT_PATH}",
                       fix_hint="Set correct ORCH_VAULT_PATH in .env")


def check_queue_file() -> CheckResult:
    if QUEUE_FILE.is_file():
        return CheckResult(PASS, "Queue file", str(QUEUE_FILE))

    def _fix():
        from queue_manager import ensure_queue_file
        ensure_queue_file()

    return CheckResult(
        WARN, "Queue file",
        f"not found: {QUEUE_FILE}",
        fix_hint="Will be created automatically on first run",
        fix_fn=_fix,
    )


def _path_map_findings(raw: str) -> tuple[list[str], tuple]:
    """Collect warnings about ORCH_PATH_MAP entries, allowed roots and open queue lines."""
    findings: list[str] = []
    mapping = path_map.parse_path_map(raw)
    kept = set(mapping)
    for entry in filter(None, (e.strip() for e in raw.split(";"))):
        source, _, destination = entry.partition("=")
        if (source.strip(), destination.strip()) not in kept:
            findings.append(f"Eintrag ignoriert (kaputt): {entry[:60]}")
    for source, destination in mapping:
        # normalise like localize() does when resolving (backslashes, doubled slashes)
        if not Path(path_map._normalize_posix(destination)).is_dir():
            findings.append(f"Ziel fehlt: {destination} (fuer {source})")
    return findings, mapping


def _path_map_posix_findings(mapping: tuple) -> tuple[list[str], list[str]]:
    """POSIX only: (warnings, notes). Open queue cwd tags no entry covers warn; roots without entry are only noted."""
    findings: list[str] = []
    unmapped_roots: list[str] = []
    for root in filter(None, (r.strip() for r in os.environ.get("ALLOWED_CWD_ROOTS", "").split(";"))):
        if path_map.is_windows_absolute(root) and path_map.localize(root, mapping, posix=True) == root:
            unmapped_roots.append(root)
    try:
        content = QUEUE_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return findings, unmapped_roots
    # only the "## Queue" section counts, same boundary as the orchestrator's queue parser
    section = QUEUE_SECTION_RE.search(content)
    if not section:
        return findings, unmapped_roots
    first_line = content.count("\n", 0, section.start(1)) + 1
    for number, line in enumerate(section.group(1).splitlines(), first_line):
        # same open-task detection as the orchestrator (unindented, trailing comment stripped)
        task_match = OPEN_TASK_RE.match(line)
        if not task_match:
            continue
        match = CWD_RE.search(task_match.group(1))
        cwd = ((match.group(1) or match.group(2)) if match else "") or ""
        cwd = cwd.strip()
        if (path_map.is_windows_absolute(cwd) or re.match(r"/[a-zA-Z]/", cwd)) and (
            path_map.localize(cwd, mapping, posix=True) == cwd
        ):
            findings.append(f"Zeile {number}: cwd ohne Zuordnung: {cwd}")
    return findings, unmapped_roots


def check_path_map(posix: bool | None = None) -> CheckResult:
    """ORCH_PATH_MAP self-check (Windows to Linux path mapping)."""
    label = "Path map"
    posix = os.name != "nt" if posix is None else posix
    raw = os.environ.get("ORCH_PATH_MAP", "").strip()
    findings, mapping = _path_map_findings(raw)
    unmapped_roots: list[str] = []
    if posix:
        extra, unmapped_roots = _path_map_posix_findings(mapping)
        findings += extra
        if not mapping and unmapped_roots:
            findings.append(
                f"keine Zuordnung gesetzt — {len(unmapped_roots)} Windows-Wurzel(n) geben unter Linux keine Freigabe"
            )
    elif raw:
        findings.append(
            "ORCH_PATH_MAP ist unter Windows gesetzt — pwsh-Skripte wuerden auf Linux-Pfade zeigen; nur im Container setzen"
        )
    if findings:
        shown = "; ".join(findings[:5]) + (f"; +{len(findings) - 5} weitere" if len(findings) > 5 else "")
        hint = (
            "ORCH_PATH_MAP in .env pruefen (Format: D:/pfad=/linux/pfad;...)"
            if posix
            else "ORCH_PATH_MAP aus der Windows-.env bzw. Umgebung entfernen"
        )
        return CheckResult(WARN, label, shown, fix_hint=hint)
    if not mapping:
        if posix:
            return CheckResult(PASS, label, "keine Zuordnung, keine Windows-Wurzeln konfiguriert")
        return CheckResult(PASS, label, "keine Zuordnung (Windows-Betrieb)")
    message = f"{len(mapping)} Eintraege, Ziele vorhanden"
    if unmapped_roots:
        names = ", ".join(r[:40] for r in unmapped_roots[:3]) + (", ..." if len(unmapped_roots) > 3 else "")
        message += f"; {len(unmapped_roots)} Wurzel(n) ohne Zuordnung — unter Linux bewusst ohne Freigabe: {names}"
    return CheckResult(PASS, label, message)


def check_telegram_bot() -> CheckResult:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")

    if not token:
        return CheckResult(WARN, "Telegram bot", "TELEGRAM_BOT_TOKEN not set — notifications disabled")
    if not chat_id:
        return CheckResult(WARN, "Telegram bot", "TELEGRAM_CHAT_ID not set — notifications disabled")

    url = f"https://api.telegram.org/bot{token}/getMe"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            if resp.status == 200:
                import json
                data = json.loads(resp.read())
                name = data.get("result", {}).get("username", "?")
                return CheckResult(PASS, "Telegram bot", f"@{name} authenticated")
            return CheckResult(WARN, "Telegram bot", f"getMe returned {resp.status}")
    except urllib.error.HTTPError as e:
        return CheckResult(WARN, "Telegram bot", f"getMe returned {e.code} (token may be invalid)")
    except Exception as e:
        return CheckResult(WARN, "Telegram bot", f"request failed: {e}")


def check_env_file() -> CheckResult:
    repo_root = Path(__file__).parent
    env_file = repo_root / ".env"

    def _fix():
        example = repo_root / ".env.example"
        if example.exists():
            import shutil as _shutil
            _shutil.copy(example, env_file)
            print("    Created .env from .env.example — edit it to set your credentials.")
        else:
            env_file.write_text(
                "TELEGRAM_BOT_TOKEN=\nTELEGRAM_CHAT_ID=\nORCH_VAULT_PATH=\n",
                encoding="utf-8",
            )
            print(f"    Created minimal .env template at {env_file}")

    if not env_file.exists():
        return CheckResult(
            WARN, ".env file",
            "not found — defaults will be used",
            fix_hint="Create .env with TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, ORCH_VAULT_PATH",
            fix_fn=_fix,
        )

    # Check for required keys
    missing = []
    content = env_file.read_text(encoding="utf-8", errors="replace")
    for key in ("TELEGRAM_BOT_TOKEN", "ORCH_VAULT_PATH"):
        if not any(line.startswith(key + "=") for line in content.splitlines()):
            missing.append(key)

    if missing:
        return CheckResult(
            WARN, ".env file",
            f"found but missing keys: {', '.join(missing)}",
        )
    return CheckResult(PASS, ".env file", str(env_file))


def check_memory_dir() -> CheckResult:
    """Check that the memory directory is accessible and writable."""
    try:
        from config import VAULT_PATH
        memory_root = VAULT_PATH / "99_System" / "AI" / "memory"

        if not VAULT_PATH.is_dir():
            return CheckResult(WARN, "Memory dir", "vault not accessible — skipped")

        if not memory_root.exists():
            def _fix():
                (memory_root / "task_results").mkdir(parents=True, exist_ok=True)
                (memory_root / "archive").mkdir(parents=True, exist_ok=True)
                (memory_root / "daily").mkdir(parents=True, exist_ok=True)
                print(f"    Created memory directory at {memory_root}")

            return CheckResult(
                WARN, "Memory dir",
                f"not found: {memory_root}",
                fix_hint="Will be created automatically on first task completion",
                fix_fn=_fix,
            )

        task_results = memory_root / "task_results"
        daily_dir = memory_root / "daily"
        curated = memory_root / "MEMORY.md"
        count = len(list(task_results.glob("*.md"))) if task_results.exists() else 0
        daily_count = len(list(daily_dir.glob("*.md"))) if daily_dir.exists() else 0
        has_curated = curated.exists()
        details = f"{count} results, {daily_count} daily logs"
        if has_curated:
            details += ", MEMORY.md present"
        return CheckResult(PASS, "Memory dir", f"{memory_root.name} ({details})")
    except Exception as e:
        return CheckResult(WARN, "Memory dir", f"check failed: {e}")


def check_heartbeat_file() -> CheckResult:
    """Check that HEARTBEAT.md exists and is parseable."""
    try:
        from config import HEARTBEAT_FILE
        if not HEARTBEAT_FILE.exists():
            def _fix():
                HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
                HEARTBEAT_FILE.write_text(
                    "# Heartbeat Checks\n\n"
                    "## Every 30 minutes\n"
                    "- [ ] Check if queue has been empty for >2 hours → notify via Telegram\n\n"
                    "## Every 2 hours\n"
                    "- [ ] Check disk space on project drives\n\n"
                    "## Daily (first run after 08:00)\n"
                    "- [ ] Summarize yesterday's completed tasks → post to Telegram\n",
                    encoding="utf-8",
                )
                print(f"    Created HEARTBEAT.md at {HEARTBEAT_FILE}")

            return CheckResult(
                WARN, "HEARTBEAT.md",
                f"not found: {HEARTBEAT_FILE}",
                fix_hint="Create HEARTBEAT.md in vault 99_System/AI/",
                fix_fn=_fix,
            )

        from heartbeat import _parse_heartbeat_md
        content = HEARTBEAT_FILE.read_text(encoding="utf-8")
        items = _parse_heartbeat_md(content)
        return CheckResult(PASS, "HEARTBEAT.md", f"{len(items)} check(s) configured")
    except Exception as e:
        return CheckResult(WARN, "HEARTBEAT.md", f"check failed: {e}")


def check_profiles() -> CheckResult:
    """Scan PROFILES_DIR, report count and any invalid YAML."""
    try:
        from config import PROFILES_DIR, VAULT_PATH
        if not VAULT_PATH.is_dir():
            return CheckResult(WARN, "Profiles dir", "vault not accessible — skipped")

        if not PROFILES_DIR.exists():
            def _fix():
                PROFILES_DIR.mkdir(parents=True, exist_ok=True)
                print(f"    Created profiles directory at {PROFILES_DIR}")

            return CheckResult(
                WARN, "Profiles dir",
                f"not found: {PROFILES_DIR}",
                fix_hint="Will be created automatically on first profile use",
                fix_fn=_fix,
            )

        yaml_files = list(PROFILES_DIR.glob("*.yaml"))
        if not yaml_files:
            return CheckResult(WARN, "Profiles dir", f"no profiles found in {PROFILES_DIR}")

        # Validate each YAML
        invalid = []
        for f in yaml_files:
            try:
                import yaml
                with open(f, encoding="utf-8") as fh:
                    data = yaml.safe_load(fh)
                if not isinstance(data, dict):
                    invalid.append(f.name)
            except Exception:
                invalid.append(f.name)

        if invalid:
            return CheckResult(
                WARN, "Profiles dir",
                f"{len(yaml_files)} profiles, {len(invalid)} invalid: {', '.join(invalid)}"
            )

        return CheckResult(PASS, "Profiles dir", f"{len(yaml_files)} profile(s) found")
    except Exception as e:
        return CheckResult(WARN, "Profiles dir", f"check failed: {e}")


# Shipped example that `--fix` copies to policy.yaml (same pattern as .env.example).
_POLICY_EXAMPLE = Path(__file__).resolve().parent / "policy.example.yaml"


def check_policy_file() -> CheckResult:
    """Check that policy.yaml exists and is valid YAML."""
    try:
        from config import POLICY_FILE, VAULT_PATH
        if not VAULT_PATH.is_dir():
            return CheckResult(WARN, "Policy file", "vault not accessible — skipped")

        if not POLICY_FILE.exists():
            if not _POLICY_EXAMPLE.is_file():
                return CheckResult(
                    WARN, "Policy file",
                    f"not found: {POLICY_FILE} (and no example at {_POLICY_EXAMPLE})",
                    fix_hint="Restore policy.example.yaml from the repository",
                )

            def _fix():
                # Byte copy of the shipped example. "xb" never overwrites: a policy.yaml
                # that appeared since the check ran stays exactly as it is.
                content = _POLICY_EXAMPLE.read_bytes()
                POLICY_FILE.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with open(POLICY_FILE, "xb") as f:
                        f.write(content)
                except FileExistsError:
                    print(f"    {POLICY_FILE} already exists — left unchanged.")
                    return
                print(f"    Created policy.yaml at {POLICY_FILE} from {_POLICY_EXAMPLE.name}")

            return CheckResult(
                WARN, "Policy file",
                f"not found: {POLICY_FILE}",
                fix_hint=f"Copy {_POLICY_EXAMPLE.name} to {POLICY_FILE}",
                fix_fn=_fix,
            )

        try:
            import yaml
            with open(POLICY_FILE, encoding="utf-8") as f:
                data = yaml.safe_load(f)
            if not isinstance(data, dict):
                return CheckResult(FAIL, "Policy file", "invalid YAML (not a mapping)")
            auto_count = len(data.get("auto", []))
            approve_count = len(data.get("approve", []))
            deny_count = len(data.get("deny", []))
            providers = data.get("tool_providers")
            provider_count = len(providers) if isinstance(providers, dict) else 0

            # Tool-contract schema check (P3) — non-fatal warnings stay in details.
            contract_warnings = _validate_tool_contracts(data.get("tool_contracts"))
            contract_count = (
                len(data["tool_contracts"]) if isinstance(data.get("tool_contracts"), dict) else 0
            )
            details = f"{auto_count} auto, {approve_count} approve, {deny_count} deny rules"
            if provider_count:
                details += f", {provider_count} tool_providers entries"
            if contract_count:
                details += f", {contract_count} tool contracts"
            if contract_warnings:
                details += " [WARN: " + "; ".join(contract_warnings[:3])
                if len(contract_warnings) > 3:
                    details += f"; +{len(contract_warnings) - 3} more"
                details += "]"
                return CheckResult(WARN, "Policy file", details)
            return CheckResult(PASS, "Policy file", details)
        except Exception as e:
            return CheckResult(FAIL, "Policy file", f"invalid YAML: {e}")
    except Exception as e:
        return CheckResult(WARN, "Policy file", f"check failed: {e}")


def _validate_tool_contracts(contracts_raw) -> list[str]:
    """Schema-validate the tool_contracts section. Returns a list of warning strings.

    Loose validation: structure must be sane, but unknown keys are accepted.
    The PolicyEngine itself ignores unknown fields silently — Doctor surfaces
    obvious typos so the user notices before they take effect.
    """
    if contracts_raw is None:
        return []  # Section absent → not an error, contracts are optional
    warnings: list[str] = []
    if not isinstance(contracts_raw, dict):
        return [f"tool_contracts must be a mapping (got {type(contracts_raw).__name__})"]

    valid_top_keys = {"budget", "stop_conditions", "reporting_path"}
    valid_budget_keys = {"max_iterations", "max_runtime_sec", "max_files_touched"}

    for tool_name, entry in contracts_raw.items():
        if not isinstance(entry, dict):
            warnings.append(f"{tool_name}: entry must be a mapping")
            continue
        for k in entry:
            if k not in valid_top_keys:
                warnings.append(f"{tool_name}: unknown key '{k}'")
        budget = entry.get("budget")
        if budget is not None:
            if not isinstance(budget, dict):
                warnings.append(f"{tool_name}.budget: must be a mapping")
            else:
                for bk, bv in budget.items():
                    if bk not in valid_budget_keys:
                        warnings.append(f"{tool_name}.budget.{bk}: unknown budget key")
                    elif bv is not None and (not isinstance(bv, int) or bv <= 0):
                        warnings.append(f"{tool_name}.budget.{bk}: must be a positive int")
        stop = entry.get("stop_conditions")
        if stop is not None and not isinstance(stop, (list, tuple)):
            warnings.append(f"{tool_name}.stop_conditions: must be a list")
        report = entry.get("reporting_path")
        if report is not None and not isinstance(report, str):
            warnings.append(f"{tool_name}.reporting_path: must be a string")
    return warnings


def check_model_aliases() -> CheckResult:
    """CLI-probe every entry in CLAUDE/GEMINI/CODEX_MODEL_ALIASES (Gemini only while it is in
    ``dispatcher._PRIORITY``).

    Cheap definitive check — the LLM Phase B from the heartbeat is intentionally
    NOT included here so `--doctor` stays fast and side-effect-free. Verdict:
    - PASS: all model IDs respond to a minimal ping.
    - WARN: one or more transient probe errors (rate-limit, timeout) — could not verify.
    - FAIL: at least one ID was rejected as unknown/deprecated by its provider CLI.

    Probes run concurrently (ThreadPoolExecutor) — `_forced_model` is
    threading.local on the provider singletons, so per-thread model
    selection is safe.
    """
    try:
        from concurrent.futures import ThreadPoolExecutor

        from config import (
            CLAUDE_MODEL_ALIASES,
            CODEX_MODEL_ALIASES,
            GEMINI_MODEL_ALIASES,
        )
        from heartbeat import _probe_model
    except ImportError as e:
        return CheckResult(WARN, "Model IDs", f"import failed: {e}")

    probes: list[tuple[str, str, str]] = []  # (provider, tag, model_id)
    # Vibe (and OpenRouter) are deliberately not probed: both are pay-per-token,
    # and a liveness ping on every `--doctor` run would spend real money to learn
    # something the CLI-presence check already covers.
    # Gemini only while it is in the dispatcher chain: no live calls for a retired provider.
    chain = _dispatcher_chain()
    for provider, mapping in (
        ("claude", CLAUDE_MODEL_ALIASES),
        ("gemini", GEMINI_MODEL_ALIASES),
        ("codex",  CODEX_MODEL_ALIASES),
    ):
        if provider == "gemini" and "gemini" not in chain:
            continue
        for tag, model_id in mapping.items():
            probes.append((provider, tag, model_id))

    total = len(probes)
    dead: list[str] = []
    transient: list[str] = []

    def _run_probe(item: tuple[str, str, str]) -> tuple[str, str, bool, str]:
        provider, tag, model_id = item
        try:
            alive, detail = _probe_model(provider, model_id, timeout_sec=20)
            return tag, model_id, alive, detail
        except Exception as e:
            return tag, model_id, True, f"transient probe error: {e}"

    # max_workers=total caps at the actual number of probes; subprocess I/O
    # dominates so the GIL is a non-issue.
    with ThreadPoolExecutor(max_workers=max(1, total)) as pool:
        for tag, model_id, alive, detail in pool.map(_run_probe, probes):
            if not alive:
                dead.append(f"{tag} → {model_id}: {detail}")
            elif detail and detail.startswith("transient"):
                transient.append(f"{tag} ({model_id})")

    if dead:
        msg = f"{len(dead)}/{total} dead — " + "; ".join(dead[:3])
        if len(dead) > 3:
            msg += f"; +{len(dead) - 3} more"
        return CheckResult(
            FAIL, "Model IDs", msg,
            fix_hint="Update config.py CLAUDE/GEMINI/CODEX_MODEL_ALIASES with current IDs from each provider's docs",
        )
    if transient:
        msg = f"{total - len(transient)}/{total} verified, {len(transient)} unverified (transient errors)"
        return CheckResult(WARN, "Model IDs", msg)
    return CheckResult(PASS, "Model IDs", f"{total} aliases verified live via CLI ping")


def check_worktrees() -> CheckResult:
    """Scan ALLOWED_CWD_ROOTS for orphaned .worktrees/parallel-* directories
    left behind by failed/crashed #parallel #worktree runs and offer to prune
    them via `git worktree prune` (--fix).

    PASS  — no worktrees subdirs found
    WARN  — orphaned worktrees present (fixable)
    """
    from config import ALLOWED_CWD_ROOTS, PARALLEL_WORKTREE_ROOT

    if not ALLOWED_CWD_ROOTS:
        return CheckResult(PASS, "Worktrees", "no allowed CWD roots configured — skipped")

    found: list[Path] = []
    for root in ALLOWED_CWD_ROOTS:
        if not root.is_dir():
            continue
        try:
            for wt_root in root.glob(f"**/{PARALLEL_WORKTREE_ROOT}"):
                if not wt_root.is_dir():
                    continue
                for child in wt_root.glob("parallel-*"):
                    if child.is_dir():
                        found.append(child)
        except OSError:
            continue

    if not found:
        return CheckResult(PASS, "Worktrees", "no orphaned parallel worktrees")

    def _fix():
        # Run `git worktree prune` in each parent repo that owns a leftover worktree.
        # Then attempt `git worktree remove --force` for each directory still on disk.
        pruned_repos: set[Path] = set()
        for wt_path in found:
            repo_root = wt_path.parent.parent  # <repo>/.worktrees/parallel-X → <repo>
            if repo_root not in pruned_repos:
                try:
                    subprocess.run(
                        ["git", "worktree", "prune"],
                        cwd=str(repo_root), capture_output=True, text=True, timeout=15,
                    )
                    pruned_repos.add(repo_root)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            try:
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(wt_path)],
                    cwd=str(repo_root), capture_output=True, text=True, timeout=30,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
        print(f"    pruned {len(pruned_repos)} repo(s) and attempted removal of {len(found)} worktree dir(s)")

    return CheckResult(
        WARN, "Worktrees",
        f"{len(found)} orphaned parallel worktree(s) found",
        fix_hint=f"git worktree prune in {len(set(p.parent.parent for p in found))} repo(s)",
        fix_fn=_fix,
    )


def check_skills() -> CheckResult:
    try:
        from skills.discovery import discover_skills
        from skills.gating import check_requirements
        skills = discover_skills(vault_path=VAULT_PATH)
        total = len(skills)
        gated = 0
        for skill in skills.values():
            ok, _ = check_requirements(skill)
            if not ok:
                gated += 1
        available = total - gated
        msg = f"{total} discovered, {available} available, {gated} gated"
        return CheckResult(PASS if total > 0 else WARN, "Skills", msg)
    except Exception as e:
        return CheckResult(WARN, "Skills", f"discovery failed: {e}")


# ── Formatting ─────────────────────────────────────────────────────────────────

def _format_result(r: CheckResult) -> str:
    if r.status == PASS:
        tag = GREEN(f"[{PASS}]")
    elif r.status == FAIL:
        tag = RED(f"[{FAIL}]")
    else:
        tag = YELLOW(f"[{WARN}]")

    label = r.label.ljust(18)
    line = f"{tag} {label} {r.message}"
    if r.fix_hint and r.status != PASS:
        line += f"\n  {YELLOW('Fix')}: {r.fix_hint}"
    return line


# ── Main doctor runner ─────────────────────────────────────────────────────────

def run_doctor(fix: bool = False, yes: bool = False) -> bool:
    """Run all checks. Returns True if all pass/warn (no fails)."""
    print(BOLD("\nAI Orchestrator — Doctor"))
    print("=" * 40)

    checks = [
        check_claude_cli(),
        check_gemini_cli(),
        check_codex_cli(),
        check_vibe_cli(),
        check_opencode_cli(),
        check_node(),
        check_git(),
        check_cclimits(),
        check_vault_path(),
        check_queue_file(),
        check_path_map(),
        check_telegram_bot(),
        check_env_file(),
        check_skills(),
        check_memory_dir(),
        check_heartbeat_file(),
        check_profiles(),
        check_policy_file(),
        check_model_aliases(),
        check_worktrees(),
    ]

    _apply_chain_rule(checks)

    any_fail = False
    fixable = []

    for r in checks:
        print(_format_result(r))
        if r.status == FAIL:
            any_fail = True
        if r.status in (FAIL, WARN) and r.fix_fn:
            fixable.append(r)

    print()

    if fix and fixable:
        print(BOLD("Fixable issues:"))
        for r in fixable:
            print(f"  • {r.label}: {r.fix_hint or 'auto-fix available'}")
            if yes:
                apply = True
            else:
                answer = input(f"  Apply fix for '{r.label}'? [y/N] ").strip().lower()
                apply = answer == "y"
            if apply:
                try:
                    r.fix_fn()
                except Exception as e:
                    print(f"    Fix failed: {e}")
        print()

    if any_fail:
        print(RED("Result: FAIL — fix the issues above and re-run --doctor"))
    else:
        print(GREEN("Result: OK — all checks passed or warned only"))

    return not any_fail


# ── Startup checks (minimal subset for run_watch) ─────────────────────────────

def run_startup_checks() -> bool:
    """Run critical startup checks: vault, queue, ≥1 provider CLI.

    Returns True if all critical checks pass.
    Prints errors and returns False on any failure.
    """
    failed = False

    vault_check = check_vault_path()
    if vault_check.status == FAIL:
        print(f"CRITICAL: {vault_check.label}: {vault_check.message}")
        failed = True

    queue_check = check_queue_file()
    if queue_check.status == FAIL:
        print(f"CRITICAL: {queue_check.label}: {queue_check.message}")
        failed = True
    elif queue_check.status == WARN and queue_check.fix_fn:
        # Auto-create queue file on startup
        try:
            queue_check.fix_fn()
        except Exception:
            pass

    # At least one provider CLI must be available
    cli_checks = {"claude": check_claude_cli, "gemini": check_gemini_cli, "codex": check_codex_cli}
    provider_checks = [(p, cli_checks[p]()) for p in _dispatcher_chain() if p in cli_checks]
    available_providers = [name for name, r in provider_checks if r.status == PASS]
    if not available_providers:
        names = ", ".join(name for name, _ in provider_checks)
        print(f"CRITICAL: No provider CLIs found ({names}). Install at least one.")
        for name, r in provider_checks:
            print(f"  {name}: {r.message}  {r.fix_hint}")
        failed = True
    else:
        print(f"[startup] Providers available: {', '.join(available_providers)}")

    if failed:
        # Try to send Telegram warning if possible
        try:
            from notifier import notify_error
            notify_error("startup", "system", "Startup checks failed — orchestrator not started")
        except Exception:
            pass

    return not failed
