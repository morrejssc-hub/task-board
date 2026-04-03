import threading
import time
import unittest
from unittest.mock import patch

from tb_runner import run_tool


class RunnerTests(unittest.TestCase):
    def test_run_tool_can_be_cancelled(self):
        cancel_event = threading.Event()
        seen = {}

        def trigger_cancel():
            time.sleep(0.1)
            cancel_event.set()

        trigger = threading.Thread(target=trigger_cancel)
        trigger.start()

        with patch("tb_runner.shutil.which", return_value="/bin/sh"), patch(
            "tb_runner._build_codex_cmd",
            return_value=["/bin/sh", "-c", "printf 'hello\\n'; sleep 30"],
        ):
            success, output, error = run_tool(
                backend="codex",
                prompt="prompt",
                workdir=".",
                on_process_start=lambda pid, cmd: seen.update({"pid": pid, "cmd": cmd}),
                cancel_event=cancel_event,
            )

        trigger.join(timeout=1)

        self.assertFalse(success)
        self.assertEqual(error, "Cancelled by user")
        self.assertIn("hello", output)
        self.assertTrue(seen["pid"] > 0)
        self.assertEqual(seen["cmd"][0], "/bin/sh")


if __name__ == "__main__":
    unittest.main()
