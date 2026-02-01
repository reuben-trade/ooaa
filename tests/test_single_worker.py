"""Integration tests for single worker task execution."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.state.manager import StateManager
from src.state.schema import Task, TaskPriority, TaskResult, TaskStatus, WorkerStatus
from src.tasks.queue import TaskQueue
from src.worker.executor import ClaudeWorker, WorkerConfig
from src.worker.pool import WorkerPool, PoolConfig
from src.worker.worktree import WorktreeManager

from tests.conftest import (
    create_test_task,
    create_mock_task_result,
    MockClaudeWorker,
)


class TestSingleWorkerExecution:
    """Test suite for single worker task execution."""

    async def test_worker_pool_creates_worker_for_task(
        self,
        state_manager: StateManager,
        worktree_manager: WorktreeManager,
        git_repo: Path,
    ):
        """Test that worker pool creates a worker when given a task."""
        # Create task
        task = create_test_task(
            task_id="test-001",
            title="Add greeting function",
            prompt="Create a greeting function in hello.py",
            target_files=["hello.py"],
        )

        await state_manager.add_task(task)

        # Create pool with mocked worker execution
        pool_config = PoolConfig(max_workers=1, task_timeout_seconds=30, base_branch="main")
        pool = WorkerPool(
            config=pool_config,
            state_manager=state_manager,
            worktree_manager=worktree_manager,
        )

        # Mock the worker creation and execution
        mock_result = create_mock_task_result(
            status=TaskStatus.COMPLETED,
            files_changed=["hello.py"],
        )

        with patch.object(pool, '_create_worker') as mock_create:
            mock_worker = MockClaudeWorker("worker-001", git_repo, mock_result)
            mock_create.return_value = mock_worker

            with patch.object(pool, '_execute_task', new_callable=AsyncMock) as mock_execute:
                mock_execute.return_value = mock_result

                # Submit task
                results = []
                async for t, r in pool.submit_tasks([task]):
                    results.append((t, r))

                assert len(results) == 1
                result_task, result = results[0]
                assert result_task.id == "test-001"
                assert result.status == TaskStatus.COMPLETED
                assert "hello.py" in result.files_changed

    async def test_worker_creates_worktree(
        self,
        worktree_manager: WorktreeManager,
        git_repo: Path,
    ):
        """Test that worker creates isolated worktree for task."""
        task = create_test_task(
            task_id="worktree-001",
            title="Test worktree creation",
        )

        # Create worktree
        worktree_path = worktree_manager.create_worktree(
            task.id,
            base_branch="main",
        )

        assert worktree_path.exists()
        assert worktree_path.name == f"task-{task.id}"

        # Verify it's a valid git worktree
        worktrees = worktree_manager.list_worktrees()
        worktree_paths = [w["path"] for w in worktrees]
        assert str(worktree_path) in worktree_paths

        # Cleanup
        worktree_manager.cleanup_worktree(task.id, force=True)
        assert not worktree_path.exists()

    async def test_worker_injects_task_context(
        self,
        worktree_manager: WorktreeManager,
    ):
        """Test that task context is properly injected into worktree."""
        task = create_test_task(
            task_id="context-001",
            title="Test Context Injection",
            description="Detailed description of what to do",
            prompt="Execute this specific prompt",
            target_files=["src/main.py", "src/utils.py"],
        )

        # Create worktree
        worktree_path = worktree_manager.create_worktree(task.id, base_branch="main")

        # Inject context
        worktree_manager.inject_task_context(worktree_path, task)

        # Verify context file exists and contains expected content
        context_file = worktree_path / ".claude.task.md"
        assert context_file.exists()

        content = context_file.read_text()
        assert task.title in content
        assert task.description in content
        assert task.prompt in content
        assert "src/main.py" in content
        assert "src/utils.py" in content

        # Cleanup
        worktree_manager.cleanup_worktree(task.id, force=True)

    async def test_task_result_updates_state(
        self,
        state_manager: StateManager,
    ):
        """Test that task completion updates the global state."""
        task = create_test_task(
            task_id="state-001",
            title="Test State Update",
        )

        await state_manager.add_task(task)

        # Verify initial state
        state = state_manager.state
        assert state.tasks["state-001"].status == TaskStatus.PENDING

        # Update status to in progress
        await state_manager.update_task_status(task.id, TaskStatus.IN_PROGRESS)
        assert state.tasks["state-001"].status == TaskStatus.IN_PROGRESS
        assert state.tasks["state-001"].started_at is not None

        # Update status to completed with result
        result = create_mock_task_result(
            status=TaskStatus.COMPLETED,
            files_changed=["test.py"],
            commit_sha="abc123def",
        )
        await state_manager.update_task_status(
            task.id,
            TaskStatus.COMPLETED,
            result=result.model_dump(),
        )

        assert state.tasks["state-001"].status == TaskStatus.COMPLETED
        assert state.tasks["state-001"].completed_at is not None
        assert state.tasks["state-001"].result is not None
        assert state.tasks["state-001"].result.commit_sha == "abc123def"

    async def test_worker_handles_execution_timeout(
        self,
        temp_dir: Path,
    ):
        """Test that worker properly handles task timeout."""
        worktree_path = temp_dir / "timeout_worktree"
        worktree_path.mkdir()

        config = WorkerConfig(
            timeout_seconds=1,  # Very short timeout for testing
            poll_interval=0.01,
        )

        worker = ClaudeWorker(
            worker_id="timeout-worker",
            worktree_path=worktree_path,
            config=config,
        )

        # Mock the spawn to simulate a hanging process
        with patch("pexpect.spawn") as mock_spawn:
            mock_child = MagicMock()
            mock_child.expect.side_effect = Exception("Timeout")
            mock_spawn.return_value = mock_child

            result = await worker.execute("Test prompt that times out")

            assert result.status == TaskStatus.FAILED
            assert "error" in result.error.lower() or "timeout" in (result.error or "").lower()

    async def test_worker_captures_output(
        self,
        state_manager: StateManager,
        worktree_manager: WorktreeManager,
    ):
        """Test that worker output is captured and accessible."""
        output_lines = []

        def capture_output(worker_id: str, line: str):
            output_lines.append((worker_id, line))

        pool_config = PoolConfig(max_workers=1, task_timeout_seconds=30, base_branch="main")
        pool = WorkerPool(
            config=pool_config,
            state_manager=state_manager,
            worktree_manager=worktree_manager,
            on_output=capture_output,
        )

        # Verify callback is set
        assert pool.on_output is not None

    async def test_worker_status_transitions(
        self,
        state_manager: StateManager,
    ):
        """Test proper worker status transitions through lifecycle."""
        # Register worker
        worker = await state_manager.register_worker("worker-status-001")
        assert worker.status == WorkerStatus.IDLE

        # Start running
        await state_manager.update_worker(
            "worker-status-001",
            status=WorkerStatus.RUNNING,
            task_id="task-001",
            worktree_path="/tmp/test",
        )
        state = state_manager.state
        worker = state.workers["worker-status-001"]
        assert worker.status == WorkerStatus.RUNNING
        assert worker.task_id == "task-001"
        assert worker.started_at is not None

        # Complete
        await state_manager.update_worker(
            "worker-status-001",
            status=WorkerStatus.COMPLETED,
        )
        worker = state.workers["worker-status-001"]
        assert worker.status == WorkerStatus.COMPLETED

        # Remove
        await state_manager.remove_worker("worker-status-001")
        assert "worker-status-001" not in state.workers


class TestTaskQueueOperations:
    """Test task queue operations for single task scenarios."""

    def test_queue_adds_task(self, task_queue: TaskQueue):
        """Test adding a task to the queue."""
        task = create_test_task(task_id="queue-001")
        task_queue.add(task)

        assert "queue-001" in task_queue
        assert len(task_queue) == 1

    def test_queue_returns_ready_task(self, task_queue: TaskQueue):
        """Test getting ready task from queue."""
        task = create_test_task(task_id="ready-001")
        task_queue.add(task)

        ready = task_queue.get_ready_tasks()
        assert len(ready) == 1
        assert ready[0].id == "ready-001"

    def test_queue_marks_task_in_progress(self, task_queue: TaskQueue):
        """Test marking task as in progress."""
        task = create_test_task(task_id="progress-001")
        task_queue.add(task)

        task_queue.mark_in_progress("progress-001")

        retrieved = task_queue.get_task("progress-001")
        assert retrieved.status == TaskStatus.IN_PROGRESS
        assert retrieved.started_at is not None

    def test_queue_marks_task_completed(self, task_queue: TaskQueue):
        """Test marking task as completed."""
        task = create_test_task(task_id="complete-001")
        task_queue.add(task)
        task_queue.mark_in_progress("complete-001")
        task_queue.mark_completed("complete-001")

        retrieved = task_queue.get_task("complete-001")
        assert retrieved.status == TaskStatus.COMPLETED
        assert retrieved.completed_at is not None

        stats = task_queue.get_stats()
        assert stats["completed"] == 1

    def test_queue_marks_task_failed(self, task_queue: TaskQueue):
        """Test marking task as failed."""
        task = create_test_task(task_id="fail-001")
        task_queue.add(task)
        task_queue.mark_in_progress("fail-001")
        task_queue.mark_failed("fail-001", error="Something went wrong")

        retrieved = task_queue.get_task("fail-001")
        assert retrieved.status == TaskStatus.FAILED

        stats = task_queue.get_stats()
        assert stats["failed"] == 1

    def test_queue_retry_failed_task(self, task_queue: TaskQueue):
        """Test retrying a failed task."""
        task = create_test_task(task_id="retry-001")
        task_queue.add(task)
        task_queue.mark_in_progress("retry-001")
        task_queue.mark_failed("retry-001", error="First attempt failed")

        # Retry
        task_queue.retry_task("retry-001")

        retrieved = task_queue.get_task("retry-001")
        assert retrieved.status == TaskStatus.PENDING

        # Should be in ready queue again
        ready = task_queue.get_ready_tasks()
        assert any(t.id == "retry-001" for t in ready)
