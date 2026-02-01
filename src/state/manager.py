"""Thread-safe state management with file persistence."""

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Optional

from filelock import FileLock
from pydantic import ValidationError
import structlog

from .schema import (
    FileChange,
    GlobalState,
    PendingConfirmation,
    RiskEvent,
    SchemaChange,
    Task,
    TaskStatus,
    Worker,
    WorkerStatus,
)

logger = structlog.get_logger()


class StateManager:
    """
    Thread-safe state management with file locking.

    Provides atomic read/write operations to global_state.json
    with in-memory caching for performance.
    """

    def __init__(self, state_path: Path):
        self.state_path = state_path
        self.lock_path = state_path.with_suffix(".lock")
        self._file_lock = FileLock(self.lock_path, timeout=10)
        self._async_lock = asyncio.Lock()
        self._state: Optional[GlobalState] = None

    async def load(self) -> GlobalState:
        """Load state from disk with file locking."""
        async with self._async_lock:
            with self._file_lock:
                if self.state_path.exists():
                    try:
                        content = self.state_path.read_text()
                        self._state = GlobalState.model_validate_json(content)
                        logger.info("State loaded", path=str(self.state_path))
                    except (ValidationError, Exception) as e:
                        logger.error("Failed to load state, creating new", error=str(e))
                        self._state = self._create_new_state()
                else:
                    logger.info("No state file found, creating new")
                    self._state = self._create_new_state()
                    await self._save_locked()
        return self._state

    async def save(self) -> None:
        """Save state to disk with file locking."""
        async with self._async_lock:
            with self._file_lock:
                await self._save_locked()

    async def _save_locked(self) -> None:
        """Save state (must be called with locks held)."""
        if self._state is None:
            return
        self._state.updated_at = datetime.utcnow()
        # Create backup before writing
        if self.state_path.exists():
            backup_path = self.state_path.with_suffix(".json.bak")
            backup_path.write_text(self.state_path.read_text())
        content = self._state.model_dump_json(indent=2)
        self.state_path.write_text(content)
        logger.debug("State saved", path=str(self.state_path))

    def _create_new_state(self) -> GlobalState:
        """Create a fresh global state."""
        return GlobalState(
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )

    @property
    def state(self) -> GlobalState:
        """Get current state (raises if not loaded)."""
        if self._state is None:
            raise RuntimeError("State not loaded. Call load() first.")
        return self._state

    # Task operations

    async def add_task(self, task: Task) -> None:
        """Add a task to the state."""
        async with self._async_lock:
            self._state.tasks[task.id] = task
            if task.id not in self._state.task_order:
                self._state.task_order.append(task.id)
            await self._save_locked()
            logger.info("Task added", task_id=task.id, title=task.title)

    async def update_task_status(
        self, task_id: str, status: TaskStatus, result: Optional[dict] = None
    ) -> None:
        """Update task status and optionally set result."""
        async with self._async_lock:
            if task_id not in self._state.tasks:
                logger.warning("Task not found for update", task_id=task_id)
                return
            task = self._state.tasks[task_id]
            task.status = status
            if status == TaskStatus.IN_PROGRESS:
                task.started_at = datetime.utcnow()
            elif status in (TaskStatus.COMPLETED, TaskStatus.FAILED):
                task.completed_at = datetime.utcnow()
            if result:
                from .schema import TaskResult
                task.result = TaskResult(**result)
            await self._save_locked()
            logger.info("Task status updated", task_id=task_id, status=status)

    async def get_ready_tasks(self, limit: Optional[int] = None) -> list[Task]:
        """Get tasks ready for execution."""
        async with self._async_lock:
            ready = self._state.get_ready_tasks()
            # Sort by priority (critical first)
            priority_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
            ready.sort(key=lambda t: priority_order.get(t.priority.value, 2))
            if limit:
                ready = ready[:limit]
            return ready

    # Worker operations

    async def register_worker(self, worker_id: str) -> Worker:
        """Register a new worker."""
        async with self._async_lock:
            worker = Worker(id=worker_id)
            self._state.workers[worker_id] = worker
            await self._save_locked()
            logger.info("Worker registered", worker_id=worker_id)
            return worker

    async def update_worker(
        self,
        worker_id: str,
        status: Optional[WorkerStatus] = None,
        task_id: Optional[str] = None,
        worktree_path: Optional[str] = None,
        last_output: Optional[str] = None,
        progress_percent: Optional[int] = None,
    ) -> None:
        """Update worker state."""
        async with self._async_lock:
            if worker_id not in self._state.workers:
                logger.warning("Worker not found for update", worker_id=worker_id)
                return
            worker = self._state.workers[worker_id]
            if status is not None:
                worker.status = status
                if status == WorkerStatus.RUNNING:
                    worker.started_at = datetime.utcnow()
            if task_id is not None:
                worker.task_id = task_id
            if worktree_path is not None:
                worker.worktree_path = worktree_path
            if last_output is not None:
                worker.last_output = last_output
            if progress_percent is not None:
                worker.progress_percent = progress_percent
            await self._save_locked()

    async def remove_worker(self, worker_id: str) -> None:
        """Remove a worker from state."""
        async with self._async_lock:
            if worker_id in self._state.workers:
                del self._state.workers[worker_id]
                await self._save_locked()
                logger.info("Worker removed", worker_id=worker_id)

    # Risk and confirmation operations

    async def add_risk_event(self, event: RiskEvent) -> None:
        """Record a risk event."""
        async with self._async_lock:
            self._state.risk_events.append(event)
            await self._save_locked()
            logger.warning(
                "Risk event recorded",
                risk_level=event.risk_level,
                files=event.files,
            )

    async def add_confirmation(self, confirmation: PendingConfirmation) -> None:
        """Add a pending confirmation."""
        async with self._async_lock:
            self._state.pending_confirmations.append(confirmation)
            self._state.paused = True  # Auto-pause on confirmation
            await self._save_locked()
            logger.info(
                "Confirmation added, system paused",
                confirmation_type=confirmation.confirmation_type,
            )

    async def resolve_confirmation(
        self, confirmation_id: str, approved: bool, feedback: Optional[str] = None
    ) -> None:
        """Resolve a pending confirmation."""
        async with self._async_lock:
            for conf in self._state.pending_confirmations:
                if conf.id == confirmation_id:
                    conf.resolved = True
                    conf.approved = approved
                    conf.feedback = feedback
                    break
            # Resume if no more pending confirmations
            if not self._state.has_pending_confirmations():
                self._state.paused = False
            await self._save_locked()
            logger.info(
                "Confirmation resolved",
                confirmation_id=confirmation_id,
                approved=approved,
            )

    # File change tracking

    async def record_file_change(self, change: FileChange) -> None:
        """Record a file change."""
        async with self._async_lock:
            self._state.file_changes.append(change)
            await self._save_locked()

    async def record_schema_change(self, change: SchemaChange) -> None:
        """Record a schema change."""
        async with self._async_lock:
            self._state.schema_changes.append(change)
            await self._save_locked()
            logger.warning("Schema change recorded", files=change.files)

    # Global control

    async def pause(self) -> None:
        """Pause the orchestrator."""
        async with self._async_lock:
            self._state.paused = True
            await self._save_locked()
            logger.info("Orchestrator paused")

    async def resume(self) -> None:
        """Resume the orchestrator (if no pending confirmations)."""
        async with self._async_lock:
            if self._state.has_pending_confirmations():
                logger.warning("Cannot resume: pending confirmations exist")
                return
            self._state.paused = False
            await self._save_locked()
            logger.info("Orchestrator resumed")

    async def set_goal(self, goal: str) -> None:
        """Set the active goal."""
        async with self._async_lock:
            self._state.active_goal = goal
            await self._save_locked()

    # Context operations

    async def get_recent_file_changes(self, limit: int = 20) -> list[FileChange]:
        """Get recent file changes for context."""
        return self._state.file_changes[-limit:]

    async def get_schema_status(self) -> list[SchemaChange]:
        """Get schema changes that haven't been applied."""
        return [s for s in self._state.schema_changes if not s.applied]
