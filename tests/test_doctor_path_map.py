"""Doctor self-check for ORCH_PATH_MAP (Windows to Linux path mapping)."""

import doctor

PROG = "D:\\programmieren"


def _env(monkeypatch, tmp_path, *, path_map=None, roots="", queue=""):
    if path_map is None:
        monkeypatch.delenv("ORCH_PATH_MAP", raising=False)
    else:
        monkeypatch.setenv("ORCH_PATH_MAP", path_map)
    monkeypatch.setenv("ALLOWED_CWD_ROOTS", roots)
    queue_file = tmp_path / "queue.md"
    queue_file.write_text(queue, encoding="utf-8")
    monkeypatch.setattr(doctor, "QUEUE_FILE", queue_file)


def _target(tmp_path):
    target = tmp_path / "prog"
    target.mkdir()
    return target


def test_unset_is_ok_with_info_line(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    r = doctor.check_path_map(posix=False)
    assert r.status == doctor.PASS
    assert "keine Zuordnung (Windows-Betrieb)" in r.message


def test_empty_value_counts_as_unset(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, path_map="  ")
    assert doctor.check_path_map(posix=False).status == doctor.PASS


def test_existing_target_is_ok(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, path_map=f"{PROG}={_target(tmp_path)}")
    r = doctor.check_path_map(posix=True)
    assert r.status == doctor.PASS
    assert "1 Eintraege" in r.message


def test_missing_target_warns(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, path_map=f"{PROG}={tmp_path / 'fehlt'}")
    r = doctor.check_path_map(posix=True)
    assert r.status == doctor.WARN
    assert "Ziel fehlt" in r.message


def test_broken_entry_warns_with_raw_text(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, path_map=f"D:\\a={_target(tmp_path)};kaputt-ohne-gleich;=x")
    r = doctor.check_path_map(posix=True)
    assert r.status == doctor.WARN
    assert "kaputt-ohne-gleich" in r.message
    assert "ignoriert" in r.message


def test_posix_root_without_entry_is_note_in_pass_text(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, path_map=f"{PROG}={_target(tmp_path)}", roots=f"{PROG};C:\\andere")
    r = doctor.check_path_map(posix=True)
    assert r.status == doctor.PASS
    assert "1 Wurzel(n) ohne Zuordnung" in r.message
    assert "bewusst ohne Freigabe" in r.message
    assert "C:\\andere" in r.message
    assert PROG not in r.message.split("Freigabe:")[1]


def test_posix_queue_line_without_entry_warns_with_line_number(monkeypatch, tmp_path):
    queue = (
        "## Queue\n"
        f"- [ ] gut cwd:{PROG}\\x #timeout:5m\n"
        "- [ ] schlecht cwd:E:\\fremd\\y\n"
        "- [x] erledigt cwd:F:\\alt\n"
        "- [ ] ohne cwd\n"
    )
    _env(monkeypatch, tmp_path, path_map=f"{PROG}={_target(tmp_path)}", queue=queue)
    r = doctor.check_path_map(posix=True)
    assert r.status == doctor.WARN
    assert "Zeile 3" in r.message
    assert "E:\\fremd\\y" in r.message
    assert "Zeile 2" not in r.message
    assert "F:" not in r.message


def test_posix_queue_trailing_comment_is_no_false_alarm(monkeypatch, tmp_path):
    queue = (
        "## Queue\n"
        f"- [ ] a cwd:{PROG} <!-- retry: 2 -->\n"
        f"- [ ] b cwd:{PROG} <!-- hang: 2 -->\n"
    )
    _env(monkeypatch, tmp_path, path_map=f"{PROG}={_target(tmp_path)}", queue=queue)
    r = doctor.check_path_map(posix=True)
    assert r.status == doctor.PASS, r.message


def test_posix_queue_indented_line_is_ignored(monkeypatch, tmp_path):
    queue = "## Queue\n  - [ ] eingerueckt cwd:E:\\fremd\n\t- [ ] tab cwd:E:\\fremd\n"
    _env(monkeypatch, tmp_path, path_map=f"{PROG}={_target(tmp_path)}", queue=queue)
    assert doctor.check_path_map(posix=True).status == doctor.PASS


def test_posix_queue_unmapped_line_with_trailing_comment_still_warns(monkeypatch, tmp_path):
    queue = "## Queue\n- [ ] t cwd:E:\\fremd <!-- retry: 1 -->\n"
    _env(monkeypatch, tmp_path, path_map=f"{PROG}={_target(tmp_path)}", queue=queue)
    r = doctor.check_path_map(posix=True)
    assert r.status == doctor.WARN
    assert "Zeile 2" in r.message
    assert "E:\\fremd" in r.message
    assert "<!--" not in r.message


def test_posix_queue_lines_outside_queue_section_are_ignored(monkeypatch, tmp_path):
    queue = (
        "## Beispiele\n"
        "- [ ] Beispiel cwd:E:\\fremd\n"
        "## Queue\n"
        f"- [ ] echt cwd:{PROG}\n"
        "## Archiv\n"
        "- [ ] alt cwd:G:\\alt\n"
    )
    _env(monkeypatch, tmp_path, path_map=f"{PROG}={_target(tmp_path)}", queue=queue)
    r = doctor.check_path_map(posix=True)
    assert r.status == doctor.PASS, r.message


def test_posix_queue_line_number_counts_from_file_start(monkeypatch, tmp_path):
    queue = "# Kopf\n\n## Queue\n- [ ] schlecht cwd:E:\\fremd\n"
    _env(monkeypatch, tmp_path, path_map=f"{PROG}={_target(tmp_path)}", queue=queue)
    r = doctor.check_path_map(posix=True)
    assert r.status == doctor.WARN
    assert "Zeile 4" in r.message


def test_posix_empty_map_with_windows_roots_warns(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, roots=f"{PROG};C:\\x")
    r = doctor.check_path_map(posix=True)
    assert r.status == doctor.WARN
    assert "keine Zuordnung gesetzt" in r.message
    assert "2 Windows-Wurzel(n)" in r.message
    assert "Windows-Betrieb" not in r.message


def test_posix_empty_map_without_windows_roots_is_not_windows_operation(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, roots="/srv/work")
    r = doctor.check_path_map(posix=True)
    assert r.status == doctor.PASS
    assert "Windows-Betrieb" not in r.message


def test_windows_with_roots_and_empty_map_stays_ok(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, roots=PROG)
    r = doctor.check_path_map(posix=False)
    assert r.status == doctor.PASS
    assert "Windows-Betrieb" in r.message


def test_target_with_backslashes_is_normalised_before_is_dir(monkeypatch, tmp_path):
    target = _target(tmp_path)
    real_path = doctor.Path
    monkeypatch.setattr(doctor, "Path", lambda p: target if str(p) == "/mnt/data/prog" else real_path(p))
    _env(monkeypatch, tmp_path, path_map=f"{PROG}=\\mnt\\data\\prog")
    r = doctor.check_path_map(posix=True)
    assert r.status == doctor.PASS, r.message
    assert "Ziel fehlt" not in r.message


def test_windows_ignores_queue_and_roots(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, roots="C:\\x", queue="- [ ] t cwd:E:\\fremd\n")
    assert doctor.check_path_map(posix=False).status == doctor.PASS


def test_windows_with_path_map_set_warns(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, path_map=f"{PROG}={_target(tmp_path)}", roots="C:\\x",
         queue="- [ ] t cwd:E:\\fremd\n")
    r = doctor.check_path_map(posix=False)
    assert r.status == doctor.WARN
    assert "unter Windows gesetzt" in r.message
    assert "nur im Container setzen" in r.message
    assert "Zeile" not in r.message
    assert "Wurzel" not in r.message


def test_run_doctor_lists_path_map_check(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    ok = doctor.CheckResult(doctor.PASS, "x", "ok")
    for name in [n for n in dir(doctor) if n.startswith("check_") and n != "check_path_map"]:
        monkeypatch.setattr(doctor, name, lambda ok=ok: ok)
    doctor.run_doctor()
    assert "Path map" in capsys.readouterr().out
