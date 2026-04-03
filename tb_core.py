"""Core state machine and file management for task-board."""

import json
import os
import shutil
from datetime import datetime
from typing import Optional, List, Dict, Any

TASK_DIR = ".task"
STATE_FILE = os.path.join(TASK_DIR, "state.json")
CONFIG_FILE = os.path.join(TASK_DIR, "config.json")
SESSIONS_FILE = os.path.join(TASK_DIR, "sessions.json")
ARTIFACTS_DIR = os.path.join(TASK_DIR, "artifacts")
ARCHIVE_DIR = os.path.join(TASK_DIR, "archive")
DEFAULT_WORKFLOW = "full"

# Phase definitions: ordered phases and their steps
PHASE_STEPS = {
    "design": ["generate", "review"],       # revise is implicit on reject
    "implement": ["execute", "review"],
    "final-review": ["review"],
}

WORKFLOW_PHASES = {
    "full": ["design", "implement", "final-review"],
    "design": ["design"],
    "implement": ["implement", "final-review"],
}

PHASE_ORDER = WORKFLOW_PHASES[DEFAULT_WORKFLOW]
PHASE_CONTEXT_FALLBACKS = {
    "implement": ["design"],
    "final-review": ["implement"],
}

# Which steps are review steps (need approve/reject parsing)
REVIEW_STEPS = {"review"}


def normalize_workflow(workflow: Optional[str]) -> str:
    workflow = (workflow or DEFAULT_WORKFLOW).strip().lower()
    if workflow not in WORKFLOW_PHASES:
        raise ValueError(f"Unknown workflow: {workflow}")
    return workflow


def get_phase_order(workflow: Optional[str] = None) -> List[str]:
    return WORKFLOW_PHASES[normalize_workflow(workflow)]


def workflow_start(workflow: Optional[str] = None) -> tuple[str, str]:
    workflow = normalize_workflow(workflow)
    if workflow == "implement":
        return "implement", "execute"
    return "design", "generate"


def default_config(task_title: str, workflow: str = DEFAULT_WORKFLOW) -> dict:
    workflow = normalize_workflow(workflow)
    return {
        "task": task_title,
        "workflow": workflow,
        "phases": {
            "design": {
                "generate": {
                    "backend": "claude",
                    "prompt_template": (
                        "You are working in this repository. Based on the following requirements, "
                        "generate an Architecture Decision Record (ADR) and a detailed implementation plan.\n\n"
                        "Requirements:\n{context}\n\n"
                        "Output the ADR first, then the plan. Use markdown format."
                    ),
                },
                "review": {
                    "backend": "codex",
                    "prompt_template": (
                        "Review the following design documents. Check for completeness, correctness, "
                        "and feasibility. Start your response with APPROVE or REJECT on the first line.\n\n"
                        "{artifact}"
                    ),
                },
                "revise": {
                    "backend": "claude",
                    "prompt_template": (
                        "Revise the following design documents based on the review feedback.\n\n"
                        "Review feedback:\n{review}\n\n"
                        "Original documents:\n{artifact}"
                    ),
                },
            },
            "implement": {
                "execute": {
                    "backend": "pi",
                    "prompt_template": (
                        "Implement the code according to the following plan. "
                        "Read the plan carefully and implement all changes.\n\n{artifact}"
                    ),
                },
                "review": {
                    "backend": "codex",
                    "prompt_template": (
                        "Review the code changes in this repository. Check for correctness, "
                        "code quality, and adherence to the plan. "
                        "Start your response with APPROVE or REJECT on the first line.\n\n"
                        "{artifact}"
                    ),
                },
                "revise": {
                    "backend": "pi",
                    "prompt_template": (
                        "Fix the code based on the following review feedback.\n\n"
                        "Review feedback:\n{review}\n\n"
                        "Original plan:\n{artifact}"
                    ),
                },
            },
            "final-review": {
                "review": {
                    "backend": "claude",
                    "prompt_template": (
                        "Perform a final review of the entire implementation. "
                        "Check that everything matches the original plan and ADR. "
                        "Start your response with APPROVE or REJECT on the first line.\n\n"
                        "{artifact}"
                    ),
                },
                "revise": {
                    "backend": "pi",
                    "prompt_template": (
                        "Address the final review feedback by updating the implementation.\n\n"
                        "Final review feedback:\n{review}\n\n"
                        "Implementation context:\n{artifact}"
                    ),
                },
            },
        },
    }


# --- State management ---

class TaskState:
    """Represents the current task state."""

    def __init__(self, data: dict):
        self.task: str = data.get("task", "")
        self.workflow: str = normalize_workflow(data.get("workflow", DEFAULT_WORKFLOW))
        self.created_at: str = data.get("created_at", "")
        self.phase: str = data.get("phase", "design")
        self.step: str = data.get("step", "generate")
        self.round: int = data.get("round", 1)
        self.status: str = data.get("status", "running")  # running, paused, done, error
        self.error: Optional[str] = data.get("error")
        self.history: List[Dict[str, Any]] = data.get("history", [])

    def to_dict(self) -> dict:
        return {
            "task": self.task,
            "workflow": self.workflow,
            "created_at": self.created_at,
            "phase": self.phase,
            "step": self.step,
            "round": self.round,
            "status": self.status,
            "error": self.error,
            "history": self.history,
        }

    def add_history(self, artifact_path: Optional[str] = None, note: str = ""):
        self.history.append({
            "phase": self.phase,
            "step": self.step,
            "round": self.round,
            "artifact": artifact_path,
            "note": note,
            "at": datetime.now().isoformat(),
        })

    @property
    def is_review(self) -> bool:
        return self.step in REVIEW_STEPS

    @property
    def phase_index(self) -> int:
        phase_order = self.phase_order
        try:
            return phase_order.index(self.phase)
        except ValueError:
            return 0

    @property
    def phase_order(self) -> List[str]:
        return get_phase_order(self.workflow)

    def current_label(self) -> str:
        """Human-readable current position."""
        r = f"round {self.round}" if self.round > 1 else ""
        parts = [self.phase, self.step]
        if r:
            parts.append(r)
        return " > ".join(parts)


def load_state(workdir: str = ".") -> Optional[TaskState]:
    path = os.path.join(workdir, STATE_FILE)
    if not os.path.exists(path):
        return None
    with open(path, "r") as f:
        return TaskState(json.load(f))


def save_state(state: TaskState, workdir: str = "."):
    path = os.path.join(workdir, STATE_FILE)
    with open(path, "w") as f:
        json.dump(state.to_dict(), f, indent=2, ensure_ascii=False)


def load_config(workdir: str = ".") -> Optional[dict]:
    path = os.path.join(workdir, CONFIG_FILE)
    if not os.path.exists(path):
        return None
    with open(path, "r") as f:
        return json.load(f)


def save_config(config: dict, workdir: str = "."):
    path = os.path.join(workdir, CONFIG_FILE)
    with open(path, "w") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)


# --- State transitions ---

def advance_on_approve(state: TaskState) -> bool:
    """Advance to next phase after review approval. Returns True if task is done."""
    idx = state.phase_index
    phase_order = state.phase_order
    if idx + 1 < len(phase_order):
        next_phase = phase_order[idx + 1]
        state.phase = next_phase
        state.step = PHASE_STEPS[next_phase][0]
        state.round = 1
        return False
    else:
        state.status = "done"
        return True


def advance_on_reject(state: TaskState):
    """Move to revise step after review rejection."""
    state.step = "revise"
    # round increments when we go back to review after revise


def advance_after_submit(state: TaskState):
    """After generate/execute/revise completes, move to review."""
    old_step = state.step
    state.step = "review"
    if old_step == "revise":
        state.round += 1


def advance_step(state: TaskState, approved: Optional[bool] = None) -> bool:
    """Advance state based on current step outcome.

    For review steps: approved=True -> next phase, approved=False -> revise
    For non-review steps: always -> review

    Returns True if task is complete.
    """
    if state.is_review:
        if approved:
            return advance_on_approve(state)
        else:
            advance_on_reject(state)
            return False
    else:
        old_step = state.step
        state.step = "review"
        if old_step == "revise":
            state.round += 1
        return False


# --- File management ---

def init_task(title: str, workdir: str = ".", workflow: str = DEFAULT_WORKFLOW) -> TaskState:
    """Initialize .task/ directory and return initial state."""
    workflow = normalize_workflow(workflow)
    task_dir = os.path.join(workdir, TASK_DIR)
    os.makedirs(os.path.join(task_dir, "artifacts", "design"), exist_ok=True)
    os.makedirs(os.path.join(task_dir, "artifacts", "implement"), exist_ok=True)
    os.makedirs(os.path.join(task_dir, "artifacts", "final-review"), exist_ok=True)
    os.makedirs(os.path.join(task_dir, "archive"), exist_ok=True)

    config = default_config(title, workflow)
    save_config(config, workdir)
    start_phase, start_step = workflow_start(workflow)

    state = TaskState({
        "task": title,
        "workflow": workflow,
        "created_at": datetime.now().isoformat(),
        "phase": start_phase,
        "step": start_step,
        "round": 1,
        "status": "running",
        "history": [],
    })
    save_state(state, workdir)
    return state


def artifact_path(state: TaskState, suffix: str = "", workdir: str = ".") -> str:
    """Get the path for the current step's artifact."""
    base = os.path.join(workdir, ARTIFACTS_DIR, state.phase)
    os.makedirs(base, exist_ok=True)

    if state.step == "generate":
        name = "plan.md"
    elif state.step == "execute":
        name = "execute-output.md"
    elif state.step == "review":
        name = f"review-{state.round}.md"
    elif state.step == "revise":
        name = f"revision-{state.round}.md"
    else:
        name = f"{state.step}-{state.round}.md"

    if suffix:
        name = f"{os.path.splitext(name)[0]}-{suffix}.md"

    return os.path.join(base, name)


def save_artifact(state: TaskState, content: str, workdir: str = ".") -> str:
    """Save artifact content and return the file path."""
    path = artifact_path(state, workdir=workdir)
    with open(path, "w") as f:
        f.write(content)
    return path


def latest_artifact(phase: str, workdir: str = ".") -> Optional[str]:
    """Get the content of the latest non-review artifact in a phase."""
    base = os.path.join(workdir, ARTIFACTS_DIR, phase)
    if not os.path.isdir(base):
        return None

    files = sorted(
        [
            f for f in os.listdir(base)
            if not f.startswith("review-")
        ],
        key=lambda f: os.path.getmtime(os.path.join(base, f)),
    )
    if not files:
        return None
    with open(os.path.join(base, files[-1]), "r") as f:
        return f.read()


def latest_review(phase: str, workdir: str = ".") -> Optional[str]:
    """Get the latest review content in a phase."""
    base = os.path.join(workdir, ARTIFACTS_DIR, phase)
    if not os.path.isdir(base):
        return None
    reviews = sorted(
        [f for f in os.listdir(base) if f.startswith("review-")],
        key=lambda f: os.path.getmtime(os.path.join(base, f)),
    )
    if not reviews:
        return None
    with open(os.path.join(base, reviews[-1]), "r") as f:
        return f.read()


def archive_task(workdir: str = "."):
    """Move current task to archive."""
    state = load_state(workdir)
    if not state:
        return

    timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    safe_name = state.task.replace("/", "_").replace(" ", "_")[:50]
    archive_name = f"{timestamp}_{safe_name}"
    archive_path = os.path.join(workdir, ARCHIVE_DIR, archive_name)

    os.makedirs(archive_path, exist_ok=True)

    # Copy state and config
    task_dir = os.path.join(workdir, TASK_DIR)
    for fname in ["state.json", "config.json"]:
        src = os.path.join(task_dir, fname)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(archive_path, fname))

    # Copy artifacts
    src_artifacts = os.path.join(task_dir, "artifacts")
    dst_artifacts = os.path.join(archive_path, "artifacts")
    if os.path.isdir(src_artifacts):
        shutil.copytree(src_artifacts, dst_artifacts)

    # Clean current artifacts (but keep archive)
    if os.path.isdir(src_artifacts):
        shutil.rmtree(src_artifacts)
    for fname in ["state.json"]:
        path = os.path.join(task_dir, fname)
        if os.path.exists(path):
            os.remove(path)

    return archive_path


def get_step_config(state: TaskState, workdir: str = ".") -> Optional[dict]:
    """Get the config for the current step."""
    config = load_config(workdir)
    if not config:
        return None
    phases = config.get("phases", {})
    phase_cfg = phases.get(state.phase, {})
    return phase_cfg.get(state.step)


def build_prompt(state: TaskState, workdir: str = ".") -> Optional[str]:
    """Build the prompt for the current step from template and context."""
    step_cfg = get_step_config(state, workdir)
    if not step_cfg:
        return None

    template = step_cfg.get("prompt_template", "{context}")

    # Gather context variables
    context_vars = {"context": "", "artifact": "", "review": ""}

    # For design.generate, context comes from a requirements file if it exists
    req_path = os.path.join(workdir, TASK_DIR, "requirements.md")
    if os.path.exists(req_path):
        with open(req_path, "r") as f:
            context_vars["context"] = f.read()
    else:
        context_vars["context"] = state.task

    # Latest artifact from current or context fallback phase
    art = latest_artifact(state.phase, workdir)
    if not art:
        for fallback_phase in PHASE_CONTEXT_FALLBACKS.get(state.phase, []):
            art = latest_artifact(fallback_phase, workdir)
            if art:
                break
    context_vars["artifact"] = art or ""

    # Latest review
    rev = latest_review(state.phase, workdir)
    context_vars["review"] = rev or ""

    return template.format(**context_vars)
