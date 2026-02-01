"""Task queue with dependency resolution and priority scheduling."""

import heapq
import structlog
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Iterator

from src.state.schema import Task, TaskStatus, TaskPriority


logger = structlog.get_logger(__name__)


@dataclass(order=True)
class PriorityTask:
    """Wrapper for heap-based priority queue ordering."""

    priority_score: int
    created_at: datetime = field(compare=False)
    task: Task = field(compare=False)

    @classmethod
    def from_task(cls, task: Task) -> "PriorityTask":
        """Create a PriorityTask from a Task.

        Lower priority_score = higher priority (heap is min-heap).
        """
        priority_map = {
            TaskPriority.CRITICAL: 0,
            TaskPriority.HIGH: 1,
            TaskPriority.MEDIUM: 2,
            TaskPriority.LOW: 3,
        }
        return cls(
            priority_score=priority_map.get(task.priority, 2),
            created_at=task.created_at,
            task=task,
        )


class TaskQueue:
    """Priority queue with dependency resolution for task scheduling.

    Tasks are scheduled based on:
    1. Dependencies - all dependencies must be completed
    2. Priority - critical > high > medium > low
    3. Creation time - older tasks first (FIFO within priority)
    """

    def __init__(self) -> None:
        """Initialize the task queue."""
        self._tasks: dict[str, Task] = {}
        self._heap: list[PriorityTask] = []
        self._completed: set[str] = set()
        self._in_progress: set[str] = set()
        self._failed: set[str] = set()

    def add(self, task: Task) -> None:
        """Add a task to the queue.

        Args:
            task: The task to add.
        """
        if task.id in self._tasks:
            logger.warning("task_already_in_queue", task_id=task.id)
            return

        self._tasks[task.id] = task

        # If task has no dependencies and is pending, add to heap
        if not task.depends_on and task.status == TaskStatus.PENDING:
            heapq.heappush(self._heap, PriorityTask.from_task(task))

        logger.debug(
            "task_added_to_queue",
            task_id=task.id,
            priority=task.priority.value,
            depends_on=task.depends_on,
        )

    def add_many(self, tasks: list[Task]) -> None:
        """Add multiple tasks to the queue.

        Args:
            tasks: List of tasks to add.
        """
        for task in tasks:
            self.add(task)

    def get_next(self) -> Optional[Task]:
        """Get the next ready task from the queue.

        A task is ready if:
        1. Status is PENDING
        2. All dependencies are completed
        3. Not already in progress

        Returns:
            The next ready task, or None if no tasks are ready.
        """
        while self._heap:
            priority_task = heapq.heappop(self._heap)
            task = priority_task.task

            # Skip if already processed
            if task.id in self._completed or task.id in self._in_progress:
                continue

            # Skip if dependencies not met
            if not self._dependencies_met(task):
                # Re-add to heap for later
                heapq.heappush(self._heap, priority_task)
                continue

            # Skip if task status changed
            current_task = self._tasks.get(task.id)
            if current_task and current_task.status != TaskStatus.PENDING:
                continue

            return task

        return None

    def get_ready_tasks(self, max_count: Optional[int] = None) -> list[Task]:
        """Get all tasks that are ready for execution.

        Args:
            max_count: Maximum number of tasks to return.

        Returns:
            List of ready tasks.
        """
        ready: list[Task] = []

        for task_id, task in self._tasks.items():
            if task.status != TaskStatus.PENDING:
                continue
            if task_id in self._in_progress:
                continue
            if not self._dependencies_met(task):
                continue

            ready.append(task)

        # Sort by priority then creation time
        priority_order = {
            TaskPriority.CRITICAL: 0,
            TaskPriority.HIGH: 1,
            TaskPriority.MEDIUM: 2,
            TaskPriority.LOW: 3,
        }
        ready.sort(key=lambda t: (priority_order.get(t.priority, 2), t.created_at))

        if max_count:
            ready = ready[:max_count]

        return ready

    def get_parallel_batch(
        self,
        max_count: int = 4,
        avoid_files: Optional[set[str]] = None,
    ) -> list[Task]:
        """Get a batch of tasks that can run in parallel.

        Tasks are selected to avoid file conflicts.

        Args:
            max_count: Maximum number of tasks in the batch.
            avoid_files: Files to avoid (already being modified).

        Returns:
            List of non-conflicting ready tasks.
        """
        ready = self.get_ready_tasks()
        batch: list[Task] = []
        used_files: set[str] = avoid_files.copy() if avoid_files else set()

        for task in ready:
            if len(batch) >= max_count:
                break

            # Check for file conflicts
            task_files = set(task.target_files)
            if not task_files.intersection(used_files):
                batch.append(task)
                used_files.update(task_files)

        return batch

    def mark_in_progress(self, task_id: str) -> None:
        """Mark a task as in progress.

        Args:
            task_id: ID of the task.
        """
        if task_id in self._tasks:
            self._in_progress.add(task_id)
            self._tasks[task_id].status = TaskStatus.IN_PROGRESS
            self._tasks[task_id].started_at = datetime.utcnow()
            logger.debug("task_marked_in_progress", task_id=task_id)

    def mark_completed(self, task_id: str) -> None:
        """Mark a task as completed.

        This unlocks dependent tasks.

        Args:
            task_id: ID of the task.
        """
        if task_id not in self._tasks:
            return

        self._completed.add(task_id)
        self._in_progress.discard(task_id)
        self._tasks[task_id].status = TaskStatus.COMPLETED
        self._tasks[task_id].completed_at = datetime.utcnow()

        logger.debug("task_marked_completed", task_id=task_id)

        # Add newly unblocked tasks to heap
        self._refresh_heap()

    def mark_failed(self, task_id: str, error: Optional[str] = None) -> None:
        """Mark a task as failed.

        Args:
            task_id: ID of the task.
            error: Optional error message.
        """
        if task_id not in self._tasks:
            return

        self._failed.add(task_id)
        self._in_progress.discard(task_id)
        self._tasks[task_id].status = TaskStatus.FAILED
        self._tasks[task_id].completed_at = datetime.utcnow()

        logger.warning("task_marked_failed", task_id=task_id, error=error)

    def mark_blocked(self, task_id: str, reason: Optional[str] = None) -> None:
        """Mark a task as blocked.

        Args:
            task_id: ID of the task.
            reason: Optional reason for blocking.
        """
        if task_id not in self._tasks:
            return

        self._in_progress.discard(task_id)
        self._tasks[task_id].status = TaskStatus.BLOCKED

        logger.info("task_marked_blocked", task_id=task_id, reason=reason)

    def retry_task(self, task_id: str) -> None:
        """Retry a failed or blocked task.

        Args:
            task_id: ID of the task to retry.
        """
        if task_id not in self._tasks:
            return

        task = self._tasks[task_id]
        if task.status not in (TaskStatus.FAILED, TaskStatus.BLOCKED):
            logger.warning("cannot_retry_task", task_id=task_id, status=task.status)
            return

        # Reset state
        self._failed.discard(task_id)
        task.status = TaskStatus.PENDING
        task.started_at = None
        task.completed_at = None

        # Add back to heap if dependencies met
        if self._dependencies_met(task):
            heapq.heappush(self._heap, PriorityTask.from_task(task))

        logger.info("task_retried", task_id=task_id)

    def _dependencies_met(self, task: Task) -> bool:
        """Check if all dependencies of a task are completed.

        Args:
            task: The task to check.

        Returns:
            True if all dependencies are completed.
        """
        return all(dep_id in self._completed for dep_id in task.depends_on)

    def _refresh_heap(self) -> None:
        """Refresh the heap with newly unblocked tasks."""
        for task_id, task in self._tasks.items():
            if task.status != TaskStatus.PENDING:
                continue
            if task_id in self._in_progress:
                continue
            if not self._dependencies_met(task):
                continue

            # Check if already in heap
            in_heap = any(pt.task.id == task_id for pt in self._heap)
            if not in_heap:
                heapq.heappush(self._heap, PriorityTask.from_task(task))

    def get_task(self, task_id: str) -> Optional[Task]:
        """Get a task by ID.

        Args:
            task_id: The task ID.

        Returns:
            The task or None.
        """
        return self._tasks.get(task_id)

    def get_all_tasks(self) -> list[Task]:
        """Get all tasks in the queue.

        Returns:
            List of all tasks.
        """
        return list(self._tasks.values())

    def get_blocked_tasks(self) -> list[Task]:
        """Get tasks that are blocked on dependencies.

        Returns:
            List of tasks waiting on dependencies.
        """
        blocked: list[Task] = []
        for task in self._tasks.values():
            if task.status == TaskStatus.PENDING and not self._dependencies_met(task):
                blocked.append(task)
        return blocked

    def get_dependency_graph(self) -> dict[str, list[str]]:
        """Get the dependency graph.

        Returns:
            Dict mapping task_id to list of dependency task_ids.
        """
        return {task_id: task.depends_on for task_id, task in self._tasks.items()}

    def get_stats(self) -> dict[str, int]:
        """Get queue statistics.

        Returns:
            Dict with task counts by status.
        """
        stats = {
            "total": len(self._tasks),
            "pending": 0,
            "in_progress": len(self._in_progress),
            "completed": len(self._completed),
            "failed": len(self._failed),
            "blocked": 0,
        }

        for task in self._tasks.values():
            if task.status == TaskStatus.PENDING:
                if self._dependencies_met(task) and task.id not in self._in_progress:
                    stats["pending"] += 1
                else:
                    stats["blocked"] += 1
            elif task.status == TaskStatus.BLOCKED:
                stats["blocked"] += 1

        return stats

    def __len__(self) -> int:
        """Return total number of tasks."""
        return len(self._tasks)

    def __contains__(self, task_id: str) -> bool:
        """Check if a task is in the queue."""
        return task_id in self._tasks

    def __iter__(self) -> Iterator[Task]:
        """Iterate over all tasks."""
        return iter(self._tasks.values())

    def clear(self) -> None:
        """Clear all tasks from the queue."""
        self._tasks.clear()
        self._heap.clear()
        self._completed.clear()
        self._in_progress.clear()
        self._failed.clear()
        logger.info("task_queue_cleared")

    @classmethod
    def from_state(cls, tasks: dict[str, Task]) -> "TaskQueue":
        """Create a TaskQueue from existing state.

        Args:
            tasks: Dict of task_id to Task from state.

        Returns:
            Populated TaskQueue.
        """
        queue = cls()

        # Track completed tasks first
        for task_id, task in tasks.items():
            if task.status == TaskStatus.COMPLETED:
                queue._completed.add(task_id)
            elif task.status == TaskStatus.IN_PROGRESS:
                queue._in_progress.add(task_id)
            elif task.status == TaskStatus.FAILED:
                queue._failed.add(task_id)

        # Add all tasks
        for task in tasks.values():
            queue._tasks[task.id] = task

        # Refresh heap with ready tasks
        queue._refresh_heap()

        logger.info(
            "task_queue_loaded_from_state",
            stats=queue.get_stats(),
        )

        return queue
