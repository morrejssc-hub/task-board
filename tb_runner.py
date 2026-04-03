"""Tool runner: headless invocation of claude, codex, pi with session support."""

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from typing import Tuple, Optional, Dict, List


# --- Session management ---

class SessionManager:
    """Track session IDs per (backend, phase) for conversation continuity.

    - claude: uses --session-id on first call, --resume on subsequent calls
    - pi: uses --session <path> to pin to a session file, -c to continue
    - codex: no non-interactive session support; context is injected into prompt
    """

    def __init__(self, session_file: str = ".task/sessions.json"):
        self.session_file = session_file
        self.sessions: Dict[str, dict] = {}  # key: "backend:phase"
        self._load()

    def _load(self):
        if os.path.exists(self.session_file):
            with open(self.session_file, "r") as f:
                self.sessions = json.load(f)

    def _save(self):
        os.makedirs(os.path.dirname(self.session_file), exist_ok=True)
        with open(self.session_file, "w") as f:
            json.dump(self.sessions, f, indent=2, ensure_ascii=False)

    def get(self, backend: str, phase: str) -> Optional[dict]:
        return self.sessions.get(f"{backend}:{phase}")

    def set(self, backend: str, phase: str, info: dict):
        self.sessions[f"{backend}:{phase}"] = info
        self._save()

    def clear(self, backend: str, phase: str):
        key = f"{backend}:{phase}"
        if key in self.sessions:
            del self.sessions[key]
            self._save()


# --- Backend command builders ---

def _build_claude_cmd(
    prompt: str, workdir: str,
    system_prompt: Optional[str] = None,
    session_info: Optional[dict] = None,
) -> list:
    cmd = ["claude", "-p", "--output-format", "json"]
    if system_prompt:
        cmd += ["--system-prompt", system_prompt]

    if session_info:
        # Continue existing session
        session_id = session_info.get("session_id")
        if session_id:
            cmd += ["--resume", session_id]
    else:
        # First call: let claude auto-assign session ID (we'll parse it from output)
        pass

    cmd.append(prompt)
    return cmd


def _build_codex_cmd(
    prompt: str, workdir: str,
    system_prompt: Optional[str] = None,
    session_info: Optional[dict] = None,
    history: Optional[List[dict]] = None,
) -> list:
    cmd = ["codex", "exec", "--full-auto", "-C", workdir]

    # Codex has no non-interactive session resume.
    # Inject conversation history into the prompt for context.
    context_parts = []
    if system_prompt:
        context_parts.append(system_prompt)
    if history:
        context_parts.append("=== Previous conversation context ===")
        for entry in history[-6:]:  # last 6 exchanges to keep prompt reasonable
            role = entry.get("role", "?")
            content = entry.get("content", "")
            # Truncate long entries
            if len(content) > 2000:
                content = content[:2000] + "\n... (truncated)"
            context_parts.append(f"[{role}]: {content}")
        context_parts.append("=== Current task ===")
    context_parts.append(prompt)

    cmd.append("\n\n".join(context_parts))
    return cmd


def _build_pi_cmd(
    prompt: str, workdir: str,
    system_prompt: Optional[str] = None,
    session_info: Optional[dict] = None,
) -> list:
    cmd = ["pi", "-p"]
    if system_prompt:
        cmd += ["--system-prompt", system_prompt]

    if session_info:
        session_path = session_info.get("session_path")
        if session_path and os.path.exists(session_path):
            cmd += ["--session", session_path]
            cmd.append("-c")  # continue flag when using specific session
    # else: first call, pi auto-creates session

    cmd.append(prompt)
    return cmd


# --- Output parsing ---

def _extract_text(raw_output: str, backend: str) -> str:
    """Extract plain text from tool output."""
    if backend == "claude":
        try:
            data = json.loads(raw_output)
            if isinstance(data, dict) and "result" in data:
                return data["result"]
        except (json.JSONDecodeError, KeyError):
            pass
    elif backend == "codex":
        # codex exec outputs a session log; extract the last assistant message
        lines = raw_output.strip().splitlines()
        # The actual response is typically the last non-metadata line(s)
        # Filter out lines like "session id:", "tokens used", "reasoning summaries:"
        content_lines = []
        skip_patterns = {"session id:", "tokens used", "reasoning summar", "--------", "user", "codex"}
        for line in lines:
            stripped = line.strip().lower()
            if any(stripped.startswith(p) for p in skip_patterns):
                continue
            if re.match(r"^[\d,]+$", stripped):  # token count line
                continue
            content_lines.append(line)
        return "\n".join(content_lines).strip()
    return raw_output.strip()


def _extract_claude_session_id(raw_output: str) -> Optional[str]:
    """Extract session ID from claude JSON output."""
    try:
        data = json.loads(raw_output)
        if isinstance(data, dict):
            return data.get("session_id")
    except (json.JSONDecodeError, KeyError):
        pass
    return None


def _find_pi_session_path(workdir: str) -> Optional[str]:
    """Find the most recent pi session file for a workdir."""
    # Pi stores sessions in ~/.pi/agent/sessions/<encoded-path>/
    safe_path = os.path.abspath(workdir).replace("/", "-").strip("-") + "--"
    session_dir = os.path.expanduser(f"~/.pi/agent/sessions/{safe_path}")
    if not os.path.isdir(session_dir):
        return None
    files = sorted(
        [f for f in os.listdir(session_dir) if f.endswith(".jsonl")],
        key=lambda f: os.path.getmtime(os.path.join(session_dir, f)),
        reverse=True,
    )
    return os.path.join(session_dir, files[0]) if files else None


def parse_review_result(text: str) -> Tuple[str, str]:
    """Parse review output. Returns (verdict, details).

    verdict is 'approve', 'reject', or 'unknown'.
    """
    lines = text.strip().splitlines()
    if not lines:
        return "unknown", ""

    first = lines[0].strip().upper()
    details = "\n".join(lines[1:]).strip()

    if "APPROVE" in first:
        return "approve", details
    elif "REJECT" in first:
        return "reject", details
    else:
        for line in lines[:5]:
            upper = line.strip().upper()
            if upper.startswith("APPROVE"):
                return "approve", text
            if upper.startswith("REJECT"):
                return "reject", text
        return "unknown", text


REVIEW_SYSTEM_PROMPT = (
    "You are a code/design reviewer. After your review, you MUST start your response "
    "with exactly one word on its own line: APPROVE or REJECT. "
    "Then provide your detailed feedback on subsequent lines."
)


def _stream_reader(stream, stream_name: str, sink: List[str], output_queue: "queue.Queue[tuple[str, str]]"):
    """Continuously read a process stream into a buffer and queue."""
    try:
        for line in iter(stream.readline, ""):
            sink.append(line)
            output_queue.put((stream_name, line))
    finally:
        stream.close()


def _drain_output_queue(
    output_queue: "queue.Queue[tuple[str, str]]",
    on_output: Optional[callable],
):
    while True:
        try:
            stream_name, line = output_queue.get_nowait()
        except queue.Empty:
            return

        if on_output:
            if stream_name == "stderr":
                on_output(f"[stderr] {line}")
            else:
                on_output(line)


def _terminate_process(proc: subprocess.Popen, grace_period: float = 2.0):
    """Terminate a subprocess, escalating to kill if needed."""
    if proc.poll() is not None:
        return

    proc.terminate()
    deadline = time.monotonic() + grace_period
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)

    if proc.poll() is None:
        proc.kill()


# --- Main run function ---

def run_tool(
    backend: str,
    prompt: str,
    workdir: str,
    phase: str = "",
    is_review: bool = False,
    timeout: int = 600,
    on_output: Optional[callable] = None,
    on_process_start: Optional[callable] = None,
    session_mgr: Optional[SessionManager] = None,
    history: Optional[List[dict]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[bool, str, Optional[str]]:
    """Run a tool and return (success, output_text, error_message).

    If is_review, also parses approve/reject from output.
    For review steps, returns (True, output, None) on approve,
    (False, output, None) on reject, (False, "", error) on failure.
    For non-review steps, returns (True, output, None) on success.

    Session continuity:
    - claude: tracked via session_id in sessions.json
    - pi: tracked via session file path
    - codex: history injected into prompt (no native session support)
    """
    if backend not in ("claude", "codex", "pi"):
        return False, "", f"Unknown backend: {backend}"

    if not shutil.which(backend):
        return False, "", f"Tool not found: {backend}"

    system_prompt = REVIEW_SYSTEM_PROMPT if is_review else None
    session_info = session_mgr.get(backend, phase) if session_mgr and phase else None

    # Build command
    if backend == "claude":
        cmd = _build_claude_cmd(prompt, workdir, system_prompt, session_info)
    elif backend == "codex":
        cmd = _build_codex_cmd(prompt, workdir, system_prompt, session_info, history)
    elif backend == "pi":
        cmd = _build_pi_cmd(prompt, workdir, system_prompt, session_info)

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=workdir,
            text=True,
            bufsize=1,
            env={**os.environ, "NO_COLOR": "1"},
        )

        if on_process_start:
            try:
                on_process_start(proc.pid, cmd)
            except Exception:
                pass

        output_lines: List[str] = []
        stderr_lines: List[str] = []
        output_queue: "queue.Queue[tuple[str, str]]" = queue.Queue()
        reader_threads = []

        if proc.stdout:
            reader_threads.append(
                threading.Thread(
                    target=_stream_reader,
                    args=(proc.stdout, "stdout", output_lines, output_queue),
                    daemon=True,
                )
            )
        if proc.stderr:
            reader_threads.append(
                threading.Thread(
                    target=_stream_reader,
                    args=(proc.stderr, "stderr", stderr_lines, output_queue),
                    daemon=True,
                )
            )

        for reader in reader_threads:
            reader.start()

        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            _drain_output_queue(output_queue, on_output)

            if cancel_event and cancel_event.is_set():
                _terminate_process(proc)
                for reader in reader_threads:
                    reader.join(timeout=0.5)
                _drain_output_queue(output_queue, on_output)
                raw_output = "".join(output_lines)
                return False, raw_output, "Cancelled by user"

            if time.monotonic() >= deadline:
                _terminate_process(proc)
                for reader in reader_threads:
                    reader.join(timeout=0.5)
                _drain_output_queue(output_queue, on_output)
                return False, "".join(output_lines), f"Timeout after {timeout}s"

            time.sleep(0.05)

        for reader in reader_threads:
            reader.join(timeout=0.5)

        _drain_output_queue(output_queue, on_output)

        raw_output = "".join(output_lines)
        stderr = "".join(stderr_lines)

        if proc.returncode != 0:
            return False, raw_output, f"Exit code {proc.returncode}: {stderr[:500]}"

        # Update session tracking
        if session_mgr and phase:
            if backend == "claude":
                sid = _extract_claude_session_id(raw_output)
                if sid:
                    session_mgr.set(backend, phase, {"session_id": sid})
            elif backend == "pi":
                spath = _find_pi_session_path(workdir)
                if spath:
                    session_mgr.set(backend, phase, {"session_path": spath})

        text = _extract_text(raw_output, backend)

        if is_review:
            verdict, details = parse_review_result(text)
            if verdict == "approve":
                return True, text, None
            elif verdict == "reject":
                return False, text, None
            else:
                return False, text, "Could not parse review verdict (APPROVE/REJECT)"
        else:
            return True, text, None

    except FileNotFoundError:
        return False, "", f"Command not found: {cmd[0]}"
    except Exception as e:
        return False, "", str(e)
