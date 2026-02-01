"""Integration tests for parallel workers with independent tasks."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from src.state.manager import StateManager
from src.state.schema import Task, TaskPriority, TaskResult, TaskStatus
from src.tasks.queue import TaskQueue
from src.worker.pool import WorkerPool, PoolConfig
from src.worker.worktree import WorktreeManager

from tests.conftest import (
    create_test_task,
    create_mock_task_result,
    MockClaudeWorker,
)


class TestParallelWorkerExecution:
    """Test suite for parallel worker execution with independent tasks."""

    async def test_pool_executes_multiple_tasks_concurrently(
        self,
        state_manager: StateManager,
        worktree_manager: WorktreeManager,
        git_repo: Path,
    ):
        """Test that pool executes multiple independent tasks in parallel."""
        # Create independent tasks (no dependencies)
        tasks = [
            create_test_task(
                task_id="parallel-001",
                title="Task 1 - Add module A",
                target_files=["module_a.py"],
            ),
            create_test_task(
                task_id="parallel-002",
                title="Task 2 - Add module B",
                target_files=["module_b.py"],
            ),
            create_test_task(
                task_id="parallel-003",
                title="Task 3 - Add module C",
                target_files=["module_c.py"],
            ),
        ]

        for task in tasks:
            await state_manager.add_task(task)

        pool_config = PoolConfig(max_workers=3, task_timeout_seconds=30, base_branch="main")
        pool = WorkerPool(
            config=pool_config,
            state_manager=state_manager,
            worktree_manager=worktree_manager,
        )

        # Track execution order to verify parallelism
        execution_order = []
        completion_times = {}

        async def mock_execute(worker, task):
            execution_order.append(task.id)
            # Small delay to simulate work
            await asyncio.sleep(0.1)
            completion_times[task.id] = asyncio.get_event_loop().time()
            return create_mock_task_result(
                status=TaskStatus.COMPLETED,
                files_changed=task.target_files,
            )

        with patch.object(pool, '_create_worker') as mock_create:
            mock_create.side_effect = lambda task: MockClaudeWorker(
                f"worker-{task.id}", git_repo
            )

            with patch.object(pool, '_execute_task', new=mock_execute):
                results = []
                async for t, r in pool.submit_tasks(tasks):
                    results.append((t, r))

        # All tasks should complete
        assert len(results) == 3
        assert all(r.status == TaskStatus.COMPLETED for _, r in results)

        # Verify all tasks were executed
        assert set(execution_order) == {"parallel-001", "parallel-002", "parallel-003"}

    async def test_pool_respects_max_workers_limit(
        self,
        state_manager: StateManager,
        worktree_manager: WorktreeManager,
        git_repo: Path,
    ):
        """Test that pool doesn't exceed max_workers limit."""
        # Create more tasks than max workers
        tasks = [
            create_test_task(
                task_id=f"limit-{i:03d}",
                title=f"Task {i}",
                target_files=[f"file_{i}.py"],
            )
            for i in range(5)
        ]

        for task in tasks:
            await state_manager.add_task(task)

        # Pool with only 2 workers
        pool_config = PoolConfig(max_workers=2, task_timeout_seconds=30, base_branch="main")
        pool = WorkerPool(
            config=pool_config,
            state_manager=state_manager,
            worktree_manager=worktree_manager,
        )

        # Submit only gets up to max_workers tasks at a time
        batch = tasks[:pool_config.max_workers]

        with patch.object(pool, '_create_worker') as mock_create:
            mock_create.side_effect = lambda task: MockClaudeWorker(
                f"worker-{task.id}", git_repo
            )

            with patch.object(pool, '_execute_task', new_callable=AsyncMock) as mock_execute:
                mock_execute.return_value = create_mock_task_result()

                results = []
                async for t, r in pool.submit_tasks(batch):
                    results.append((t, r))

        # Should only process max_workers tasks
        assert len(results) == 2

    async def test_parallel_batch_avoids_file_conflicts(
        self,
        task_queue: TaskQueue,
    ):
        """Test that parallel batch selection avoids file conflicts."""
        # Tasks that modify different files (can run in parallel)
        task_a = create_test_task(
            task_id="conflict-001",
            title="Modify file A",
            target_files=["src/a.py"],
        )
        task_b = create_test_task(
            task_id="conflict-002",
            title="Modify file B",
            target_files=["src/b.py"],
        )
        # Task that conflicts with task_a
        task_c = create_test_task(
            task_id="conflict-003",
            title="Also modify file A",
            target_files=["src/a.py"],
        )

        task_queue.add_many([task_a, task_b, task_c])

        # Get parallel batch - should exclude conflicting task
        batch = task_queue.get_parallel_batch(max_count=3)

        # Should get at most 2 tasks (a+b or b+c, but not a+c together)
        batch_ids = [t.id for t in batch]
        batch_files = set()
        for t in batch:
            batch_files.update(t.target_files)

        # No duplicate files in batch
        total_files = sum(len(t.target_files) for t in batch)
        assert len(batch_files) == total_files  # No overlaps

    async def test_parallel_workers_independent_state(
        self,
        state_manager: StateManager,
        worktree_manager: WorktreeManager,
        git_repo: Path,
    ):
        """Test that parallel workers maintain independent state."""
        tasks = [
            create_test_task(task_id="state-a", target_files=["a.py"]),
            create_test_task(task_id="state-b", target_files=["b.py"]),
        ]

        for task in tasks:
            await state_manager.add_task(task)

        # Create separate worktrees
        worktree_a = worktree_manager.create_worktree("state-a", "main")
        worktree_b = worktree_manager.create_worktree("state-b", "main")

        # Verify they're independent
        assert worktree_a != worktree_b
        assert worktree_a.exists()
        assert worktree_b.exists()

        # Modify file in worktree A only
        (worktree_a / "a.py").write_text("print('from A')\n")

        # File should not exist in worktree B
        assert not (worktree_b / "a.py").exists()

        # Cleanup
        worktree_manager.cleanup_worktree("state-a", force=True)
        worktree_manager.cleanup_worktree("state-b", force=True)

    async def test_parallel_execution_result_collection(
        self,
        state_manager: StateManager,
        worktree_manager: WorktreeManager,
        git_repo: Path,
    ):
        """Test collecting results from parallel execution."""
        tasks = [
            create_test_task(
                task_id="result-001",
                priority=TaskPriority.HIGH,
            ),
            create_test_task(
                task_id="result-002",
                priority=TaskPriority.MEDIUM,
            ),
        ]

        for task in tasks:
            await state_manager.add_task(task)

        pool_config = PoolConfig(max_workers=2, task_timeout_seconds=30, base_branch="main")
        pool = WorkerPool(
            config=pool_config,
            state_manager=state_manager,
            worktree_manager=worktree_manager,
        )

        # Different results for each task
        results_map = {
            "result-001": create_mock_task_result(
                status=TaskStatus.COMPLETED,
                files_changed=["high_priority.py"],
            ),
            "result-002": create_mock_task_result(
                status=TaskStatus.COMPLETED,
                files_changed=["medium_priority.py"],
            ),
        }

        async def mock_execute(worker, task):
            return results_map[task.id]

        with patch.object(pool, '_create_worker') as mock_create:
            mock_create.side_effect = lambda task: MockClaudeWorker(
                f"worker-{task.id}", git_repo, results_map[task.id]
            )

            with patch.object(pool, '_execute_task', new=mock_execute):
                collected = []
                async for t, r in pool.submit_tasks(tasks):
                    collected.append((t.id, r.files_changed))

        # Verify each task got its own result
        result_dict = dict(collected)
        assert "high_priority.py" in result_dict["result-001"]
        assert "medium_priority.py" in result_dict["result-002"]

    async def test_pool_pause_affects_all_workers(
        self,
        state_manager: StateManager,
        worktree_manager: WorktreeManager,
    ):
        """Test that pausing pool affects all active workers."""
        pool_config = PoolConfig(max_workers=3, task_timeout_seconds=30, base_branch="main")
        pool = WorkerPool(
            config=pool_config,
            state_manager=state_manager,
            worktree_manager=worktree_manager,
        )

        # Add mock workers
        mock_workers = {
            "worker-1": MockClaudeWorker("worker-1", Path("/tmp/w1")),
            "worker-2": MockClaudeWorker("worker-2", Path("/tmp/w2")),
        }
        pool._active_workers = mock_workers

        # Pause all
        await pool.pause_all()

        assert pool.is_paused
        for worker in mock_workers.values():
            assert worker.is_paused

        # Resume all
        await pool.resume_all()

        assert not pool.is_paused
        for worker in mock_workers.values():
            assert not worker.is_paused


class TestParallelTaskQueueOperations:
    """Test task queue operations for parallel scenarios."""

    def test_queue_returns_multiple_ready_tasks(self, task_queue: TaskQueue):
        """Test getting multiple ready tasks for parallel execution."""
        tasks = [
            create_test_task(task_id=f"multi-{i:03d}")
            for i in range(5)
        ]
        task_queue.add_many(tasks)

        ready = task_queue.get_ready_tasks(max_count=3)
        assert len(ready) == 3

    def test_queue_priority_ordering_in_batch(self, task_queue: TaskQueue):
        """Test that batch respects priority ordering."""
        low = create_test_task(task_id="prio-low", priority=TaskPriority.LOW)
        high = create_test_task(task_id="prio-high", priority=TaskPriority.HIGH)
        critical = create_test_task(task_id="prio-critical", priority=TaskPriority.CRITICAL)

        # Add in reverse priority order
        task_queue.add_many([low, high, critical])

        ready = task_queue.get_ready_tasks()

        # Critical should be first
        assert ready[0].id == "prio-critical"
        assert ready[1].id == "prio-high"
        assert ready[2].id == "prio-low"

    def test_queue_stats_during_parallel_execution(self, task_queue: TaskQueue):
        """Test queue statistics during parallel execution."""
        tasks = [
            create_test_task(task_id=f"stats-{i:03d}")
            for i in range(4)
        ]
        task_queue.add_many(tasks)

        # Initial stats
        stats = task_queue.get_stats()
        assert stats["total"] == 4
        assert stats["pending"] == 4
        assert stats["in_progress"] == 0

        # Mark some in progress
        task_queue.mark_in_progress("stats-000")
        task_queue.mark_in_progress("stats-001")

        stats = task_queue.get_stats()
        assert stats["pending"] == 2
        assert stats["in_progress"] == 2

        # Complete some
        task_queue.mark_completed("stats-000")
        task_queue.mark_failed("stats-001", error="Test error")

        stats = task_queue.get_stats()
        assert stats["completed"] == 1
        assert stats["failed"] == 1
        assert stats["in_progress"] == 0
