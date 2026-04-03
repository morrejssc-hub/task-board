import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tb_core import init_task
from tb_tui import TUI


class TUIWorkerTests(unittest.TestCase):
    @patch("tb_tui.STEP_HEARTBEAT_INTERVAL", 0.02)
    def test_step_logs_pid_first_output_and_heartbeat(self):
        with tempfile.TemporaryDirectory() as workdir:
            state = init_task("Ship feature", workdir)
            tui = TUI(workdir)
            tui.state = state
            tui.state.status = "running"
            tui.running = True

            def fake_run_tool(**kwargs):
                kwargs["on_process_start"](4321, ["pi", "-p"])
                time.sleep(0.05)
                kwargs["on_output"]("line 1\n")
                time.sleep(0.03)
                return False, "partial output", "Exit code 1: boom"

            with patch("tb_tui.run_tool", side_effect=fake_run_tool), \
                 patch("tb_tui.save_artifact") as save_artifact:
                tui._worker()

            logs = "\n".join(tui.log_lines)
            self.assertIn("Backend process started for design.generate via [claude]: pid=4321", logs)
            self.assertIn("First output from design.generate via [claude] after", logs)
            self.assertIn("Still running design.generate via [claude]", logs)
            self.assertIn("Step failed after", logs)
            self.assertFalse(save_artifact.called)

    def test_running_step_can_be_cancelled_and_paused_for_retry(self):
        with tempfile.TemporaryDirectory() as workdir:
            state = init_task("Ship feature", workdir)
            tui = TUI(workdir)
            tui.state = state
            tui.state.status = "running"
            tui.running = True
            tui.current_cancel_event = threading.Event()

            def fake_run_tool(**kwargs):
                while not kwargs["cancel_event"].is_set():
                    time.sleep(0.01)
                return False, "", "Cancelled by user"

            worker = threading.Thread(target=tui._worker)
            with patch("tb_tui.run_tool", side_effect=fake_run_tool):
                worker.start()
                while not tui.live_output_title:
                    time.sleep(0.01)
                tui._cancel_current_step("Cancelling current step...")
                worker.join(timeout=2)

            self.assertFalse(worker.is_alive())
            self.assertFalse(tui.running)
            self.assertEqual(tui.state.status, "paused")
            self.assertEqual(tui.state.error, "Cancelled by user")
            self.assertEqual(tui.state.history[-1]["note"], "cancelled by user")

    def test_live_output_window_opens_for_step_and_closes_after_completion(self):
        with tempfile.TemporaryDirectory() as workdir:
            state = init_task("Design only", workdir, workflow="design")
            design_dir = os.path.join(workdir, ".task", "artifacts", "design")
            with open(os.path.join(design_dir, "plan.md"), "w") as f:
                f.write("PLAN CONTENT")

            tui = TUI(workdir)
            tui.state = state
            tui.state.phase = "design"
            tui.state.step = "review"
            tui.state.status = "running"
            tui.running = True

            seen_titles = []

            def fake_run_tool(**kwargs):
                seen_titles.append(tui.live_output_title)
                kwargs["on_output"]("stream line 1\n")
                kwargs["on_output"]("stream line 2\n")
                return True, "APPROVE\nLooks good", None

            with patch("tb_tui.run_tool", side_effect=fake_run_tool), \
                 patch("tb_tui.save_artifact", return_value="artifact.md"):
                tui._worker()

            self.assertEqual(seen_titles, ["design.review via [codex]"])
            self.assertEqual(tui.live_output_title, "")
            self.assertEqual(list(tui.current_output), [])
            self.assertEqual(tui.output_scroll_offset, 0)
            self.assertFalse(tui.running)
            self.assertEqual(tui.state.status, "done")

    def test_non_review_failure_with_partial_output_does_not_advance(self):
        with tempfile.TemporaryDirectory() as workdir:
            state = init_task("Ship feature", workdir)
            tui = TUI(workdir)
            tui.state = state
            tui.state.status = "running"
            tui.running = True

            with patch("tb_tui.run_tool", return_value=(False, "partial output", "Exit code 1: boom")), \
                 patch("tb_tui.save_artifact") as save_artifact:
                tui._worker()

            self.assertFalse(tui.running)
            self.assertEqual(tui.state.status, "error")
            self.assertEqual(tui.state.step, "generate")
            self.assertEqual(tui.state.error, "Exit code 1: boom")
            self.assertFalse(save_artifact.called)
            self.assertEqual(tui.state.history[-1]["note"], "error: Exit code 1: boom")

    def test_review_parse_failure_pauses_for_manual_decision(self):
        with tempfile.TemporaryDirectory() as workdir:
            state = init_task("Ship feature", workdir)
            design_dir = os.path.join(workdir, ".task", "artifacts", "design")
            with open(os.path.join(design_dir, "plan.md"), "w") as f:
                f.write("PLAN CONTENT")

            tui = TUI(workdir)
            tui.state = state
            tui.state.phase = "design"
            tui.state.step = "review"
            tui.state.status = "running"
            tui.running = True

            with patch(
                "tb_tui.run_tool",
                return_value=(
                    False,
                    "This review forgot the verdict",
                    "Could not parse review verdict (APPROVE/REJECT)",
                ),
            ), patch("tb_tui.save_artifact", return_value="artifact.md") as save_artifact:
                tui._worker()

            self.assertFalse(tui.running)
            self.assertEqual(tui.state.status, "paused")
            self.assertEqual(tui.state.step, "review")
            self.assertEqual(
                tui.state.error,
                "Could not parse review verdict (APPROVE/REJECT)",
            )
            save_artifact.assert_called_once()


if __name__ == "__main__":
    unittest.main()
