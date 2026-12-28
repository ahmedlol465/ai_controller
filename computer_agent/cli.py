"""Command line interface for the Autonomous Computer Agent."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .ai.deepseek_browser import DeepSeekBrowser, DeepSeekHumanActionNeeded
from .ai.real_browser_brain import create_brain, uses_real_browser
from .automation.browser_launcher import wayland_environment
from .automation.desktop_target import DesktopTarget
from .automation.extension_target import ExtensionTarget
from .automation.target_browser import BrowserTarget
from .config import Config
from .core.logging_setup import setup_logging
from .core.orchestrator import Orchestrator, RunOutcome
from .safety.approval import ApprovalManager

BANNER = "========================================\n       AUTONOMOUS COMPUTER AGENT\n========================================"

EXIT_CODES = {"completed": 0, "error": 1, "rejected": 2, "cancelled": 130, "limit": 3}


# ---------------------------------------------------------------------------
# Runtime: owns the two browsers and the Playwright driver
# ---------------------------------------------------------------------------


class AgentRuntime:
    def __init__(self, cfg: Config, *, notify: Any = print):
        self.cfg = cfg
        self.notify = notify
        self.pw: Any = None
        self.target: Any = None
        self.brain: DeepSeekBrowser | None = None

    async def start(self, *, include_target: bool = True) -> None:
        if self.pw is None:
            from playwright.async_api import async_playwright

            self.pw = await async_playwright().start()
        if include_target and self.target is None:
            if self.cfg.target_mode == "desktop":
                if sys.platform == "win32":
                    from .automation.windows_desktop import WindowsDesktopTarget

                    self.notify("[INFO] Starting desktop target (real Windows mouse/keyboard + labelled full-screen capture)...")
                    self.target = WindowsDesktopTarget(self.cfg)
                else:
                    self.notify("[INFO] Starting desktop target (Sway window capture)...")
                    window_id = os.environ.get("CUA_DESKTOP_WINDOW_ID")
                    self.target = DesktopTarget(self.cfg, window_id=int(window_id) if window_id else None)
                await self.target.start(self.pw)
            elif self.cfg.target_mode == "extension":
                self.notify("[INFO] Starting extension target (your normal Firefox session)...")
                self.target = ExtensionTarget(self.cfg, notify=self.notify)
                await self.target.start()
            else:
                self.notify(
                    "[INFO] Starting target browser "
                    f"(browser mode, profile: {self.cfg.target_profile.name})..."
                )
                self.target = BrowserTarget(self.cfg)
                await self.target.start(self.pw)
        if self.brain is None:
            if uses_real_browser(self.cfg):
                self.notify(
                    "[INFO] Opening DeepSeek in a real browser window; the agent navigates it "
                    "with the real mouse and keyboard and reads the page without automation clicks."
                )
            else:
                self.notify(
                    "[INFO] Opening DeepSeek in its own browser window "
                    f"(profile: {self.cfg.deepseek_profile.name}). Sign in / solve any verification manually if asked."
                )
            self.brain = create_brain(self.cfg, notify=self.notify, target=self.target)
            if self.brain is None:  # pragma: no cover - defensive fallback
                self.brain = DeepSeekBrowser(self.cfg, notify=self.notify)
        await self.brain.start(self.pw)

    def on_task_finished(self) -> None:
        """Bring the agent's own terminal window back after a desktop task."""
        if self.target is not None and hasattr(self.target, "restore_host_windows"):
            try:
                self.target.restore_host_windows()
            except Exception:  # noqa: BLE001
                pass

    async def close(self) -> None:
        if self.brain is not None:
            await self.brain.close()
            self.brain = None
        if self.target is not None:
            await self.target.close()
            self.target = None
        if self.pw is not None:
            try:
                await self.pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self.pw = None


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


async def cmd_setup(cfg: Config) -> int:
    """One-time manual sign-in / verification for the DeepSeek profile."""
    print(BANNER)
    if uses_real_browser(cfg):
        if getattr(cfg, "deepseek_use_real_profile", True):
            print(f"\n[SETUP] Opening DeepSeek in your real browser ({cfg.deepseek_browser}) with your normal logins (copied profile).")
            print("[SETUP] Close all normal Chrome/Edge/Brave windows first; the agent copies your cookies/logins into its own profile.")
        else:
            print(f"\n[SETUP] Opening DeepSeek in your real browser ({cfg.deepseek_browser}) with a clean agent profile.")
        print("[SETUP] To use a different DeepSeek account, run `--reset-account` first, then `--setup` again.")
    else:
        print("\n[SETUP] Opening DeepSeek in a dedicated browser window (profile: profiles/deepseek).")
        print("[SETUP] To use a different DeepSeek account, run `--reset-account` first, then `--setup` again.")
    print("[SETUP] If DeepSeek asks you to sign in or complete a human-verification check, do it manually in that window.")
    print("[SETUP] The agent never asks for your credentials and never bypasses verification. Your session is stored only in the local profile.\n")
    runtime = AgentRuntime(cfg)
    try:
        # Setup only needs the DeepSeek browser; the target (browser/extension) is
        # irrelevant for signing in and may require extra manual steps.
        await runtime.start(include_target=False)
        print("\n[SETUP] DeepSeek chat is ready and responded. The session will be reused automatically.")
        return 0
    except DeepSeekHumanActionNeeded as exc:
        print(f"\n[SETUP] Not finished: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"\n[SETUP] Failed: {type(exc).__name__}: {exc}")
        return 1
    finally:
        print("[SETUP] Closing the setup session (the browser profile is kept).")
        await runtime.close()


async def cmd_probe_deepseek(cfg: Config) -> int:
    """Live diagnostic: what does the DeepSeek page look like right now?"""
    from playwright.async_api import async_playwright

    brain = create_brain(cfg, notify=print)
    pw = await async_playwright().start()
    try:
        await brain._launch(pw)  # noqa: SLF001
        await brain._goto_home()  # noqa: SLF001
        await asyncio.sleep(4.0)
        data = await brain.probe()
        print(json.dumps(data, indent=2, ensure_ascii=False)[:6000])
        shot = cfg.logs_dir / "probe_deepseek.png"
        try:
            await brain._page().screenshot(path=str(shot))  # noqa: SLF001
            print(f"\nScreenshot saved to {shot}")
        except Exception as exc:  # noqa: BLE001
            print(f"(screenshot failed: {exc})")
        return 0 if data.get("state") == "ready" else 4
    finally:
        await brain.close()
        await pw.stop()


def _stop_deepseek_profile_browsers(cfg: Config) -> int:
    """Stop agent-owned browsers started with a DeepSeek profile directory.

    Only processes whose command line points at ``profiles\\...deepseek...`` are touched,
    so personal browser windows (Brave/Chrome/Edge) are never closed.
    """
    base = str(cfg.profiles_dir).replace("'", "''")
    script = (
        "$procs = Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^(firefox|chrome|msedge|brave)\\.exe$' "
        f"-and $_.CommandLine -and $_.CommandLine -like '*{base}*deepseek*' }}; "
        "$n = @($procs).Count; "
        "foreach ($p in $procs) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }; "
        "Write-Output $n"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        toks = [t for t in (res.stdout or "").split() if t.strip().isdigit()]
        return int(toks[-1]) if toks else 0
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] Could not check for running agent browsers: {exc}")
        return 0


async def cmd_reset_account(cfg: Config) -> int:
    """Archive the saved DeepSeek browser profile(s) so the next sign-in starts clean."""
    print(BANNER)
    print("\n[RESET] Switching DeepSeek account: closing agent browsers that use the saved DeepSeek profiles...")
    stopped = _stop_deepseek_profile_browsers(cfg)
    if stopped:
        print(f"[RESET] Closed {stopped} agent browser process(es).")
    time.sleep(1.0)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    targets: list[Path] = []
    if cfg.deepseek_profile.exists():
        targets.append(cfg.deepseek_profile)
    if cfg.profiles_dir.exists():
        for d in sorted(cfg.profiles_dir.iterdir()):
            if d.is_dir() and d.name.startswith("deepseek-") and ".backup-" not in d.name and d not in targets:
                targets.append(d)
    if not targets:
        print("[RESET] No saved DeepSeek browser profiles were found. The next run will ask you to sign in.")
        return 0
    failed = False
    for src in targets:
        dest = src.with_name(f"{src.name}.backup-{stamp}")
        try:
            src.rename(dest)
            print(f"[OK] Archived {src} -> {dest}")
        except OSError as exc:
            failed = True
            print(f"[!!] Could not move {src}: {exc}")
            print("     Close the browser window that uses it (or exit any running AI Controller) and run --reset-account again.")
    if failed:
        return 1
    print("\n[RESET] Done. Old sessions/cookies are only in the backups (safe to delete later).")
    if uses_real_browser(cfg) and getattr(cfg, "deepseek_use_real_profile", True):
        print("[RESET] Note: the default real-browser mode copies your normal Chrome profile again on the next run;")
        print("        sign out of DeepSeek in Chrome first, or set CUA_DEEPSEEK_REAL_PROFILE=0 for a clean profile.")
    print("[RESET] Next: run `--setup` (with `--target desktop` if you use desktop mode) and sign in manually")
    print("        with the DeepSeek account you want to use. The agent never asks for your password.")
    return 0


def run_doctor(cfg: Config) -> int:
    """Offline environment diagnostics (no browser launched)."""
    print(BANNER)
    print("\nEnvironment diagnostics\n")
    ok = True

    def line(label: str, value: str, good: bool | None = None) -> None:
        nonlocal ok
        mark = "" if good is None else ("  [OK]" if good else "  [!!]")
        if good is False:
            ok = False
        print(f"  {label:<26} {value}{mark}")

    line("OS", f"{platform.system()} {platform.release()}")
    try:
        pretty = Path("/etc/os-release").read_text(encoding="utf-8")
        name = next((l.split("=", 1)[1].strip('"') for l in pretty.splitlines() if l.startswith("PRETTY_NAME=")), "")
        line("Distribution", name)
    except OSError:
        pass
    is_windows = sys.platform == "win32"
    if is_windows:
        try:
            from .automation.windows_desktop import _screen_size

            w, h = _screen_size()
            line("Desktop target", f"Windows real mouse/keyboard + labelled full-screen ({w}x{h})", True)
        except Exception as exc:  # noqa: BLE001
            line("Desktop target", f"unavailable ({exc})", False)
    else:
        line("Session type", os.environ.get("XDG_SESSION_TYPE", "?"))
        line("WAYLAND_DISPLAY", os.environ.get("WAYLAND_DISPLAY", "(unset)"), bool(os.environ.get("WAYLAND_DISPLAY")))
        line("SWAYSOCK", os.environ.get("SWAYSOCK", "(unset)"), bool(os.environ.get("SWAYSOCK")))
        line("X11 DISPLAY", os.environ.get("DISPLAY", "(none - Firefox will use native Wayland)"), None)
        if shutil.which("swaymsg"):
            import subprocess

            try:
                out = subprocess.run(["swaymsg", "-t", "get_version"], capture_output=True, text=True, timeout=5).stdout
                ver = json.loads(out).get("human_readable", "?")
                line("Sway", ver, True)
            except Exception as exc:  # noqa: BLE001
                line("Sway", f"swaymsg failed: {exc}", False)
        else:
            line("Sway", "swaymsg not found", False)

        for tool in ("grim", "swaymsg", "wl-copy", "firefox", "ydotool", "wtype"):
            line(f"tool: {tool}", shutil.which(tool) or "not installed", bool(shutil.which(tool)) if tool in ("grim", "swaymsg") else None)

    try:
        import playwright
        from playwright.async_api import async_playwright  # noqa: F401

        line("python: playwright", getattr(playwright, "__version__", "installed"), True)
    except Exception as exc:  # noqa: BLE001
        line("python: playwright", f"missing ({exc})", False)
    try:
        import pydantic

        line("python: pydantic", pydantic.VERSION, True)
    except Exception as exc:  # noqa: BLE001
        line("python: pydantic", f"missing ({exc})", False)

    # Playwright Firefox binary (resolved without starting a driver where possible)
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            exe = Path(p.firefox.executable_path)
            line("Playwright Firefox", f"{exe} ({'present' if exe.exists() else 'missing'})", exe.exists())
    except Exception as exc:  # noqa: BLE001
        line("Playwright Firefox", f"not installed ({type(exc).__name__}); run: playwright install firefox", False)

    # uinput / desktop input capability (Linux/Sway only; Windows uses SendInput in the desktop target)
    if not is_windows:
        uinput = Path("/dev/uinput")
        can_uinput = uinput.exists() and os.access(uinput, os.W_OK)
        line("OS input injection", "available (/dev/uinput writable)" if can_uinput else "unavailable (browser target mode handles input inside the browser)", None)

    if is_windows:
        from .ai.real_browser_brain import find_browser, profile_imported, resolve_profile_dir

        choice = (cfg.deepseek_browser or "auto").strip().lower()
        found = None
        if choice not in ("playwright", "firefox", "off", "0", "false"):
            found = find_browser(choice)
        if found:
            exe, name = found
            prof, copies_normal = resolve_profile_dir(cfg, name)
            if profile_imported(prof):
                state = "copied from your normal profile; sign-in checked live by --setup"
            elif copies_normal:
                state = "will copy your normal profile on next run"
            else:
                state = "initialized; sign-in checked live by --setup" if prof.exists() and any(prof.iterdir()) else "clean - sign-in needed"
            line("DeepSeek brain", f"real {name.capitalize()} browser + real mouse/keyboard", True)
            line("DeepSeek profile", f"{prof} ({state})")
        else:
            line(
                "DeepSeek brain",
                "Playwright Firefox (CUA_DEEPSEEK_BROWSER=playwright or no installed Chrome/Edge/Brave found)",
            )
            ds_profile = cfg.deepseek_profile
            if ds_profile.exists() and any(ds_profile.iterdir()):
                line("DeepSeek profile", f"{ds_profile} (initialized; sign-in state checked live by --setup)", True)
            else:
                line("DeepSeek profile", f"{ds_profile} (not initialized yet - run --setup once)", None)
    else:
        ds_profile = cfg.deepseek_profile
        if ds_profile.exists() and any(ds_profile.iterdir()):
            line("DeepSeek profile", f"{ds_profile} (initialized; sign-in state checked live by --setup)", True)
        else:
            line("DeepSeek profile", f"{ds_profile} (not initialized yet - run --setup once)", None)

    print(f"\n  Configured target mode: {cfg.target_mode}   viewport: {cfg.target_viewport[0]}x{cfg.target_viewport[1]}")
    print(f"  DeepSeek URL: {cfg.deepseek_url}")
    if not is_windows:
        print(f"  Wayland env for Firefox: {wayland_environment().get('MOZ_ENABLE_WAYLAND', '(X11)')}")
    print("\nDiagnostics " + ("passed." if ok else "found problems (see [!!] above)."))
    return 0 if ok else 1


def _print_outcome(outcome: RunOutcome) -> None:
    labels = {
        "completed": "[DONE] Task completed",
        "error": "[ERROR] Task stopped",
        "rejected": "[STOPPED] User rejected the pending action",
        "cancelled": "[CANCELLED] Task cancelled",
        "limit": "[STOPPED] Safety limit reached",
    }
    print("")
    print("========================================")
    print(labels.get(outcome.status, outcome.status))
    print(outcome.message)
    if outcome.run_id:
        print(f"Steps: {outcome.steps}   Run log: {outcome.log_path}")
    print("========================================")


async def _run_task_with_signal_handling(orch: Orchestrator, task: str) -> RunOutcome:
    loop = asyncio.get_running_loop()
    installed = False
    try:
        loop.add_signal_handler(signal.SIGINT, orch.cancel)
        installed = True
    except (NotImplementedError, RuntimeError):  # pragma: no cover
        pass
    try:
        return await orch.run(task)
    finally:
        if installed:
            try:
                loop.remove_signal_handler(signal.SIGINT)
            except Exception:  # noqa: BLE001
                pass


async def cmd_interactive(cfg: Config, *, first_task: str | None = None, approve_all: bool | None = None) -> int:
    print(BANNER)
    print("\nStatus: Ready")
    runtime = AgentRuntime(cfg)
    last_status = "Ready"
    single_run = first_task is not None
    try:
        while True:
            if first_task is not None:
                task = first_task
                first_task = None
            else:
                if last_status == "Ready":
                    print("\nWhat would you like me to do?\n")
                else:
                    print("\nWhat would you like me to do next? (type 'exit' to quit)\n")
                try:
                    task = await asyncio.to_thread(input, "> ")
                except (EOFError, KeyboardInterrupt):
                    print("")
                    break
                task = task.strip()
                if not task:
                    continue
                if task.lower() in ("exit", "quit", "q"):
                    break
                if task.lower() in ("help", "?"):
                    print("Enter a natural-language task. Commands: exit, quit, doctor, probe")
                    continue
                if task.lower() == "doctor":
                    run_doctor(cfg)
                    continue
                if task.lower() == "probe":
                    await cmd_probe_deepseek(cfg)
                    continue

            try:
                await runtime.start()
            except DeepSeekHumanActionNeeded as exc:
                print(f"\n[ACTION NEEDED] {exc}")
                last_status = "Not connected"
                if single_run or not sys.stdin.isatty():
                    return 1
                continue
            except Exception as exc:  # noqa: BLE001
                print(f"\n[ERROR] Could not start the agent environment: {type(exc).__name__}: {exc}")
                logging.getLogger(__name__).exception("runtime start failed")
                last_status = "Not connected"
                if single_run or not sys.stdin.isatty():
                    return 1
                continue

            orch = Orchestrator(cfg, brain=runtime.brain, target=runtime.target, approval=ApprovalManager(auto=approve_all))
            outcome = await _run_task_with_signal_handling(orch, task)
            _print_outcome(outcome)
            runtime.on_task_finished()
            last_status = "Idle"
            if single_run or not sys.stdin.isatty():
                return EXIT_CODES.get(outcome.status, 1)
    finally:
        await runtime.close()
    return 0


# ---------------------------------------------------------------------------
# Extension installer (normal Firefox profile)
# ---------------------------------------------------------------------------


def cmd_install_extension(cfg: Config, profile_arg: str | None = None) -> int:
    from .automation.extension_install import find_default_profile, install_extension

    try:
        profile = Path(profile_arg).expanduser() if profile_arg else find_default_profile()
        result = install_extension(profile, cfg.base_dir)
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] Could not install the Firefox extension: {exc}")
        return 1

    print(f"[OK] Built extension: {result['built_xpi']}")
    print(f"[OK] Installed into profile: {result['profile']}")
    print(f"     {result['installed_xpi']}")
    if result["prefs_added"]:
        print(f"[OK] Added prefs to {result['user_js']} (backup: {result['user_js_backup']})")
        for line in result["prefs_added"]:
            print(f"     {line}")
    else:
        print("[OK] Required Firefox prefs were already present in user.js")
    pid = result["running_pid"]
    if pid:
        which = f"PID {pid}" if pid > 0 else "an existing process"
        print(
            f"[ACTION NEEDED] Firefox is currently running with this profile ({which}). "
            "Restart Firefox normally (do not force-kill) so it loads the extension; "
            "your tabs are restored automatically."
        )
    else:
        print("[INFO] Start Firefox (or restart it if it was open) to load the extension.")
    print("[INFO] Then run: ./run.sh --target extension --task \"...\"")
    print(
        "[NOTE] The extension is unsigned, so the installer adds xpinstall.signatures.required=false "
        "and sideload-scan prefs to user.js. This is needed for a permanent local install; remove the "
        f"marked block in user.js and extensions/{Path(result['installed_xpi']).name} to revert."
    )
    return 0


# ---------------------------------------------------------------------------
# Argument parsing / entry point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="computer_agent",
        description="Autonomous visual computer-use agent driven by DeepSeek's web chat UI (no AI API).",
    )
    p.add_argument("--task", "-t", help="run a single task non-interactively and exit")
    p.add_argument("--setup", action="store_true", help="open the DeepSeek browser for one-time manual sign-in / verification")
    p.add_argument(
        "--reset-account", "--switch-account",
        dest="reset_account", action="store_true",
        help="archive the saved DeepSeek browser profile(s) so you can sign in with a different DeepSeek account, then exit",
    )
    p.add_argument("--gui", action="store_true", help="open the desktop app window instead of the terminal prompt")
    p.add_argument("--doctor", action="store_true", help="print environment diagnostics and exit")
    p.add_argument("--probe-deepseek", action="store_true", help="show what the DeepSeek page currently looks like (live diagnostic)")
    p.add_argument(
        "--install-extension",
        action="store_true",
        help="install the Computer Agent Bridge extension into your normal Firefox profile and exit",
    )
    p.add_argument(
        "--firefox-profile",
        metavar="PATH",
        help="Firefox profile directory for --install-extension (default: auto-detected default profile)",
    )
    p.add_argument(
        "--target",
        choices=["browser", "extension", "desktop"],
        help="target environment: browser (default), extension (your normal Firefox), desktop",
    )
    p.add_argument("--headless", action="store_true", help="run browsers headless (automated tests only; cannot sign in)")
    p.add_argument("--max-actions", type=int, help="maximum number of actions per task")
    p.add_argument("--max-duration", type=float, help="maximum task duration in seconds")
    p.add_argument("--capture-delay", type=float, help=argparse.SUPPRESS)
    p.add_argument("--version", action="version", version=f"computer_agent {__version__}")
    return p


async def amain(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = Config()
    if args.target:
        cfg.target_mode = args.target
    if args.headless:
        cfg.headless = True
    if args.max_actions:
        cfg.max_actions = args.max_actions
    if args.max_duration:
        cfg.max_duration_s = args.max_duration
    cfg.ensure_dirs()
    setup_logging(cfg)

    if args.gui:
        from .gui import main as gui_main

        return await asyncio.to_thread(gui_main, cfg)
    if args.doctor:
        # Sync Playwright API cannot run inside the asyncio loop; use a worker thread.
        return await asyncio.to_thread(run_doctor, cfg)
    if args.install_extension:
        return cmd_install_extension(cfg, args.firefox_profile)
    if args.reset_account:
        return await cmd_reset_account(cfg)
    if args.setup:
        return await cmd_setup(cfg)
    if args.probe_deepseek:
        return await cmd_probe_deepseek(cfg)
    return await cmd_interactive(cfg, first_task=args.task)


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(amain(argv))
    except KeyboardInterrupt:
        print("\n[INFO] Interrupted.")
        return 130
