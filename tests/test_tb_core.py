import json
import os
import tempfile
import unittest

from tb_core import advance_step, build_prompt, default_config, init_task


class BuildPromptTests(unittest.TestCase):
    def test_design_workflow_stops_after_design_review(self):
        with tempfile.TemporaryDirectory() as workdir:
            state = init_task("Design only", workdir, workflow="design")
            state.step = "review"

            done = advance_step(state, approved=True)

            self.assertTrue(done)
            self.assertEqual(state.workflow, "design")
            self.assertEqual(state.phase, "design")
            self.assertEqual(state.status, "done")

    def test_implement_workflow_starts_at_execute(self):
        with tempfile.TemporaryDirectory() as workdir:
            state = init_task("Implement only", workdir, workflow="implement")

            self.assertEqual(state.workflow, "implement")
            self.assertEqual(state.phase, "implement")
            self.assertEqual(state.step, "execute")

            with open(os.path.join(workdir, ".task", "config.json"), "r") as f:
                config = json.load(f)
            self.assertEqual(config["workflow"], "implement")

    def test_execute_prompt_uses_design_artifact_not_review(self):
        with tempfile.TemporaryDirectory() as workdir:
            state = init_task("Ship feature", workdir)
            design_dir = os.path.join(workdir, ".task", "artifacts", "design")

            with open(os.path.join(design_dir, "plan.md"), "w") as f:
                f.write("PLAN CONTENT")
            with open(os.path.join(design_dir, "review-1.md"), "w") as f:
                f.write("REVIEW CONTENT")

            state.phase = "implement"
            state.step = "execute"

            prompt = build_prompt(state, workdir)

            self.assertIsNotNone(prompt)
            self.assertIn("PLAN CONTENT", prompt)
            self.assertNotIn("REVIEW CONTENT", prompt)

    def test_revise_prompt_keeps_review_feedback_separate(self):
        with tempfile.TemporaryDirectory() as workdir:
            state = init_task("Ship feature", workdir)
            design_dir = os.path.join(workdir, ".task", "artifacts", "design")

            with open(os.path.join(design_dir, "plan.md"), "w") as f:
                f.write("ORIGINAL DESIGN")
            with open(os.path.join(design_dir, "review-1.md"), "w") as f:
                f.write("REJECT\nNeeds more detail")

            state.phase = "design"
            state.step = "revise"

            prompt = build_prompt(state, workdir)

            self.assertIsNotNone(prompt)
            self.assertIn("Original documents:\nORIGINAL DESIGN", prompt)
            self.assertIn("Review feedback:\nREJECT\nNeeds more detail", prompt)

    def test_final_review_reject_has_recovery_path(self):
        with tempfile.TemporaryDirectory() as workdir:
            state = init_task("Ship feature", workdir)
            implement_dir = os.path.join(workdir, ".task", "artifacts", "implement")
            final_review_dir = os.path.join(workdir, ".task", "artifacts", "final-review")

            with open(os.path.join(implement_dir, "execute-output.md"), "w") as f:
                f.write("IMPLEMENTATION SUMMARY")
            with open(os.path.join(final_review_dir, "review-1.md"), "w") as f:
                f.write("REJECT\nFix the edge cases")

            state.phase = "final-review"
            state.step = "review"

            advance_step(state, approved=False)
            prompt = build_prompt(state, workdir)

            self.assertEqual(state.phase, "final-review")
            self.assertEqual(state.step, "revise")
            self.assertIn("revise", default_config("Ship feature")["phases"]["final-review"])
            self.assertIsNotNone(prompt)
            self.assertIn("Fix the edge cases", prompt)
            self.assertIn("IMPLEMENTATION SUMMARY", prompt)

    def test_implement_workflow_uses_seeded_design_plan(self):
        with tempfile.TemporaryDirectory() as workdir:
            state = init_task("Implement only", workdir, workflow="implement")
            design_dir = os.path.join(workdir, ".task", "artifacts", "design")

            with open(os.path.join(design_dir, "plan.md"), "w") as f:
                f.write("SEEDED PLAN")

            prompt = build_prompt(state, workdir)

            self.assertIsNotNone(prompt)
            self.assertIn("SEEDED PLAN", prompt)


if __name__ == "__main__":
    unittest.main()
