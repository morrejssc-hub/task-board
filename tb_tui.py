"""Terminal UI for task-board using curses."""

import curses
import os
import threading
import time
from collections import deque
from typing import Optional

from tb_core import (
    TaskState, load_state, save_state, load_config,
    advance_step, save_artifact, build_prompt, get_step_config,
    archive_task, PHASE_STEPS, SESSIONS_FILE, get_phase_order,
)
from tb_runner import run_tool, SessionManager

STEP_HEARTBEAT_INTERVAL = 10.0


class TUI:
    """Curses-based TUI for task orchestration."""

    def __init__(self, workdir: str = "."):
        self.workdir = workdir
        self.state: Optional[TaskState] = None
        self.config: Optional[dict] = None
        self.session_mgr = SessionManager(os.path.join(workdir, SESSIONS_FILE))
        self.codex_history: list = []  # conversation history for codex context injection
        self.log_lines: deque = deque(maxlen=500)
        self.current_output: deque = deque(maxlen=1000)
        self.running = False
        self.worker_thread: Optional[threading.Thread] = None
        self.current_cancel_event: Optional[threading.Event] = None
        self.cancel_requested = False
        self.paused = False
        self.needs_redraw = True
        self.scroll_offset = 0
        self.output_scroll_offset = 0
        self.live_output_title = ""
        self.message = ""  # status bar message

    def log(self, msg: str):
        timestamp = time.strftime("%H:%M:%S")
        self.log_lines.append(f"[{timestamp}] {msg}")
        self.needs_redraw = True

    def start(self):
        curses.wrapper(self._main)

    def _main(self, stdscr):
        self.stdscr = stdscr
        curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.timeout(200)

        # Colors
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)    # done/approve
        curses.init_pair(2, curses.COLOR_YELLOW, -1)   # active
        curses.init_pair(3, curses.COLOR_RED, -1)      # error
        curses.init_pair(4, curses.COLOR_CYAN, -1)     # info
        curses.init_pair(5, curses.COLOR_WHITE, -1)    # dim

        self.state = load_state(self.workdir)
        self.config = load_config(self.workdir)

        if not self.state or not self.config:
            self.log("ERROR: No task found. Run 'tb init' first.")
            self._draw()
            stdscr.timeout(-1)
            stdscr.getch()
            return

        self.log(f"Task: {self.state.task}")
        self.log(f"Position: {self.state.current_label()}")

        if self.state.status in ("running", "paused"):
            self.state.status = "running"
            self._start_worker()

        while True:
            if self.needs_redraw:
                self._draw()
                self.needs_redraw = False

            key = stdscr.getch()
            if key == ord("q"):
                self._stop_worker()
                break
            elif key == ord("t"):
                if self.running:
                    self._cancel_current_step("Cancelling current step...")
            elif key == ord("r"):
                # Retry current step
                if not self.running:
                    self.state.error = None
                    self.state.status = "running"
                    save_state(self.state, self.workdir)
                    self.log("Retrying current step...")
                    self._start_worker()
            elif key == ord("s"):
                # Skip current step
                if not self.running:
                    self.log(f"Skipping {self.state.phase}.{self.state.step}")
                    done = advance_step(self.state, approved=True if self.state.is_review else None)
                    if done:
                        self.state.status = "done"
                        self.log("Task complete!")
                    else:
                        self.state.status = "running"
                        self._start_worker()
                    save_state(self.state, self.workdir)
                    self.needs_redraw = True
            elif key == ord("a"):
                # Manual approve (when paused on review parse failure)
                if not self.running and self.state.is_review:
                    self.log("Manual APPROVE")
                    done = advance_step(self.state, approved=True)
                    if done:
                        self.state.status = "done"
                        self.log("Task complete!")
                    else:
                        self.state.status = "running"
                        self._start_worker()
                    save_state(self.state, self.workdir)
                    self.needs_redraw = True
            elif key == ord("x"):
                # Manual reject
                if not self.running and self.state.is_review:
                    self.log("Manual REJECT")
                    advance_step(self.state, approved=False)
                    self.state.status = "running"
                    save_state(self.state, self.workdir)
                    self._start_worker()
                    self.needs_redraw = True
            elif key == ord("A"):
                # Archive
                if self.state.status == "done" and not self.running:
                    path = archive_task(self.workdir)
                    self.log(f"Archived to {path}")
                    self.needs_redraw = True
            elif key == curses.KEY_UP:
                if self._live_output_visible():
                    self.output_scroll_offset += 1
                else:
                    self.scroll_offset += 1
                self.needs_redraw = True
            elif key == curses.KEY_DOWN:
                if self._live_output_visible():
                    self.output_scroll_offset = max(0, self.output_scroll_offset - 1)
                else:
                    self.scroll_offset = max(0, self.scroll_offset - 1)
                self.needs_redraw = True
            elif key == curses.KEY_RESIZE:
                self.needs_redraw = True

    def _start_worker(self):
        if self.running:
            return
        self.running = True
        self.cancel_requested = False
        self.current_cancel_event = threading.Event()
        self.current_output.clear()
        self.output_scroll_offset = 0
        self.worker_thread = threading.Thread(target=self._worker, daemon=True)
        self.worker_thread.start()

    def _cancel_current_step(self, message: str):
        if not self.running or not self.current_cancel_event:
            return
        if self.current_cancel_event.is_set():
            return

        self.cancel_requested = True
        self.log(message)
        self.current_cancel_event.set()
        self.needs_redraw = True

    def _stop_worker(self):
        if self.running:
            self._cancel_current_step("Stopping current step...")
            if self.worker_thread and self.worker_thread.is_alive():
                self.worker_thread.join(timeout=5)
        self.running = False
        if self.state:
            self.state.status = "paused"
            save_state(self.state, self.workdir)

    def _worker(self):
        """Background worker that executes the pipeline."""
        try:
            while self.running and self.state and self.state.status == "running":
                step_cfg = get_step_config(self.state, self.workdir)
                if not step_cfg:
                    self.log(f"ERROR: No config for {self.state.phase}.{self.state.step}")
                    self.state.status = "error"
                    self.state.error = "Missing step configuration"
                    save_state(self.state, self.workdir)
                    break

                backend = step_cfg.get("backend", "claude")
                prompt = build_prompt(self.state, self.workdir)
                if not prompt:
                    self.log("ERROR: Could not build prompt")
                    self.state.status = "error"
                    self.state.error = "Failed to build prompt"
                    save_state(self.state, self.workdir)
                    break

                step_label = f"{self.state.phase}.{self.state.step} via [{backend}]"
                self._open_live_output(step_label)
                self.log(f"Running {step_label}...")
                self.needs_redraw = True
                step_started_at = time.monotonic()
                step_runtime = {
                    "label": step_label,
                    "pid": None,
                    "output_count": 0,
                    "first_output_logged": False,
                }
                heartbeat_stop = threading.Event()
                heartbeat_thread = self._start_step_heartbeat(step_runtime, step_started_at, heartbeat_stop)

                def on_output(line):
                    step_runtime["output_count"] += 1
                    if not step_runtime["first_output_logged"]:
                        elapsed = time.monotonic() - step_started_at
                        self.log(f"First output from {step_label} after {elapsed:.1f}s")
                        step_runtime["first_output_logged"] = True
                    self.current_output.append(line.rstrip())
                    self.needs_redraw = True

                def on_process_start(pid, cmd):
                    step_runtime["pid"] = pid
                    self.log(f"Backend process started for {step_label}: pid={pid}")

                try:
                    success, output, error = run_tool(
                        backend=backend,
                        prompt=prompt,
                        workdir=self.workdir,
                        phase=self.state.phase,
                        is_review=self.state.is_review,
                        on_output=on_output,
                        on_process_start=on_process_start,
                        session_mgr=self.session_mgr,
                        history=self.codex_history if backend == "codex" else None,
                        cancel_event=self.current_cancel_event,
                    )
                finally:
                    heartbeat_stop.set()
                    heartbeat_thread.join(timeout=0.5)

                elapsed = time.monotonic() - step_started_at

                if error == "Cancelled by user":
                    self._close_live_output()
                    self.log(f"Current step cancelled after {elapsed:.1f}s. Press 'r' to retry.")
                    self.state.status = "paused"
                    self.state.error = error
                    self.state.add_history(note="cancelled by user")
                    save_state(self.state, self.workdir)
                    self.running = False
                    self.needs_redraw = True
                    break

                review_parse_failed = (
                    self.state.is_review
                    and bool(error)
                    and error.startswith("Could not parse review verdict")
                )

                if error and not review_parse_failed:
                    self._close_live_output()
                    self.log(f"Step failed after {elapsed:.1f}s")
                    self.log(f"ERROR: {error}")
                    if output:
                        self.log("Discarding partial output from failed step")
                    self.state.status = "error"
                    self.state.error = error
                    self.state.add_history(note=f"error: {error}")
                    save_state(self.state, self.workdir)
                    self.running = False
                    self.needs_redraw = True
                    break

                # Track conversation history (for codex context injection)
                self.codex_history.append({"role": "user", "content": prompt[:3000]})

                # Track response in history
                self.codex_history.append({"role": backend, "content": output[:3000]})

                # Save artifact
                artifact_path = save_artifact(self.state, output, self.workdir)
                self.state.add_history(artifact_path=artifact_path)
                self.log(f"Step finished in {elapsed:.1f}s")
                self.log(f"Saved: {artifact_path}")

                if review_parse_failed:
                    # Parse failure on review - pause for human
                    self._close_live_output()
                    self.log(f"Review parse failed: {error}")
                    self.log("Press 'a' to approve, 'x' to reject, 'r' to retry")
                    self.state.status = "paused"
                    self.state.error = error
                    save_state(self.state, self.workdir)
                    self.running = False
                    self.needs_redraw = True
                    break

                # Advance state
                if self.state.is_review:
                    done = advance_step(self.state, approved=success)
                    if success:
                        self.log(f"Review APPROVED - advancing")
                    else:
                        self.log(f"Review REJECTED - going to revise (round {self.state.round})")
                else:
                    done = advance_step(self.state)
                    self.log(f"Step complete - moving to review")

                self._close_live_output()

                if done:
                    self.state.status = "done"
                    self.log("Task COMPLETE! Press 'A' to archive, 'q' to quit.")
                    save_state(self.state, self.workdir)
                    self.running = False
                    self.needs_redraw = True
                    break

                save_state(self.state, self.workdir)
                self.current_output.clear()
                self.needs_redraw = True
        finally:
            self.current_cancel_event = None
            self.cancel_requested = False

    def _start_step_heartbeat(self, step_runtime: dict, step_started_at: float, stop_event: threading.Event):
        def heartbeat():
            while not stop_event.wait(STEP_HEARTBEAT_INTERVAL):
                elapsed = time.monotonic() - step_started_at
                output_count = step_runtime["output_count"]
                pid = step_runtime["pid"]
                pid_text = f", pid={pid}" if pid is not None else ""
                if output_count:
                    output_text = f"{output_count} output lines seen"
                else:
                    output_text = "no output yet"
                self.log(
                    f"Still running {step_runtime['label']} ({elapsed:.1f}s{pid_text}, {output_text})"
                )

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        return thread

    def _open_live_output(self, title: str):
        self.live_output_title = title
        self.current_output.clear()
        self.output_scroll_offset = 0
        self.needs_redraw = True

    def _close_live_output(self):
        self.live_output_title = ""
        self.current_output.clear()
        self.output_scroll_offset = 0
        self.needs_redraw = True

    def _live_output_visible(self) -> bool:
        return bool(self.live_output_title)

    def _slice_lines_from_bottom(self, lines, height: int, scroll_offset: int):
        total = len(lines)
        max_scroll = max(0, total - max(0, height))
        scroll_offset = min(scroll_offset, max_scroll)
        start = max(0, total - height - scroll_offset)
        return lines[start:start + height], scroll_offset

    def _draw_live_output(self, y: int, h: int, w: int) -> int:
        if not self._live_output_visible():
            return y

        available_height = h - y - 6
        if available_height < 6:
            return y

        panel_height = min(max(8, available_height // 2), 14, available_height)
        title = f" Live Output: {self.live_output_title} "

        try:
            self.stdscr.addstr(y, 0, "+" + "-" * max(0, w - 2) + "+", curses.color_pair(4))
            if w > len(title) + 2:
                self.stdscr.addstr(y, 2, title[:w-4], curses.color_pair(4) | curses.A_BOLD)
            for row in range(1, panel_height - 1):
                self.stdscr.addstr(y + row, 0, "|" + " " * max(0, w - 2) + "|", curses.color_pair(4))
            self.stdscr.addstr(y + panel_height - 1, 0, "+" + "-" * max(0, w - 2) + "+", curses.color_pair(4))
        except curses.error:
            return y

        body_height = panel_height - 2
        visible, self.output_scroll_offset = self._slice_lines_from_bottom(
            list(self.current_output),
            body_height,
            self.output_scroll_offset,
        )

        for i, line in enumerate(visible):
            ly = y + 1 + i
            if ly >= y + panel_height - 1:
                break
            try:
                self.stdscr.addstr(ly, 1, line[:max(0, w - 2)], curses.color_pair(5))
            except curses.error:
                pass

        if not visible:
            wait_msg = "Waiting for tool output..."
            try:
                self.stdscr.addstr(y + 1, 1, wait_msg[:max(0, w - 2)], curses.color_pair(5))
            except curses.error:
                pass

        return y + panel_height + 1

    def _draw(self):
        try:
            self.stdscr.erase()
            h, w = self.stdscr.getmaxyx()
            if h < 10 or w < 40:
                self.stdscr.addstr(0, 0, "Terminal too small")
                self.stdscr.refresh()
                return

            # === Header ===
            title = f" Task Board "
            self.stdscr.addstr(0, 0, "=" * w, curses.color_pair(4))
            self.stdscr.addstr(0, max(0, (w - len(title)) // 2), title, curses.color_pair(4) | curses.A_BOLD)

            if self.state:
                task_line = f" {self.state.task} "
                self.stdscr.addstr(1, max(0, (w - len(task_line)) // 2), task_line, curses.A_BOLD)

            # === Pipeline visualization ===
            y = 3
            self._draw_pipeline(y, w)

            # === Status line ===
            y = 7
            if self.state:
                status_color = {
                    "running": curses.color_pair(2),
                    "paused": curses.color_pair(2),
                    "done": curses.color_pair(1),
                    "error": curses.color_pair(3),
                }.get(self.state.status, curses.color_pair(5))

                status_text = f" Status: {self.state.status.upper()}"
                if self.state.status == "running":
                    status_text += f" | {self.state.phase}.{self.state.step}"
                    if self.state.round > 1:
                        status_text += f" (round {self.state.round})"
                elif self.state.error:
                    status_text += f" | {self.state.error[:w-30]}"

                self.stdscr.addstr(y, 0, status_text[:w-1], status_color)

            y = 9
            y = self._draw_live_output(y, h, w)

            # === Log area ===
            self.stdscr.addstr(y, 0, " Log ", curses.color_pair(4) | curses.A_BOLD)
            self.stdscr.addstr(y, 5, "─" * (w - 5), curses.color_pair(4))

            log_area_height = h - y - 3
            if log_area_height > 0:
                visible, self.scroll_offset = self._slice_lines_from_bottom(
                    list(self.log_lines),
                    log_area_height,
                    self.scroll_offset,
                )

                for i, line in enumerate(visible):
                    ly = y + 1 + i
                    if ly >= h - 2:
                        break
                    display = line[:w-1]
                    color = curses.color_pair(5)
                    if "ERROR" in line:
                        color = curses.color_pair(3)
                    elif "APPROVE" in line or "complete" in line.lower():
                        color = curses.color_pair(1)
                    elif "REJECT" in line:
                        color = curses.color_pair(3)
                    elif "Running" in line:
                        color = curses.color_pair(2)
                    self.stdscr.addstr(ly, 0, display, color)

            # === Footer ===
            footer_y = h - 1
            keys = " q:Quit  t:Terminate step  r:Retry  s:Skip  a:Approve  x:Reject  A:Archive  ↑↓:Scroll active pane "
            self.stdscr.addstr(footer_y, 0, keys[:w-1], curses.color_pair(4) | curses.A_DIM)

            self.stdscr.refresh()
        except curses.error:
            pass

    def _draw_pipeline(self, y: int, w: int):
        """Draw the phase/step pipeline visualization."""
        if not self.state:
            return

        phase_labels = {
            "design": "Design",
            "implement": "Implement",
            "final-review": "Final Review",
        }
        phase_order = get_phase_order(self.state.workflow)
        phases_display = [(phase_id, phase_labels.get(phase_id, phase_id.title())) for phase_id in phase_order]
        current_phase_index = self.state.phase_index

        x = 2
        for i, (phase_id, label) in enumerate(phases_display):
            if phase_id == self.state.phase:
                if self.state.status == "done" and i == len(phases_display) - 1:
                    color = curses.color_pair(1)
                    marker = "V"
                elif self.state.status == "error":
                    color = curses.color_pair(3)
                    marker = "!"
                else:
                    color = curses.color_pair(2)
                    marker = ">"
            elif i < current_phase_index:
                color = curses.color_pair(1)
                marker = "V"
            else:
                color = curses.color_pair(5)
                marker = " "

            box = f"[{marker} {label}]"
            try:
                self.stdscr.addstr(y, x, box, color | curses.A_BOLD)
            except curses.error:
                pass
            x += len(box)

            if i < len(phases_display) - 1:
                arrow = " --> "
                try:
                    self.stdscr.addstr(y, x, arrow, curses.color_pair(5))
                except curses.error:
                    pass
                x += len(arrow)

        # Show current step detail below pipeline
        if self.state.status != "done":
            steps_in_phase = PHASE_STEPS.get(self.state.phase, [])
            detail = f"  Step: {self.state.step}"
            if self.state.round > 1:
                detail += f" (round {self.state.round})"
            try:
                self.stdscr.addstr(y + 1, 2, detail, curses.color_pair(2))
            except curses.error:
                pass


def run_tui(workdir: str = "."):
    tui = TUI(workdir)
    tui.start()
