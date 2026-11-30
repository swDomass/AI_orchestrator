"""Contract cases for the queue path mapping, shared with PowerShell parity."""

from pathlib import Path

import pytest

import config
from path_map import localize, parse_path_map

VAULT = r"D:\OneDrive - White Lady e.U\Notizbücher\obsidian\cerebrum_v2"
PROJECTS = r"D:\programmieren"
WHITE_LADY = r"D:\OneDrive - White Lady e.U"
MARKETING = WHITE_LADY + r"\WhiteLady - Datenaustausch Dominik\marketing\AI_Marketing"
LINKED_ENGINEERING = r"D:\OneDrive - Linked Engineering GmbH"
RAW_MAP = (
    f"{WHITE_LADY}=/mnt/white-lady; {PROJECTS}=/mnt/projects; broken;"
    f" {VAULT}=/mnt/vault/; {MARKETING}=/mnt/marketing"
)

PARITY_CASES = [
    pytest.param(None, PROJECTS + r"\test", PROJECTS + r"\test", id="unset"),
    pytest.param("", PROJECTS + r"\test", PROJECTS + r"\test", id="empty"),
    pytest.param(
        RAW_MAP,
        VAULT.replace("Notizbücher", "NOTIZBÜCHER") + r"\Übersicht\Änderungen.md",
        "/mnt/vault/Übersicht/Änderungen.md",
        id="vault-umlaut",
    ),
    pytest.param(
        RAW_MAP,
        PROJECTS + r"\privat_python\tool",
        "/mnt/projects/privat_python/tool",
        id="projects",
    ),
    pytest.param(RAW_MAP, MARKETING + r"\plan.md", "/mnt/marketing/plan.md", id="marketing"),
    pytest.param(RAW_MAP, r"d:\Programmieren\x", "/mnt/projects/x", id="case"),
    pytest.param(RAW_MAP, "D:/programmieren/x", "/mnt/projects/x", id="forward-slash"),
    pytest.param(RAW_MAP, r"D:\programmieren2\x", r"D:\programmieren2\x", id="segment-boundary"),
    pytest.param(RAW_MAP, PROJECTS, "/mnt/projects", id="exact"),
    pytest.param(RAW_MAP, VAULT + "\\", "/mnt/vault", id="trailing-separator"),
    pytest.param(
        r"D:\programmieren=\mnt\projects",
        r"D:\programmieren\x\y",
        "/mnt/projects/x/y",
        id="backslash-destination",
    ),
    pytest.param(
        r"D:\programmieren\=/mnt//projects/",
        r"D:\programmieren\\sub\/file",
        "/mnt/projects/sub/file",
        id="duplicate-separators",
    ),
    pytest.param(r"D:\a = /mnt/a=one", r"D:\a\x", "/mnt/a=one/x", id="first-equals"),
    pytest.param(RAW_MAP, LINKED_ENGINEERING + r"\x", LINKED_ENGINEERING + r"\x", id="unmapped"),
    pytest.param(
        RAW_MAP, WHITE_LADY + r"\Verwaltung", "/mnt/white-lady/Verwaltung", id="broad-root"
    ),
    pytest.param(RAW_MAP, "/mnt/vault/Übersicht", "/mnt/vault/Übersicht", id="linux"),
    pytest.param(r"invalid; =/mnt/invalid; D:\invalid= ", PROJECTS, PROJECTS, id="malformed-only"),
    # MSYS form /x/...: only with a non-empty map and outside every Linux destination
    pytest.param(RAW_MAP, "/d/programmieren/x", "/mnt/projects/x", id="msys-mapped"),
    pytest.param(RAW_MAP, "/D/Programmieren/x", "/mnt/projects/x", id="msys-uppercase"),
    pytest.param(RAW_MAP, "/d/programmieren", "/mnt/projects", id="msys-exact"),
    pytest.param(RAW_MAP, "/d/unmapped/x", "/d/unmapped/x", id="msys-unmapped"),
    pytest.param(RAW_MAP, "/d/programmieren2/x", "/d/programmieren2/x", id="msys-segment"),
    pytest.param(None, "/d/programmieren/x", "/d/programmieren/x", id="msys-unset"),
    pytest.param(RAW_MAP, "/d", "/d", id="msys-no-slash"),
    pytest.param(RAW_MAP, "/dd/programmieren/x", "/dd/programmieren/x", id="msys-two-letters"),
    pytest.param(r"D:\programmieren=/d/ziel", "/d/ziel/x", "/d/ziel/x", id="msys-in-destination"),
    pytest.param(r"D:\programmieren=/d/ziel", "/d/ziel", "/d/ziel", id="msys-destination-exact"),
    pytest.param(r"D:\programmieren=/d/ziel", "/d/zielx", "/d/zielx", id="msys-destination-prefix"),
    pytest.param(
        r"D:\programmieren=/d//ziel/", "/d/ziel/x", "/d/ziel/x", id="msys-destination-normalized"
    ),
    pytest.param(r"D:\ziel=/d/ziel", "/D/ziel/x", "/d/ziel/x", id="msys-destination-case"),
    pytest.param(r"D:\a=/d/b", "/d/a/x", "/d/b/x", id="msys-remapped-into-msys-like"),
    pytest.param(r"D:\programmieren=/", "/d/programmieren/x", "/d/programmieren/x", id="msys-root"),
]


@pytest.mark.parametrize("raw,source,expected", PARITY_CASES)
def test_localize(raw, source, expected):
    mapping = parse_path_map(raw)
    localized = localize(source, mapping, posix=True)
    assert localized == expected
    assert localize(localized, mapping, posix=True) == localized


@pytest.mark.parametrize("raw", [None, ""])
def test_parse_path_map_empty(raw):
    assert parse_path_map(raw) == ()


def test_parse_path_map_trims_sorts_and_splits_at_first_equals():
    raw = r" D:\a = /mnt/a=one ; malformed; =/mnt/blank ; D:\b= ; D:\a\long = /mnt/long "
    assert parse_path_map(raw) == ((r"D:\a\long", "/mnt/long"), (r"D:\a", "/mnt/a=one"))


@pytest.mark.parametrize(
    "raw,source,expected",
    [
        pytest.param(RAW_MAP, "/d/programmieren/sub/file", "/mnt/projects/sub/file", id="mapped"),
        pytest.param(RAW_MAP, "/e/native/path", "/e/native/path", id="unmapped"),
        pytest.param("", "/d/programmieren/sub/file", "/d/programmieren/sub/file", id="disabled"),
    ],
)
def test_localize_msys(raw, source, expected):
    assert localize(source, parse_path_map(raw), posix=True) == expected


def test_localize_preserves_msys_shaped_linux_destination():
    mapping = parse_path_map(r"D:\source=/d/target;D:\target=/mnt/other;D:\target2=/mnt/sibling")
    localized = localize(r"D:\source\x", mapping, posix=True)
    assert localized == "/d/target/x"
    assert localize(localized, mapping, posix=True) == localized
    assert localize("/d/target2/x", mapping, posix=True) == "/mnt/sibling/x"


@pytest.mark.parametrize("raw", ["", RAW_MAP])
def test_localize_leaves_relative_backslashes_for_the_caller(raw):
    source = r"scripts\verify.ps1"
    assert localize(source, parse_path_map(raw), posix=True) == source


def test_localize_windows_identity():
    assert localize(PROJECTS, parse_path_map(RAW_MAP), posix=False) == PROJECTS


def test_allowed_cwd_roots_localizes_without_dropping_unmapped_roots(monkeypatch):
    monkeypatch.setattr(config, "PATH_MAP", parse_path_map(RAW_MAP))
    roots = f" {PROJECTS} ; ; {LINKED_ENGINEERING} ; /native "
    assert config._parse_allowed_cwd_roots(roots, posix=True) == [
        Path("/mnt/projects"),
        Path(LINKED_ENGINEERING),
        Path("/native"),
    ]
    assert config._parse_allowed_cwd_roots(LINKED_ENGINEERING, posix=True) == [
        Path(LINKED_ENGINEERING)
    ]


def test_allowed_cwd_roots_without_mapping_preserves_windows_paths(monkeypatch):
    monkeypatch.setattr(config, "PATH_MAP", ())
    assert config._parse_allowed_cwd_roots(f" {PROJECTS} ; {VAULT} ", posix=False) == [
        Path(PROJECTS),
        Path(VAULT),
    ]
