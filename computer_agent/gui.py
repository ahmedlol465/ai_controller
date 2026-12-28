"""Desktop window for the Autonomous Computer Agent (Tkinter, no extra dependencies).

Run with ``python -m computer_agent.gui`` or ``run.ps1 --gui`` (or double-click
``AI Controller.vbs`` to start it without a console window).

The window wraps the same :class:`AgentRuntime` and :class:`Orchestrator` as the
terminal version: one long-lived agent environment (real Chrome for DeepSeek, plus
the desktop or browser target), a task box, live log output, and Approve/Reject
dialogs for sensitive actions.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import sys
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
from typing import Any, Callable

from . import __version__
from .ai.deepseek_browser import DeepSeekHumanActionNeeded
from .cli import AgentRuntime
from .config import Config
from .core.logging_setup import setup_logging
from .core.orchestrator import Orchestrator, RunOutcome
from .safety.approval import ApprovalManager

OUTCOME_LABELS = {
    "completed": "DONE - Task completed",
    "error": "ERROR - Task stopped",
    "rejected": "STOPPED - You rejected the pending action",
    "cancelled": "CANCELLED - Task cancelled",
    "limit": "STOPPED - Safety limit reached",
}

MODE_LABELS = {
    "Desktop (real mouse and keyboard)": "desktop",
    "Browser (agent Firefox window)": "browser",
}


# ---------------------------------------------------------------------------
# Logging bridge: send Python log records to the GUI queue
# ---------------------------------------------------------------------------


class _QueueLogHandler(logging.Handler):
    def __init__(self, sink: Callable[[str], None]) -> None:
        super().__init__()
        self._sink = sink
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._sink(self.format(record))
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Background agent thread: owns the asyncio loop, runtime and orchestrator
# ---------------------------------------------------------------------------


class AgentWorker(threading.Thread):
    def __init__(self, cfg: Config, log_sink: Callable[[str], None], ui_call: Callable[[Callable[[], None]], None]) -> None:
        super().__init__(daemon=True, name="agent-worker")
        self.cfg = cfg
        self._log_sink = log_sink
        self._ui_call = ui_call
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cmd_queue: asyncio.Queue | None = None
        self._runtime: AgentRuntime | None = None
        self._orch: Orchestrator | None = None

    # -- thread entry -------------------------------------------------------
    def run(self) -> None:
        asyncio.run(self._main())

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._cmd_queue = asyncio.Queue()
        self._runtime = AgentRuntime(self.cfg, notify=self._log_sink)
        while True:
            kind, payload = await self._cmd_queue.get()
            if kind == "shutdown":
                await self._shutdown()
                return
            if kind == "setup":
                await self._do_setup()
            elif kind == "task":
                await self._do_task(payload)

    # -- commands from the GUI thread --------------------------------------
    def submit(self, kind: str, payload: Any = None) -> None:
        if self._loop is None or self._cmd_queue is None:
            return
        self._loop.call_soon_threadsafe(self._cmd_queue.put_nowait, (kind, payload))

    def cancel(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._cancel_now)

    def _cancel_now(self) -> None:
        if self._orch is not None:
            self._orch.cancel()

    # -- worker helpers -----------------------------------------------------
    def _ask_approval(self, _prompt: str) -> str:
        """Block the worker until the user clicks Approve or Reject in the dialog."""
        event = threading.Event()
        result: dict[str, str] = {}

        def show() -> None:
            approved = messagebox.askyesno(
                "Approve action",
                "Approve the pending action described in the log?\n\n"
                "Yes = run it, No = reject it.",
                icon="warning",
            )
            result["answer"] = "1" if approved else "2"
            event.set()

        self._ui_call(show)
        event.wait()
        return result.get("answer", "2")

    async def _shutdown(self) -> None:
        if self._runtime is not None:
            try:
                await self._runtime.close()
            except Exception as exc:  # noqa: BLE001
                self._log_sink(f"[WARN] Error while closing: {exc}")

    async def _do_setup(self) -> None:
        assert self._runtime is not None
        self._log_sink("[SETUP] Opening DeepSeek in Chrome. Sign in or finish verification in that window if asked.")
        try:
            await self._runtime.start(include_target=False)
            self._log_sink("[SETUP] DeepSeek chat is ready. The session is saved and reused.")
        except DeepSeekHumanActionNeeded as exc:
            self._log_sink(f"[ACTION NEEDED] {exc}")
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).exception("setup failed")
            self._log_sink(f"[ERROR] Setup failed: {type(exc).__name__}: {exc}")
        finally:
            self._log_sink("__IDLE__")

    async def _do_task(self, task: str) -> None:
        assert self._runtime is not None
        try:
            await self._runtime.start()
        except DeepSeekHumanActionNeeded as exc:
            self._log_sink(f"[ACTION NEEDED] {exc}")
            self._log_sink("__IDLE__")
            return
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).exception("runtime start failed")
            self._log_sink(f"[ERROR] Could not start the agent environment: {type(exc).__name__}: {exc}")
            self._log_sink("__IDLE__")
            return
        approval = ApprovalManager(ask=self._ask_approval, print_fn=self._log_sink)
        orch = Orchestrator(self.cfg, brain=self._runtime.brain, target=self._runtime.target, approval=approval)
        self._orch = orch
        self._log_sink(f"[TASK] {task}")
        try:
            outcome: RunOutcome = await orch.run(task)
            self._print_outcome(outcome)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).exception("task failed")
            self._log_sink(f"[ERROR] Task failed: {type(exc).__name__}: {exc}")
        finally:
            self._orch = None
            self._runtime.on_task_finished()
            self._log_sink("__IDLE__")

    def _print_outcome(self, outcome: RunOutcome) -> None:
        self._log_sink("")
        self._log_sink("=" * 52)
        self._log_sink(OUTCOME_LABELS.get(outcome.status, outcome.status))
        self._log_sink(outcome.message)
        if outcome.run_id:
            self._log_sink(f"Steps: {outcome.steps}   Run log: {outcome.log_path}")
        self._log_sink("=" * 52)


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------


class AgentApp:
    def __init__(self, root: tk.Tk, cfg: Config) -> None:
        self.root = root
        self.cfg = cfg
        self._ui_calls: queue.Queue[Callable[[], None]] = queue.Queue()
        self._logs: queue.Queue[str] = queue.Queue()
        self._worker: AgentWorker | None = None
        self._busy = False

        root.title(f"AI Controller {__version__}")
        root.geometry("920x640")
        root.minsize(720, 480)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_ui()
        self._install_log_handler()
        self._log(f"AI Controller {__version__} ready. Type a task and press Run.")

        self._worker = AgentWorker(cfg, self._log, self._post_ui)
        self._worker.start()

        self._pump_after: str | None = self.root.after(60, self._pump)

    # -- layout -------------------------------------------------------------
    def _build_ui(self) -> None:
        top = ttk.Frame(self.root, padding=(10, 8))
        top.pack(fill="x")

        ttk.Label(top, text="Mode:").pack(side="left")
        default_label = next(
            (label for label, mode in MODE_LABELS.items() if mode == self.cfg.target_mode),
            next(iter(MODE_LABELS)),
        )
        self.mode_var = tk.StringVar(value=default_label)
        mode_box = ttk.Combobox(top, textvariable=self.mode_var, state="readonly", width=32, values=list(MODE_LABELS))
        mode_box.pack(side="left", padx=(6, 12))
        mode_box.bind("<<ComboboxSelected>>", self._on_mode)

        self.setup_btn = ttk.Button(top, text="Setup / Sign in", command=self._on_setup)
        self.setup_btn.pack(side="left")
        self.stop_btn = ttk.Button(top, text="Stop task", command=self._on_stop, state="disabled")
        self.stop_btn.pack(side="left", padx=(6, 0))
        ttk.Button(top, text="Clear log", command=self._clear_log).pack(side="right")

        body = ttk.Frame(self.root, padding=(10, 0))
        body.pack(fill="both", expand=True)
        self.log_box = scrolledtext.ScrolledText(body, wrap="word", state="disabled", font=("Consolas", 10))
        self.log_box.pack(fill="both", expand=True)

        bottom = ttk.Frame(self.root, padding=(10, 8))
        bottom.pack(fill="x")
        ttk.Label(bottom, text="Task:").pack(side="left")
        self.task_var = tk.StringVar()
        self.task_entry = ttk.Entry(bottom, textvariable=self.task_var)
        self.task_entry.pack(side="left", fill="x", expand=True, padx=(6, 8))
        self.task_entry.bind("<Return>", lambda _e: self._on_run())
        self.run_btn = ttk.Button(bottom, text="Run", command=self._on_run)
        self.run_btn.pack(side="left")

        self.status_var = tk.StringVar(value="Idle")
        ttk.Label(self.root, textvariable=self.status_var, padding=(10, 0, 10, 8)).pack(fill="x")

    def _install_log_handler(self) -> None:
        handler = _QueueLogHandler(self._log)
        handler.setLevel(logging.INFO)
        root_logger = logging.getLogger("computer_agent")
        root_logger.addHandler(handler)

    # -- thread-safe helpers ------------------------------------------------
    def _log(self, message: str) -> None:
        self._logs.put(str(message))

    def _post_ui(self, fn: Callable[[], None]) -> None:
        self._ui_calls.put(fn)

    def _append_log(self, message: str) -> None:
        if message == "__IDLE__":
            self._set_busy(False)
            return
        self.log_box.configure(state="normal")
        self.log_box.insert("end", message + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _pump(self) -> None:
        while True:
            try:
                fn = self._ui_calls.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
        while True:
            try:
                line = self._logs.get_nowait()
            except queue.Empty:
                break
            self._append_log(line)
        self._pump_after = self.root.after(60, self._pump)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.run_btn.configure(state="disabled" if busy else "normal")
        self.setup_btn.configure(state="disabled" if busy else "normal")
        self.stop_btn.configure(state="normal" if busy else "disabled")
        self.status_var.set("Working..." if busy else "Idle")

    # -- actions ------------------------------------------------------------
    def _on_mode(self, _event: Any = None) -> None:
        mode = MODE_LABELS.get(self.mode_var.get(), "desktop")
        self.cfg.target_mode = mode
        self._log(f"[INFO] Target mode set to: {mode}")

    def _on_setup(self) -> None:
        if self._busy or self._worker is None:
            return
        self._set_busy(True)
        self.status_var.set("Opening DeepSeek...")
        self._worker.submit("setup")

    def _on_run(self) -> None:
        task = self.task_var.get().strip()
        if not task or self._busy or self._worker is None:
            return
        self.task_var.set("")
        self._set_busy(True)
        self._worker.submit("task", task)

    def _on_stop(self) -> None:
        if self._worker is not None:
            self._log("[INFO] Stopping task...")
            self._worker.cancel()

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _on_close(self) -> None:
        if self._worker is not None:
            self._worker.submit("shutdown")
        self._wait_close(0)

    def _wait_close(self, tries: int) -> None:
        if self._worker is not None and self._worker.is_alive() and tries < 80:
            self.root.after(100, lambda: self._wait_close(tries + 1))
            return
        if self._pump_after is not None:
            try:
                self.root.after_cancel(self._pump_after)
            except Exception:  # noqa: BLE001
                pass
        self.root.destroy()


def main(cfg: Config | None = None) -> int:
    cfg = cfg or Config()
    if sys.platform == "win32" and cfg.target_mode == "browser":
        # Desktop mode is the useful default for the Windows app.
        cfg.target_mode = "desktop"
    cfg.ensure_dirs()
    setup_logging(cfg)
    root = tk.Tk()
    try:
        root.tk.call("tk", "scaling", 1.25)
    except Exception:  # noqa: BLE001
        pass
    AgentApp(root, cfg)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
