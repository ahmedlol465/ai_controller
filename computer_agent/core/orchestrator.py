"""Autonomous execution loop.

observe -> ask DeepSeek (web UI) -> parse+validate JSON -> safety gate -> execute
-> observe again -> describe result -> repeat until done / error / limit / cancel.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..ai.deepseek_browser import DeepSeekHumanActionNeeded
from ..ai.prompt_builder import build_repair_prompt, build_turn_prompt
from ..ai.response_parser import parse_response
from ..automation.executor import ActionExecutor
from ..config import Config
from ..models.action import Action, ActionName
from ..models.task import ExecutionResult, Shot, StepRecord, TaskState
from ..safety.approval import ApprovalDecision, ApprovalManager
from ..safety.risk_guard import assess_action
from ..vision.image_processor import changed_pixel_ratio
from ..vision.screenshot import ScreenshotStore
from .exceptions import BrainUnavailable, TaskCancelled, TaskStopped

log = logging.getLogger(__name__)


@dataclass
class RunOutcome:
    status: str            # "completed" | "error" | "rejected" | "cancelled" | "limit"
    message: str
    steps: int = 0
    run_id: str | None = None
    log_path: Path | None = None
    history: list[StepRecord] = field(default_factory=list)


@dataclass
class _PendingApproval:
    reason: str
    summary: str
    shot_path: Path          # approval only covers the action on this exact screen


class Orchestrator:
    def __init__(
        self,
        cfg: Config,
        *,
        brain: Any,
        target: Any,
        approval: ApprovalManager | None = None,
        notify: Any = None,
        log_: logging.Logger | None = None,
        executor: ActionExecutor | None = None,
    ):
        self.cfg = cfg
        self.brain = brain
        self.target = target
        self.executor = executor or ActionExecutor(target, cfg)
        self.emit = notify or (lambda msg: print(msg, flush=True))
        self.log = log_ or log
        self.approval = approval or ApprovalManager(print_fn=self.emit)
        self._cancel = asyncio.Event()
        self.current_state: TaskState | None = None
        self._task_started_at = 0.0

    # ------------------------------------------------------------------ control
    def cancel(self) -> None:
        if not self._cancel.is_set():
            try:
                self.emit("[INFO] Cancellation requested - stopping at the next safe point...")
            except Exception:  # noqa: BLE001
                pass
        self._cancel.set()

    async def _capture_shot(self, store: ScreenshotStore, label: str) -> Shot:
        """Capture the target, with one safe recovery if its window/tab vanished."""
        try:
            return await store.capture(self.target, label=label)
        except Exception as exc:  # noqa: BLE001
            self.log.warning("Screenshot capture failed (%s); trying to recover the target", str(exc).splitlines()[0])
            self.emit("[WARN] Target capture failed; attempting to recover the target browser/window...")
            await self.target.ensure_started()
            await asyncio.sleep(0.3)
            return await store.capture(self.target, label=label)

    def _is_cancelled(self) -> bool:
        if self._cancel.is_set():
            return True
        try:
            sf = self.cfg.stop_file
            if sf.exists() and sf.stat().st_mtime >= self._task_started_at - 1.0:
                return True
        except OSError:
            pass
        return False

    def _check_cancel(self) -> None:
        if self._is_cancelled():
            raise TaskCancelled("cancelled by user")

    # ------------------------------------------------------------------ run
    async def run(self, task: str) -> RunOutcome:
        task = (task or "").strip()
        if not task:
            return RunOutcome("error", "No task was provided.")
        self._task_started_at = time.time()
        self._cancel.clear()
        run_id = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
        store = ScreenshotStore(self.cfg, run_id)
        events_path = self.cfg.logs_dir / f"{run_id}.jsonl"
        events_path.parent.mkdir(parents=True, exist_ok=True)
        state = TaskState(task=task, status="Task received.")
        self.current_state = state
        pending: _PendingApproval | None = None
        prev_sig: str | None = None

        def record(rec: StepRecord) -> None:
            state.history.append(rec)
            try:
                with events_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec.to_dict(), ensure_ascii=False, default=str) + "\n")
            except OSError as exc:  # pragma: no cover
                self.log.warning("could not write events log: %s", exc)

        def finish(status: str, message: str) -> RunOutcome:
            state.outcome = status
            self._write_summary(events_path, run_id, state, status, message)
            self.log.info("Task finished: %s - %s", status, message)
            return RunOutcome(status, message, steps=state.step, run_id=run_id, log_path=events_path, history=list(state.history))

        self.emit(f"[INFO] Task received: {task}")
        self.log.info("Run %s started. Task: %s", run_id, task)

        try:
            self._check_cancel()
            self.emit("[INFO] Capturing screenshot.")
            shot = await self._capture_shot(store, "initial")
            state.last_shot = shot
            self.log.info("Initial screenshot %s (%dx%d)", shot.path.name, shot.width, shot.height)

            while True:
                self._check_cancel()

                if state.step >= self.cfg.max_actions:
                    return finish("limit", f"Stopped: maximum action count reached ({self.cfg.max_actions}) without completing the task.")
                if state.elapsed() > self.cfg.max_duration_s:
                    return finish("limit", f"Stopped: maximum task duration reached ({self.cfg.max_duration_s:.0f}s) without completing the task.")

                # ---------------- decision phase ----------------
                state.step += 1
                info = await self._target_info()
                status_text = self._compose_status(state, info, pending)
                prompt = build_turn_prompt(
                    task=state.task,
                    status=status_text,
                    width=shot.width,
                    height=shot.height,
                    history_text=state.recent_history_text(),
                    url=info.get("url"),
                    title=info.get("title"),
                    desktop=getattr(self.target, "kind", "") == "desktop",
                )
                self.emit(f"[INFO] Step {state.step}: Sending screenshot to DeepSeek.")
                self.log.info("Step %d: sending prompt (%d chars) + screenshot %s", state.step, len(prompt), shot.path.name)
                try:
                    action = await self._decide(prompt, shot, state, record)
                except TaskCancelled:
                    raise
                except TaskStopped as exc:
                    return finish("error", str(exc))

                if action is None:
                    # Invalid AI response even after repair attempts.
                    state.consecutive_errors += 1
                    state.status = "The previous AI response was invalid and could not be repaired."
                    if state.consecutive_errors >= self.cfg.max_consecutive_errors:
                        return finish("error", f"Stopped: {state.consecutive_errors} consecutive invalid/failed steps. Last error: {state.last_result}")
                    continue

                self.emit("[INFO] Action validated: " + self._describe_action(action))

                # ---------------- terminal actions ----------------
                if action.action == ActionName.DONE:
                    rec = StepRecord(state.step, action, action.summary, "task reported complete")
                    record(rec)
                    self.emit(f"[INFO] DeepSeek reports the task is complete: {action.summary}")
                    return finish("completed", action.summary)

                if action.action == ActionName.ERROR:
                    rec = StepRecord(state.step, action, action.summary, f"AI reported error: {action.reason}")
                    record(rec)
                    self.emit(f"[ERROR] DeepSeek cannot continue: {action.reason}")
                    return finish("error", action.reason or action.summary)

                if action.action == ActionName.APPROVAL_REQUIRED:
                    reason = action.approval_reason or action.summary
                    self.emit("")
                    decision = await self.approval.request(reason=reason, summary=action.summary)
                    if decision == ApprovalDecision.REJECTED:
                        rec = StepRecord(state.step, action, action.summary, "user rejected the pending action", approval="rejected")
                        record(rec)
                        self.emit("[INFO] Rejected. The action was NOT executed and the task has been stopped.")
                        return finish("rejected", f"User rejected the pending action: {reason}")
                    pending = _PendingApproval(reason=reason, summary=action.summary, shot_path=shot.path)
                    rec = StepRecord(state.step, action, action.summary, "user approved the pending action", approval="granted")
                    record(rec)
                    state.last_action = action
                    state.last_result = f"User approved this pending action: {reason} (not executed yet). Perform it now."
                    state.status = state.last_result
                    state.consecutive_errors = 0
                    self.emit("[INFO] Approved. Asking DeepSeek to perform the approved action.")
                    continue

                # ---------------- safety gate for concrete actions ----------------
                approval_note = "not_required"
                self._check_cancel()
                if self.cfg.risk_guard_enabled and action.action in (ActionName.CLICK, ActionName.KEY):
                    probe = await self.executor.probe(action, shot)
                    assessment = assess_action(action, probe, enabled=True)
                    if assessment.requires_approval:
                        if pending is not None and pending.shot_path == shot.path:
                            approval_note = "granted"
                            self.emit("[INFO] Action is covered by the approval you just granted for the pending action.")
                            pending = None
                        else:
                            pending = None
                            self.emit("")
                            decision = await self.approval.request(
                                reason=assessment.reason or "This action may be sensitive.",
                                summary=f"{action.summary} ({self._describe_action(action)})",
                            )
                            if decision == ApprovalDecision.REJECTED:
                                rec = StepRecord(state.step, action, action.summary, "user rejected the action", approval="rejected")
                                record(rec)
                                self.emit("[INFO] Rejected. The action was NOT executed and the task has been stopped.")
                                return finish("rejected", f"User rejected the action: {assessment.reason}")
                            approval_note = "granted"
                if action.action != ActionName.APPROVAL_REQUIRED and pending is not None:
                    # The AI did something other than the pending approved action; the
                    # approval was for that specific pending action only.
                    pending = None

                # ---------------- execution phase ----------------
                self._check_cancel()
                self.emit(f"[INFO] Executing browser action: {self._describe_action(action)}")
                result = await self.executor.execute(action, shot)
                self.log.info("Step %d executed %s -> ok=%s detail=%s", state.step, action.action.value, result.ok, result.detail)

                if self.cfg.settle_ms > 0:
                    await asyncio.sleep(self.cfg.settle_ms / 1000.0)
                self.emit("[INFO] Capturing updated screenshot.")
                new_shot = await self._capture_shot(store, "after")
                try:
                    ratio = changed_pixel_ratio(shot.path, new_shot.path)
                except Exception as exc:  # noqa: BLE001
                    self.log.debug("screen diff failed: %s", exc)
                    ratio = None
                if ratio is not None:
                    result.changed_ratio = ratio
                    result.changed = ratio > 0.001

                info2 = await self._target_info()
                result.url = info2.get("url")
                result.title = info2.get("title")
                result_text = result.describe()
                state.last_result = result_text
                state.last_shot = new_shot

                if result.ok:
                    state.consecutive_errors = 0
                else:
                    state.consecutive_errors += 1

                # duplicate / no-progress detection
                sig = action.signature()
                repeats = state.repeat_counts.get(sig, 0) + 1
                state.repeat_counts[sig] = repeats
                warnings: list[str] = []
                if repeats >= 2 and sig == prev_sig and result.changed is False:
                    warnings.append(
                        f"You have executed this exact action {repeats} times and the screen did not visibly change. "
                        "Do not repeat it again: try a different approach (click a different element, scroll, check focus, or press Escape to close overlays)."
                    )
                prev_sig = sig
                if info2.get("dialog"):
                    warnings.append(f"A JavaScript dialog appeared and was dismissed: {info2['dialog']}")
                if info2.get("popup"):
                    warnings.append(f"A new tab/popup opened and is now the active page: {info2['popup']}")
                if info2.get("tabs", 1) and info2.get("tabs", 1) > 1:
                    warnings.append(f"{info2['tabs']} tabs are open; screenshots show only the active (most recently opened) tab.")

                rec = StepRecord(state.step, action, action.summary, result_text, approval=approval_note)
                record(rec)
                self.emit(f"[INFO] Result: {result_text}")

                state.status = result_text
                state.warnings = warnings
                if warnings:
                    for w in warnings:
                        self.emit(f"[WARN] {w}")

                if state.consecutive_errors >= self.cfg.max_consecutive_errors:
                    return finish("error", f"Stopped: {state.consecutive_errors} consecutive action failures. Last error: {result.error}")
                shot = new_shot

        except TaskCancelled:
            self.emit("[INFO] Task cancelled by user. The agent has stopped.")
            return finish("cancelled", "Task cancelled by the user.")
        except (DeepSeekHumanActionNeeded, BrainUnavailable, TaskStopped) as exc:
            return finish("error", str(exc))
        except asyncio.CancelledError:
            return finish("cancelled", "Task cancelled.")
        except Exception as exc:  # noqa: BLE001
            self.log.exception("Unexpected orchestrator failure")
            return finish("error", f"Unexpected agent error: {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ decision phase helpers
    async def _decide(self, prompt: str, shot: Shot, state: TaskState, record: Any) -> Action | None:
        """Send prompt(+screenshot) and validate. Returns None if unrecoverable parse failure."""
        raw = await self._send_with_recovery(prompt, shot.path)
        parsed = parse_response(raw, width=shot.width, height=shot.height, max_text_len=self.cfg.max_text_len)
        if parsed.ok:
            self.emit("[INFO] JSON received and validated.")
            return parsed.action

        repairs = 0
        while not parsed.ok:
            self.emit(f"[WARN] Invalid AI response: {parsed.error}")
            self.log.warning("Invalid AI response (raw=%r): %s", (parsed.raw_text or "")[:300], parsed.error)
            if repairs >= self.cfg.max_repairs_per_step:
                record(StepRecord(state.step, None, parsed.raw_text, f"invalid response after {repairs} repair attempts: {parsed.error}", validation_error=parsed.error))
                self.emit("[ERROR] DeepSeek kept returning an invalid response. Recording the failure.")
                return None
            repairs += 1
            self.emit(f"[INFO] Asking DeepSeek to repair the JSON ({repairs}/{self.cfg.max_repairs_per_step}).")
            repair_prompt = build_repair_prompt(parsed.error or "invalid response")
            raw = await self._send_with_recovery(repair_prompt, None)
            parsed = parse_response(raw, width=shot.width, height=shot.height, max_text_len=self.cfg.max_text_len)
            if parsed.ok:
                self.emit("[INFO] Repair accepted: JSON received and validated.")
                return parsed.action
        return None

    async def _race_cancel(self, coro: Any) -> Any:
        """Await *coro* but abort promptly when cancellation is requested."""
        if self._cancel.is_set():
            coro.close()
            raise TaskCancelled("cancelled by user")
        task = asyncio.create_task(coro)
        waiter = asyncio.create_task(self._cancel.wait())
        try:
            done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return task.result()
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass
            raise TaskCancelled("cancelled by user")
        finally:
            if not waiter.done():
                waiter.cancel()

    async def _send_with_recovery(self, prompt: str, screenshot_path: Path | None) -> str:
        """Call the Brain; on failure run a bounded recovery (reload + new chat)."""
        attempts = max(1, self.cfg.max_brain_recoveries + 1)
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            self._check_cancel()
            try:
                self.emit("[INFO] Waiting for AI decision." if attempt == 1 else f"[INFO] Waiting for AI decision (recovery attempt {attempt}/{attempts}).")
                reply = await self._race_cancel(
                    self.brain.send(prompt, str(screenshot_path) if screenshot_path else None, timeout=self.cfg.response_timeout_s)
                )
                self.emit("[INFO] Response received from DeepSeek.")
                return reply
            except DeepSeekHumanActionNeeded:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                short = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:200]
                self.log.warning("DeepSeek send failed (attempt %d/%d): %s", attempt, attempts, short)
                if attempt >= attempts:
                    break
                self.emit(f"[WARN] DeepSeek interaction failed: {short}. Recovering the chat session ({attempt}/{attempts - 1}).")
                self._check_cancel()
                try:
                    await self.brain.recover()
                except DeepSeekHumanActionNeeded:
                    raise
                except Exception as rec_exc:  # noqa: BLE001
                    rec_short = (str(rec_exc).strip().splitlines() or [type(rec_exc).__name__])[0][:200]
                    self.log.warning("DeepSeek recovery failed: %s", rec_short)
                    last_error = rec_exc
                    if attempt + 1 >= attempts:
                        break
        raise BrainUnavailable(
            "DeepSeek web chat did not respond successfully after recovery attempts "
            f"({type(last_error).__name__ if last_error else 'unknown error'}: {str(last_error).splitlines()[0][:200] if last_error else ''}). "
            "The agent stopped instead of switching to an API. Check the DeepSeek browser window or run --probe-deepseek."
        )

    # ------------------------------------------------------------------ status helpers
    async def _target_info(self) -> dict[str, Any]:
        try:
            info = await asyncio.wait_for(self.target.state(), timeout=10.0)
            return info or {}
        except Exception as exc:  # noqa: BLE001
            self.log.debug("target state failed: %s", exc)
            return {}

    def _compose_status(self, state: TaskState, info: dict[str, Any], pending: _PendingApproval | None) -> str:
        lines: list[str] = []
        if state.last_result:
            lines.append(f"Last action result: {state.last_result}")
        else:
            lines.append("Initial step: no action has been executed yet. Observe the screenshot and choose the first action.")
        if pending is not None:
            lines.append(
                f"The user APPROVED this pending action: {pending.reason} (summary: {pending.summary}). "
                "The screen has not changed since that approval; perform the approved action now."
            )
        for w in state.warnings:
            lines.append(f"WARNING: {w}")
        if info.get("dialog"):
            lines.append(f"A JavaScript dialog appeared and was dismissed: {info['dialog']}")
        labels = info.get("labels") or []
        if labels:
            lines.append("LABELED WINDOWS ON SCREEN (boxes are drawn on the screenshot; coordinates are screenshot pixels):")
            for lb in labels[:12]:
                box = lb.get("box") or []
                if len(box) != 4:
                    continue
                name = str(lb.get("name", "")).replace("\n", " ")[:70]
                app = str(lb.get("app", "")).replace("\n", " ")[:40]
                shown = f"{app}: {name}" if app and app.lower() not in name.lower() else name
                lines.append(f"  {lb.get('id', '?')}: {shown!r} box=({box[0]},{box[1]})-({box[2]},{box[3]})")
        return "\n".join(lines)

    def _describe_action(self, action: Action) -> str:
        a = action.action
        if a == ActionName.CLICK:
            return f"click ({action.x},{action.y}) {action.button} x{action.clicks} - {action.summary}"
        if a == ActionName.MOVE:
            return f"move ({action.x},{action.y}) - {action.summary}"
        if a == ActionName.TYPE:
            t = (action.text or "").replace("\n", " ")
            preview = t if len(t) <= 60 else t[:57] + "..."
            return f'type "{preview}" - {action.summary}'
        if a == ActionName.KEY:
            return f"key {action.key} - {action.summary}"
        if a == ActionName.SCROLL:
            return f"scroll {action.direction} {action.amount}px - {action.summary}"
        if a == ActionName.DRAG:
            return f"drag ({action.from_x},{action.from_y})->({action.to_x},{action.to_y}) - {action.summary}"
        if a == ActionName.WAIT:
            return f"wait {action.seconds}s - {action.summary}"
        if a == ActionName.NAVIGATE:
            return f"navigate {action.url} - {action.summary}"
        if a == ActionName.BACK:
            return f"back - {action.summary}"
        if a == ActionName.NEW_TAB:
            return f"new tab - {action.summary}"
        return f"{a.value} - {action.summary}"

    def _write_summary(self, events_path: Path, run_id: str, state: TaskState, status: str, message: str) -> None:
        summary = {
            "run_id": run_id,
            "task": state.task,
            "outcome": status,
            "message": message,
            "steps": state.step,
            "elapsed_s": round(state.elapsed(), 2),
            "history": [r.to_dict() for r in state.history],
        }
        try:
            (self.cfg.logs_dir / f"{run_id}_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        except OSError as exc:  # pragma: no cover
            self.log.warning("could not write summary: %s", exc)
