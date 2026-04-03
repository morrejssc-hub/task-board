import json
import os
import subprocess
import sys
import tempfile
import unittest


TB = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tb")


class CLITests(unittest.TestCase):
    def test_init_implement_workflow_seeds_plan_file(self):
        plan_path = None
        try:
            with tempfile.NamedTemporaryFile("w", delete=False) as plan:
                plan.write("PLAN FROM ANOTHER FOLDER")
                plan_path = plan.name

            with tempfile.TemporaryDirectory() as workdir:
                proc = subprocess.run(
                    [
                        sys.executable,
                        TB,
                        "-C",
                        workdir,
                        "init",
                        "Implement only",
                        "--workflow",
                        "implement",
                        "--plan-file",
                        plan_path,
                        "--no-tui",
                    ],
                    capture_output=True,
                    text=True,
                )

                self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

                with open(os.path.join(workdir, ".task", "state.json"), "r") as f:
                    state = json.load(f)
                self.assertEqual(state["workflow"], "implement")
                self.assertEqual(state["phase"], "implement")
                self.assertEqual(state["step"], "execute")

                with open(os.path.join(workdir, ".task", "artifacts", "design", "plan.md"), "r") as f:
                    self.assertEqual(f.read(), "PLAN FROM ANOTHER FOLDER")
        finally:
            if plan_path is not None:
                os.unlink(plan_path)

    def test_init_implement_workflow_requires_plan_file(self):
        with tempfile.TemporaryDirectory() as workdir:
            proc = subprocess.run(
                [
                    sys.executable,
                    TB,
                    "-C",
                    workdir,
                    "init",
                    "Implement only",
                    "--workflow",
                    "implement",
                    "--no-tui",
                ],
                capture_output=True,
                text=True,
            )

            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("requires --plan-file", proc.stdout)


if __name__ == "__main__":
    unittest.main()
