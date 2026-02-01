"""Pytest configuration and shared fixtures for integration tests."""

import asyncio
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config.settings import Settings, WorkerPoolConfig, SentryConfig, GithubConfig
from src.state.manager import StateManager
from src.state.schema import (
    Task,
    TaskPriority,
    TaskResult,
    TaskStatus,
    GlobalState,
)
from src.tasks.queue import TaskQueue
from src.worker.pool import WorkerPool, PoolConfig
from src.worker.worktree import WorktreeManager
from src.sentry.risk_detector import RiskDetector
from src.sentry.reviewer import SentryReviewer


@pytest.fixture(scope="session")
def event_loop():
    """Create event loop for async tests."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def temp_dir() -> Iterator[Path]:
    """Create a temporary directory for test data."""
    tmp = tempfile.mkdtemp(prefix="orchestrator_test_")
    yield Path(tmp)
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture
def git_repo(temp_dir: Path) -> Path:
    """Create a temporary git repository for testing."""
    repo_path = temp_dir / "repo"
    repo_path.mkdir(parents=True)

    # Initialize git repo with "main" as default branch
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )

    # Create initial file and commit
    (repo_path / "README.md").write_text("# Test Repo\n")
    subprocess.run(["git", "add", "."], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "Initial commit"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )

    return repo_path


@pytest.fixture
def state_path(temp_dir: Path) -> Path:
    """Create state file path."""
    state_dir = temp_dir / "state"
    state_dir.mkdir(parents=True)
    return state_dir / "global_state.json"


@pytest.fixture
async def state_manager(state_path: Path) -> AsyncIterator[StateManager]:
    """Create a state manager instance."""
    manager = StateManager(state_path)
    await manager.load()
    yield manager
    await manager.save()


@pytest.fixture
def settings(temp_dir: Path, git_repo: Path, state_path: Path) -> Settings:
    """Create test settings."""
    return Settings(
        workspace_path=git_repo,
        state_path=state_path,
        worktrees_dir=temp_dir / ".trees",
        gemini_api_key="test-api-key",
        worker_pool=WorkerPoolConfig(
            max_workers=2,
            task_timeout_seconds=30,
        ),
        sentry=SentryConfig(
            auto_pause_on_risk=True,
        ),
        github=GithubConfig(
            base_branch="main",
        ),
    )


@pytest.fixture
def worktree_manager(git_repo: Path, temp_dir: Path) -> WorktreeManager:
    """Create a worktree manager."""
    return WorktreeManager(
        repo_path=git_repo,
        worktrees_dir=temp_dir / ".trees",
    )


@pytest.fixture
def task_queue() -> TaskQueue:
    """Create an empty task queue."""
    return TaskQueue()


@pytest.fixture
def risk_detector() -> RiskDetector:
    """Create a risk detector with default patterns."""
    return RiskDetector()


@pytest.fixture
def sentry_reviewer(risk_detector: RiskDetector) -> SentryReviewer:
    """Create a sentry reviewer."""
    return SentryReviewer(risk_detector=risk_detector)


def create_test_task(
    task_id: str,
    title: str = "Test Task",
    description: str = "A test task",
    prompt: str = "Do something",
    priority: TaskPriority = TaskPriority.MEDIUM,
    depends_on: list[str] | None = None,
    target_files: list[str] | None = None,
) -> Task:
    """Factory function for creating test tasks."""
    return Task(
        id=task_id,
        title=title,
        description=description,
        prompt=prompt,
        priority=priority,
        depends_on=depends_on or [],
        target_files=target_files or [],
        status=TaskStatus.PENDING,
        created_at=datetime.utcnow(),
    )


def create_mock_task_result(
    status: TaskStatus = TaskStatus.COMPLETED,
    files_changed: list[str] | None = None,
    error: str | None = None,
    output: list[str] | None = None,
    commit_sha: str | None = None,
) -> TaskResult:
    """Factory function for creating mock task results."""
    return TaskResult(
        status=status,
        files_changed=files_changed or [],
        error=error,
        output=output or ["Task completed successfully"],
        commit_sha=commit_sha or "abc123",
        duration_seconds=1.5,
    )


class MockClaudeWorker:
    """Mock Claude worker for testing without actual CLI execution."""

    def __init__(
        self,
        worker_id: str,
        worktree_path: Path,
        result: TaskResult | None = None,
    ):
        self.worker_id = worker_id
        self.worktree_path = worktree_path
        self.output_lines = []
        self._paused = False
        self._cancelled = False
        self._on_output = None
        self._result = result or create_mock_task_result()

    def set_output_callback(self, callback):
        self._on_output = callback

    async def execute(self, prompt: str) -> TaskResult:
        """Mock execution that returns predefined result."""
        # Simulate some output
        for line in ["Starting task...", "Processing...", "Done."]:
            self.output_lines.append(line)
            if self._on_output:
                self._on_output(line)
        return self._result

    def pause(self):
        self._paused = True

    def resume(self):
        self._paused = False

    def cancel(self):
        self._cancelled = True

    @property
    def is_running(self) -> bool:
        return False

    @property
    def is_paused(self) -> bool:
        return self._paused


@pytest.fixture
def mock_claude_worker_factory():
    """Factory fixture for creating mock workers with custom results."""
    def _factory(
        worker_id: str,
        worktree_path: Path,
        result: TaskResult | None = None,
    ) -> MockClaudeWorker:
        return MockClaudeWorker(worker_id, worktree_path, result)
    return _factory


@pytest.fixture
def mock_gh_cli():
    """Mock gh CLI for testing without actual GitHub API calls."""
    with patch("subprocess.run") as mock_run:
        # Default successful response
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"number": 1, "title": "Test PR", "body": "", "state": "OPEN", '
                   '"headRefName": "test-branch", "baseRefName": "main", '
                   '"url": "https://github.com/test/repo/pull/1", '
                   '"author": {"login": "testuser"}, '
                   '"createdAt": "2024-01-01T00:00:00Z", '
                   '"updatedAt": "2024-01-01T00:00:00Z", "isDraft": false}',
            stderr="",
        )
        yield mock_run
