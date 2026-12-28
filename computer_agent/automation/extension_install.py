"""Install the Computer Agent Bridge extension into a normal Firefox profile.

The extension is unsigned, so Firefox ESR needs ``xpinstall.signatures.required``
disabled plus sideload auto-enable preferences for the profile to load an XPI
copied into ``<profile>/extensions/``. Those prefs are appended to the profile's
``user.js`` (backed up first) and are idempotent.

This module never closes or restarts Firefox. If the profile is locked by a
running Firefox, the new extension simply appears after the next normal restart.
"""

from __future__ import annotations

import configparser
import os
import re
import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

EXTENSION_ID = "computer-agent@local"
XPI_NAME = f"{EXTENSION_ID}.xpi"
EXTENSION_FILES = ["manifest.json", "background.js", "content.js", "config.json"]
REQUIRED_PREFS = [
    ("xpinstall.signatures.required", "false"),
    ("extensions.autoDisableScopes", "0"),
    ("extensions.enabledScopes", "15"),
    ("extensions.startupScanScopes", "15"),
]
MARKER = "// Computer Agent Bridge extension"


def build_xpi(base_dir: Path | str | None = None) -> Path:
    """Zip extension/ into dist/computer_agent_extension.xpi and return its path."""
    root = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parent.parent.parent
    src = root / "extension"
    out = root / "dist" / "computer_agent_extension.xpi"
    for name in EXTENSION_FILES:
        if not (src / name).is_file():
            raise FileNotFoundError(f"extension file missing: {src / name}")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in EXTENSION_FILES:
            zf.write(src / name, arcname=name)
    tmp.replace(out)
    return out


def firefox_roots(home: Path | None = None) -> list[Path]:
    """Return existing Firefox profile roots for this user (XDG first)."""
    home = Path(home) if home is not None else Path.home()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    candidates = [xdg / "mozilla" / "firefox", home / ".mozilla" / "firefox"]
    roots: list[Path] = []
    for path in candidates:
        if path.is_dir() and path not in roots:
            roots.append(path)
    return roots


def _read_ini(path: Path) -> configparser.RawConfigParser | None:
    parser = configparser.RawConfigParser()
    parser.optionxform = str  # preserve keys; section names are case-sensitive
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error):
        return None
    return parser


def _resolve(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def _from_installs_ini(root: Path) -> Path | None:
    parser = _read_ini(root / "installs.ini")
    if parser is None:
        return None
    for section in parser.sections():
        if parser.has_option(section, "Default"):
            candidate = _resolve(root, parser.get(section, "Default").strip())
            if candidate.is_dir():
                return candidate
    return None


def _from_profiles_ini(root: Path) -> Path | None:
    parser = _read_ini(root / "profiles.ini")
    if parser is None:
        return None
    sections = parser.sections()
    # 1) An [Install...] section names the active default profile.
    for section in sections:
        if section.lower().startswith("install") and parser.has_option(section, "Default"):
            candidate = _resolve(root, parser.get(section, "Default").strip())
            if candidate.is_dir():
                return candidate
    # 2) A [ProfileN] marked Default=1.
    for section in sections:
        if (
            section.lower().startswith("profile")
            and parser.has_option(section, "Path")
            and parser.get(section, "Default", fallback="0").strip() == "1"
        ):
            candidate = _resolve(root, parser.get(section, "Path").strip())
            if candidate.is_dir():
                return candidate
    # 3) Any profile that exists on disk.
    for section in sections:
        if section.lower().startswith("profile") and parser.has_option(section, "Path"):
            candidate = _resolve(root, parser.get(section, "Path").strip())
            if candidate.is_dir():
                return candidate
    return None


def find_default_profile(roots: list[Path] | None = None) -> Path:
    """Detect the default Firefox profile directory from installs/profiles.ini."""
    roots = firefox_roots() if roots is None else [Path(r) for r in roots]
    for root in roots:
        found = _from_installs_ini(root)
        if found is not None:
            return found
    for root in roots:
        found = _from_profiles_ini(root)
        if found is not None:
            return found
    searched = ", ".join(str(r) for r in roots) or "(no Firefox profile roots found)"
    raise RuntimeError(
        f"could not find a default Firefox profile (searched: {searched}). "
        "Pass --firefox-profile /path/to/profile explicitly."
    )


def running_firefox_pid(profile: Path) -> int | None:
    """Return the PID locking this profile, if a live Firefox owns it."""
    profile = Path(profile)
    lock = profile / "lock"
    pid: int | None = None
    try:
        target = os.readlink(lock)
    except OSError:
        target = ""
    match = re.search(r"\+(\d+)$", target)
    if match:
        pid = int(match.group(1))
    elif (profile / ".parentlock").exists():
        # A parent lock without a readable lock symlink still means Firefox owns it.
        return -1
    if pid is not None and Path(f"/proc/{pid}").exists():
        return pid
    return None


def _pref_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def install_extension(
    profile: Path | str,
    base_dir: Path | str | None = None,
    *,
    add_prefs: bool = True,
) -> dict[str, Any]:
    """Copy the XPI into the profile and add the required prefs to user.js."""
    profile = Path(profile).expanduser().resolve()
    if not profile.is_dir():
        raise FileNotFoundError(f"Firefox profile directory does not exist: {profile}")
    built = build_xpi(base_dir)
    ext_dir = profile / "extensions"
    ext_dir.mkdir(parents=True, exist_ok=True)
    destination = ext_dir / XPI_NAME
    tmp = ext_dir / (XPI_NAME + ".tmp")
    shutil.copy2(built, tmp)
    tmp.replace(destination)

    user_js = profile / "user.js"
    original = user_js.read_text(encoding="utf-8") if user_js.exists() else ""
    additions: list[str] = []
    if add_prefs:
        for name, wanted in REQUIRED_PREFS:
            pattern = re.compile(
                r"user_pref\(\s*[\"']" + re.escape(name) + r"[\"']\s*,\s*([^)]*?)\s*\)\s*;"
            )
            matches = pattern.findall(original)
            if matches and _pref_value(matches[-1]) == wanted:
                continue
            additions.append(f'user_pref("{name}", {wanted});')

    backup: str | None = None
    if additions:
        if user_js.exists():
            backup_path = user_js.with_name(f"user.js.bak.{datetime.now():%Y%m%d_%H%M%S}")
            shutil.copy2(user_js, backup_path)
            backup = str(backup_path)
        prefix = original
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        if prefix and not prefix.endswith("\n\n"):
            prefix += "\n"
        block = (
            f"{MARKER} (local, unsigned) for extension target mode.\n"
            f"// Remove this block and extensions/{XPI_NAME} to revert.\n"
            + "\n".join(additions)
            + "\n"
        )
        user_js.write_text(prefix + block, encoding="utf-8")

    return {
        "profile": str(profile),
        "built_xpi": str(built),
        "installed_xpi": str(destination),
        "user_js": str(user_js),
        "prefs_added": additions,
        "user_js_backup": backup,
        "running_pid": running_firefox_pid(profile),
    }
