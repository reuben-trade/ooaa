"""Worker pool for parallel task execution."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Callable, Optional

import structlog

from src.state.schema import Task, TaskResult, TaskStatus, Worker, WorkerStatus
from src.state.manager import StateManager
from src.worker.executor import ClaudeWorker, WorkerConfig
from src.worker.worktree import WorktreeManager

logger = structlog.get_logger()


@dataclass
class PoolConfig:
    """Configuration for the worker pool."""

    max_workers: int = 4
    task_timeout_seconds: int = 600
    base_branch: str = "main"


class WorkerPool:
    """
    Manages parallel execution of Claude Code workers.

    Combines ThreadPoolExecutor with asyncio for hybrid execution.
    Workers scale dynamically based on ready tasks (1 to max_workers).
    """

    def __init__(
        self,
        config: PoolConfig,
        state_manager: StateManager,
        worktree_manager: WorktreeManager,
        on_output: Optional[Callable[[str, str], None]] = None,
    ):
        self.config = config
        self.state = state_manager
        self.worktrees = worktree_manager
        self.on_output = on_output  # Callback(worker_id, line)

        self._executor = ThreadPoolExecutor(max_workers=config.max_workers)
        self._active_workers: dict[str, ClaudeWorker] = {}
        self._worker_counter = 0
        self._lock = asyncio.Lock()
        self._paused = False
        self._shutdown = False

    async def submit_tasks(
        self,
        tasks: list[Task],
    ) -> AsyncIterator[tuple[Task, TaskResult]]:
        """
        Submit tasks for parallel execution.

        Spawns workers based on number of ready tasks (up to max_workers).
        Yields (task, result) tuples as workers complete.
        """
        if not tasks:
            return

        # Determine how many workers to spawn
        workers_needed = min(len(tasks), self.config.max_workers)
        logger.info(
            "Submitting tasks",
            task_count=len(tasks),
            workers_needed=workers_needed,
        )

        # Create futures for each task
        loop = asyncio.get_event_loop()
        futures: list[asyncio.Future] = []

        for task in tasks[:workers_needed]:
            worker = await self._create_worker(task)
            if worker is None:
                # Failed to create worker, mark task failed
                yield task, TaskResult(
                    status=TaskStatus.FAILED,
                    error="Failed to create worker",
                )
                continue

            # Submit to thread pool - return (task, result) tuple to avoid lookup issues
            # with asyncio.as_completed() which returns new coroutine wrappers
            def execute_and_wrap(w, t):
                try:
                    result = asyncio.run(self._execute_task(w, t))
                    return (t, result, None)
                except Exception as e:
                    return (t, None, e)

            future = loop.run_in_executor(
                self._executor,
                lambda w=worker, t=task: execute_and_wrap(w, t),
            )
            futures.append(future)

        # Yield results as they complete
        for future in asyncio.as_completed(futures):
            task, result, error = await future
            if error is not None:
                logger.error(
                    "Worker execution failed",
                    task_id=task.id,
                    error=str(error),
                )
                result = TaskResult(
                    status=TaskStatus.FAILED,
                    error=str(error),
                )

            # Cleanup worker
            async with self._lock:
                if task.worker_id in self._active_workers:
                    del self._active_workers[task.worker_id]

            yield task, result

    async def _create_worker(self, task: Task) -> Optional[ClaudeWorker]:
        """Create a worker for a task."""
        async with self._lock:
            self._worker_counter += 1
            worker_id = f"worker-{self._worker_counter:03d}"

        try:
            # Create worktree
            worktree_path = self.worktrees.create_worktree(
                task.id,
                base_branch=self.config.base_branch,
            )

            # Inject task context
            self.worktrees.inject_task_context(worktree_path, task)

            # Create worker
            worker_config = WorkerConfig(
                timeout_seconds=self.config.task_timeout_seconds,
            )
            worker = ClaudeWorker(
                worker_id=worker_id,
                worktree_path=worktree_path,
                config=worker_config,
            )

            # Set up output callback
            if self.on_output:
                worker.set_output_callback(
                    lambda line, wid=worker_id: self.on_output(wid, line)
                )

            # Register in state
            await self.state.register_worker(worker_id)
            task.worker_id = worker_id
            task.worktree_id = task.id

            async with self._lock:
                self._active_workers[worker_id] = worker

            logger.info(
                "Worker created",
                worker_id=worker_id,
                task_id=task.id,
            )
            return worker

        except Exception as e:
            logger.error(
                "Failed to create worker",
                task_id=task.id,
                error=str(e),
            )
            return None

    async def _execute_task(
        self,
        worker: ClaudeWorker,
        task: Task,
    ) -> TaskResult:
        """Execute a task with a worker."""
        # Update state
        await self.state.update_task_status(task.id, TaskStatus.IN_PROGRESS)
        await self.state.update_worker(
            worker.worker_id,
            status=WorkerStatus.RUNNING,
            task_id=task.id,
            worktree_path=str(worker.worktree_path),
        )

        # Execute
        try:
            result = await worker.execute(task.prompt)
        except Exception as e:
            result = TaskResult(
                status=TaskStatus.FAILED,
                error=str(e),
            )

        # Update state with result
        await self.state.update_task_status(
            task.id,
            result.status,
            result=result.model_dump(),
        )
        await self.state.update_worker(
            worker.worker_id,
            status=WorkerStatus.COMPLETED if result.status == TaskStatus.COMPLETED
            else WorkerStatus.FAILED,
        )

        # Cleanup worktree (keep if failed for debugging)
        if result.status == TaskStatus.COMPLETED:
            self.worktrees.cleanup_worktree(task.id)
        else:
            logger.warning(
                "Keeping failed worktree for debugging",
                task_id=task.id,
                worktree_path=str(worker.worktree_path),
            )

        # Remove worker from state
        await self.state.remove_worker(worker.worker_id)

        return result

    async def pause_all(self) -> None:
        """Pause all active workers."""
        self._paused = True
        async with self._lock:
            for worker in self._active_workers.values():
                worker.pause()
        logger.info("All workers paused", count=len(self._active_workers))

    async def resume_all(self) -> None:
        """Resume all paused workers."""
        self._paused = False
        async with self._lock:
            for worker in self._active_workers.values():
                worker.resume()
        logger.info("All workers resumed", count=len(self._active_workers))

    async def cancel_worker(self, worker_id: str) -> bool:
        """Cancel a specific worker."""
        async with self._lock:
            if worker_id in self._active_workers:
                self._active_workers[worker_id].cancel()
                logger.info("Worker cancelled", worker_id=worker_id)
                return True
        return False

    async def shutdown(self) -> None:
        """Shutdown the worker pool."""
        self._shutdown = True

        # Cancel all active workers
        async with self._lock:
            for worker in self._active_workers.values():
                worker.cancel()

        # Shutdown executor
        self._executor.shutdown(wait=True)
        logger.info("Worker pool shutdown complete")

    def get_active_workers(self) -> list[str]:
        """Get list of active worker IDs."""
        return list(self._active_workers.keys())

    def get_worker_status(self, worker_id: str) -> Optional[dict]:
        """Get status of a specific worker."""
        worker = self._active_workers.get(worker_id)
        if not worker:
            return None

        return {
            "id": worker_id,
            "is_running": worker.is_running,
            "is_paused": worker.is_paused,
            "output_lines": len(worker.output_lines),
            "last_output": worker.get_last_output(5),
        }

    @property
    def is_paused(self) -> bool:
        """Check if pool is paused."""
        return self._paused

    @property
    def active_count(self) -> int:
        """Get count of active workers."""
        return len(self._active_workers)
