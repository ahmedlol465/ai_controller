"""Installer tests: Firefox profile discovery, XPI build, user.js backup/idempotency."""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from computer_agent.automation.extension_install import (
    EXTENSION_FILES,
    MARKER,
    REQUIRED_PREFS,
    XPI_NAME,
    build_xpi,
    find_default_profile,
    firefox_roots,
    install_extension,
    running_firefox_pid,
)
from computer_agent.cli import build_parser, cmd_install_extension
from conftest import ROOT


def test_build_xpi_contains_manifest_and_scripts():
    xpi = build_xpi(ROOT)
    assert xpi.is_file()
    with zipfile.ZipFile(xpi) as zf:
        assert zf.namelist() == EXTENSION_FILES
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["manifest_version"] == 2
        assert manifest["browser_specific_settings"]["gecko"]["id"] == "computer-agent@local"
        assert "tabs" in manifest["permissions"] and "<all_urls>" in manifest["permissions"]
        cfg = json.loads(zf.read("config.json"))
        assert cfg["ws_url"].startswith("ws://127.0.0.1:") and cfg["token"]


def test_firefox_roots_and_default_profile(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    home = tmp_path / "home"
    root = home / ".config" / "mozilla" / "firefox"
    for name in ("abc.default-esr", "other.default"):
        (root / name).mkdir(parents=True)
    (root / "profiles.ini").write_text(
        "[Profile0]\nName=default-esr\nIsRelative=1\nPath=abc.default-esr\n"
        "[Profile1]\nName=other\nIsRelative=1\nPath=other.default\nDefault=1\n",
        encoding="utf-8",
    )
    (root / "installs.ini").write_text("[3B6073811A6ABF12]\nDefault=abc.default-esr\nLocked=1\n", encoding="utf-8")

    roots = firefox_roots(home)
    assert roots == [root.resolve()]
    assert find_default_profile(roots) == (root / "abc.default-esr").resolve()


def test_find_default_profile_uses_profiles_default_flag(tmp_path):
    root = tmp_path / "firefox"
    (root / "p0").mkdir(parents=True)
    (root / "p1").mkdir()
    (root / "profiles.ini").write_text(
        "[Profile0]\nName=first\nIsRelative=1\nPath=p0\n"
        "[Profile1]\nName=second\nIsRelative=1\nPath=p1\nDefault=1\n",
        encoding="utf-8",
    )
    assert find_default_profile([root]) == (root / "p1").resolve()


def test_find_default_profile_skips_missing_paths_and_errors(tmp_path):
    root = tmp_path / "firefox"
    (root / "real").mkdir(parents=True)
    (root / "profiles.ini").write_text(
        "[Profile0]\nPath=gone\nDefault=1\n[Profile1]\nPath=real\n", encoding="utf-8"
    )
    assert find_default_profile([root]) == (root / "real").resolve()
    with pytest.raises(RuntimeError, match="could not find a default Firefox profile"):
        find_default_profile([tmp_path / "nothing"])


def test_install_extension_copies_xpi_and_appends_prefs(tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir()
    original = '// my settings\nuser_pref("browser.startup.page", 3);\n'
    (profile / "user.js").write_text(original, encoding="utf-8")

    result = install_extension(profile, ROOT)

    xpi = profile / "extensions" / XPI_NAME
    assert xpi.is_file() and zipfile.is_zipfile(xpi)
    user_js = (profile / "user.js").read_text(encoding="utf-8")
    assert original in user_js
    assert MARKER in user_js
    for name, value in REQUIRED_PREFS:
        assert f'user_pref("{name}", {value});' in user_js
    assert len(result["prefs_added"]) == len(REQUIRED_PREFS)
    backup = Path(result["user_js_backup"])
    assert backup.is_file() and backup.read_text(encoding="utf-8") == original
    assert result["running_pid"] is None

    # Second run is idempotent: no new prefs, no new backup, file unchanged.
    backup_count = len(list(profile.glob("user.js.bak.*")))
    again = install_extension(profile, ROOT)
    assert again["prefs_added"] == []
    assert again["user_js_backup"] is None
    assert len(list(profile.glob("user.js.bak.*"))) == backup_count
    assert (profile / "user.js").read_text(encoding="utf-8") == user_js


def test_install_extension_without_existing_user_js(tmp_path):
    profile = tmp_path / "fresh"
    profile.mkdir()
    result = install_extension(profile, ROOT)
    assert result["prefs_added"] and result["user_js_backup"] is None
    text = (profile / "user.js").read_text(encoding="utf-8")
    assert text.startswith(MARKER)
    for name, value in REQUIRED_PREFS:
        assert f'user_pref("{name}", {value});' in text


def test_install_extension_skips_matching_prefs_and_overrides_conflicts(tmp_path):
    profile = tmp_path / "p"
    profile.mkdir()
    lines = [f'user_pref("{n}", {v});' for n, v in REQUIRED_PREFS[:-1]]
    lines[0] = 'user_pref("xpinstall.signatures.required", true);'  # conflicting value
    (profile / "user.js").write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = install_extension(profile, ROOT)
    # conflicting first pref + missing last pref are added; matching middle ones are skipped
    assert len(result["prefs_added"]) == 2
    text = (profile / "user.js").read_text(encoding="utf-8")
    assert text.count('user_pref("xpinstall.signatures.required"') == 2
    assert text.rstrip().endswith(f'user_pref("{REQUIRED_PREFS[-1][0]}", {REQUIRED_PREFS[-1][1]});')


def test_running_firefox_pid(tmp_path):
    profile = tmp_path / "p"
    profile.mkdir()
    os.symlink(f"127.0.1.1:+{os.getpid()}", profile / "lock")
    assert running_firefox_pid(profile) == os.getpid()
    (profile / "lock").unlink()
    os.symlink("127.0.1.1:+99999999", profile / "lock")
    assert running_firefox_pid(profile) is None
    (profile / "lock").unlink()
    (profile / ".parentlock").touch()
    assert running_firefox_pid(profile) == -1


def test_cli_install_extension_command(tmp_path, capsys):
    profile = tmp_path / "cli-profile"
    profile.mkdir()
    rc = cmd_install_extension(SimpleNamespace(base_dir=ROOT), str(profile))
    out = capsys.readouterr().out
    assert rc == 0
    assert "Installed into profile" in out and str(profile) in out
    assert "xpi" in out.lower()
    assert (profile / "extensions" / XPI_NAME).is_file()

    rc = cmd_install_extension(SimpleNamespace(base_dir=ROOT), str(tmp_path / "missing"))
    assert rc == 1 and "[ERROR]" in capsys.readouterr().out


def test_parser_has_extension_options():
    parser = build_parser()
    args = parser.parse_args(["--install-extension", "--firefox-profile", "/tmp/x"])
    assert args.install_extension and args.firefox_profile == "/tmp/x"
    assert parser.parse_args(["--target", "extension"]).target == "extension"
