"""Optional parity check against the Vault's Resolve-OrchPath helper."""

import os
import subprocess
from pathlib import Path

import pytest
from test_path_map import PARITY_CASES

from path_map import localize, parse_path_map

_script_env = os.environ.get("ORCH_PFADE_PS1")
_script = Path(_script_env).resolve() if _script_env else None


def _ps_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


@pytest.mark.skipif(_script is None, reason="ORCH_PFADE_PS1 ist nicht gesetzt")
@pytest.mark.parametrize("raw,source,_expected", PARITY_CASES)
def test_resolve_orch_path_matches_python(raw, source, _expected):
    env = os.environ.copy()
    if raw is None:
        env.pop("ORCH_PATH_MAP", None)
    else:
        env["ORCH_PATH_MAP"] = raw
    # pwsh writes in the console code page on Windows; force UTF-8 so umlauts survive.
    command = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        f". {_ps_literal(str(_script))}; Resolve-OrchPath {_ps_literal(source)}"
    )
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-c", command],
        env=env,
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    assert result.stdout.rstrip("\r\n") == localize(source, parse_path_map(raw), posix=True)
