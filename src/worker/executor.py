"""Claude Code subprocess executor using pexpect/PTY."""

import asyncio
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Callable, Optional

import pexpect
import structlog

from src.state.schema import TaskResult, TaskStatus

logger = structlog.get_logger()


@dataclass
class WorkerConfig:
    """Configuration for a Claude Code worker."""

    timeout_seconds: int = 600  # 10 minute default timeout
    max_output_lines: int = 10000
    poll_interval: float = 0.1
    output_format: str = "stream-json"


@dataclass
class OutputLine:
    """A single line of output from Claude Code."""

    content: str
    timestamp: float = field(default_factory=time.time)
    is_error: bool = False


class ClaudeWorker:
    """
    Executes tasks using Claude Code CLI via pexpect/PTY.

    Uses your locally authenticated Claude Max subscription.
    """

    def __init__(
        self,
        worker_id: str,
        worktree_path: Path,
        config: Optional[WorkerConfig] = None,
    ):
        self.worker_id = worker_id
        self.worktree_path = worktree_path
        self.config = config or WorkerConfig()
        self.child: Optional[pexpect.spawn] = None
        self.output_lines: list[OutputLine] = []
        self._paused = False
        self._cancelled = False
        self._on_output: Optional[Callable[[str], None]] = None

    def set_output_callback(self, callback: Callable[[str], None]) -> None:
        """Set callback for real-time output streaming."""
        self._on_output = callback

    async def execute(self, prompt: str) -> TaskResult:
        """
        Execute a task with the given prompt.

        Returns TaskResult with status, output, and any errors.
        """
        logger.info(
            "Starting task execution",
            worker_id=self.worker_id,
            worktree=str(self.worktree_path),
        )

        # Build command
        cmd = self._build_command(prompt)

        # Spawn process with PTY
        try:
            self.child = pexpect.spawn(
                cmd,
                cwd=str(self.worktree_path),
                encoding="utf-8",
                timeout=self.config.timeout_seconds,
                env=self._build_env(),
            )
        except Exception as e:
            logger.error("Failed to spawn Claude Code", error=str(e))
            return TaskResult(
                status=TaskStatus.FAILED,
                error=f"Failed to spawn process: {e}",
            )

        # Process output
        start_time = time.time()
        try:
            async for line in self._read_output():
                self.output_lines.append(OutputLine(content=line))
                if self._on_output:
                    self._on_output(line)

                # Check for cancellation
                if self._cancelled:
                    self.child.terminate(force=True)
                    return TaskResult(
                        status=TaskStatus.FAILED,
                        error="Task cancelled by user",
                        output=[ol.content for ol in self.output_lines],
                    )

                # Handle pause
                while self._paused and not self._cancelled:
                    await asyncio.sleep(0.5)

        except pexpect.TIMEOUT:
            logger.error("Task timed out", worker_id=self.worker_id)
            return TaskResult(
                status=TaskStatus.FAILED,
                error=f"Task timed out after {self.config.timeout_seconds}s",
                output=[ol.content for ol in self.output_lines],
            )
        except pexpect.EOF:
            # Normal completion
            pass
        except Exception as e:
            logger.error("Task execution failed", error=str(e))
            return TaskResult(
                status=TaskStatus.FAILED,
                error=str(e),
                output=[ol.content for ol in self.output_lines],
            )
        finally:
            if self.child:
                self.child.close()

        duration = time.time() - start_time

        # Parse results
        return self._parse_result(duration)

    def _build_command(self, prompt: str) -> str:
        """Build the claude command string."""
        # Escape the prompt for shell
        escaped_prompt = prompt.replace("'", "'\\''")

        cmd_parts = [
            "claude",
            "--dangerously-skip-permissions",
            "-p",
            f"'{escaped_prompt}'",
            "--output-format",
            self.config.output_format,
        ]
        return " ".join(cmd_parts)

    def _build_env(self) -> dict:
        """Build environment variables for the subprocess."""
        import os

        env = os.environ.copy()
        # Ensure we're using the right terminal
        env["TERM"] = "xterm-256color"
        return env

    async def _read_output(self) -> AsyncIterator[str]:
        """Read output from the child process."""
        while True:
            try:
                # Non-blocking read with small timeout
                index = self.child.expect(
                    ["\r\n", "\n", pexpect.EOF, pexpect.TIMEOUT],
                    timeout=self.config.poll_interval,
                )

                if index in (0, 1):  # Got a line
                    line = self.child.before or ""
                    if line.strip():
                        yield line
                elif index == 2:  # EOF
                    # Get any remaining output
                    if self.child.before:
                        yield self.child.before
                    break
                # index == 3 is TIMEOUT, continue loop

            except pexpect.EOF:
                break
            except pexpect.TIMEOUT:
                continue

            # Small async yield to allow other tasks
            await asyncio.sleep(0)

    def _parse_result(self, duration: float) -> TaskResult:
        """Parse output to build TaskResult."""
        output_text = [ol.content for ol in self.output_lines]

        # Check for error patterns
        error = None
        for line in output_text[-50:]:  # Check last 50 lines for errors
            if "error:" in line.lower() or "failed:" in line.lower():
                error = line
                break

        # Extract files changed from git operations
        files_changed = self._extract_files_changed(output_text)

        # Extract commit SHA if present
        commit_sha = self._extract_commit_sha(output_text)

        # Determine status
        if error:
            status = TaskStatus.FAILED
        elif self._cancelled:
            status = TaskStatus.FAILED
        else:
            status = TaskStatus.COMPLETED

        return TaskResult(
            status=status,
            output=output_text,
            files_changed=files_changed,
            error=error,
            commit_sha=commit_sha,
            duration_seconds=duration,
        )

    def _extract_files_changed(self, output: list[str]) -> list[str]:
        """Extract changed file paths from output."""
        files = set()
        patterns = [
            r"modified:\s+(.+)",
            r"new file:\s+(.+)",
            r"deleted:\s+(.+)",
            r"create mode \d+ (.+)",
        ]
        for line in output:
            for pattern in patterns:
                match = re.search(pattern, line)
                if match:
                    files.add(match.group(1).strip())
        return list(files)

    def _extract_commit_sha(self, output: list[str]) -> Optional[str]:
        """Extract commit SHA from output."""
        for line in output:
            match = re.search(r"\[[\w-]+\s+([a-f0-9]{7,40})\]", line)
            if match:
                return match.group(1)
        return None

    def pause(self) -> None:
        """Pause the worker (stops processing output)."""
        self._paused = True
        logger.info("Worker paused", worker_id=self.worker_id)

    def resume(self) -> None:
        """Resume the worker."""
        self._paused = False
        logger.info("Worker resumed", worker_id=self.worker_id)

    def cancel(self) -> None:
        """Cancel the current task."""
        self._cancelled = True
        if self.child and self.child.isalive():
            self.child.terminate(force=True)
        logger.info("Worker cancelled", worker_id=self.worker_id)

    def get_output(self) -> list[str]:
        """Get all output lines."""
        return [ol.content for ol in self.output_lines]

    def get_last_output(self, n: int = 10) -> list[str]:
        """Get last n output lines."""
        return [ol.content for ol in self.output_lines[-n:]]

    @property
    def is_running(self) -> bool:
        """Check if the worker is currently running."""
        return self.child is not None and self.child.isalive()

    @property
    def is_paused(self) -> bool:
        """Check if the worker is paused."""
        return self._paused
