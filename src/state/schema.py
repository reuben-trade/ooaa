"""Pydantic models for state management."""

from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class TaskStatus(str, Enum):
    """Status of a task in the queue."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    PAUSED = "paused"


class TaskPriority(str, Enum):
    """Priority level for task execution."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class RiskLevel(str, Enum):
    """Risk classification for changes."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ConfirmationType(str, Enum):
    """Types of confirmations requiring human input."""

    SCHEMA_CHANGE = "schema_change"
    DESTRUCTIVE_OP = "destructive_operation"
    AMBIGUOUS_TASK = "ambiguous_task"
    WORKER_FAILURE = "worker_failure"
    HIGH_RISK_FILE = "high_risk_file"
    COST_THRESHOLD = "cost_threshold"


class WorkerStatus(str, Enum):
    """Status of a worker instance."""

    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"


class TaskResult(BaseModel):
    """Result from task execution."""

    status: TaskStatus
    output: list[str] = Field(default_factory=list)
    files_changed: list[str] = Field(default_factory=list)
    error: Optional[str] = None
    diff: Optional[str] = None
    commit_sha: Optional[str] = None
    duration_seconds: Optional[float] = None


class Task(BaseModel):
    """A single atomic task for execution."""

    id: str = Field(description="Unique task identifier")
    title: str = Field(description="Short task title")
    description: str = Field(description="Detailed task description")
    prompt: str = Field(description="Full prompt to send to Claude Code")

    status: TaskStatus = TaskStatus.PENDING
    priority: TaskPriority = TaskPriority.MEDIUM

    # Dependencies
    depends_on: list[str] = Field(default_factory=list)
    blocks: list[str] = Field(default_factory=list)

    # Execution context
    target_files: list[str] = Field(default_factory=list)
    worktree_id: Optional[str] = None
    worker_id: Optional[str] = None

    # Timestamps
    created_at: datetime = Field(default_factory=datetime.utcnow)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None

    # Results
    result: Optional[TaskResult] = None

    def dependencies_met(self, completed_tasks: set[str]) -> bool:
        """Check if all dependencies are completed."""
        return all(dep in completed_tasks for dep in self.depends_on)


class Milestone(BaseModel):
    """A milestone containing multiple related tasks."""

    id: str
    name: str
    description: str
    status: TaskStatus = TaskStatus.PENDING
    task_ids: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.utcnow)


class ProjectPlan(BaseModel):
    """High-level project plan from orchestrator."""

    goal: str
    milestones: list[Milestone] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class RiskEvent(BaseModel):
    """Record of a detected high-risk change."""

    id: str = Field(default_factory=lambda: datetime.utcnow().isoformat())
    task_id: str
    risk_level: RiskLevel
    files: list[str]
    reason: str
    diff_snippet: Optional[str] = None
    detected_at: datetime = Field(default_factory=datetime.utcnow)
    resolved: bool = False
    resolution: Optional[str] = None


class SchemaChange(BaseModel):
    """Record of schema/migration changes."""

    task_id: str
    files: list[str]
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    applied: bool = False
    migration_status: Optional[str] = None


class FileChange(BaseModel):
    """Record of a file change from a task."""

    task_id: str
    file_path: str
    change_type: str  # "added", "modified", "deleted"
    commit_sha: Optional[str] = None
    timestamp: datetime = Field(default_factory=datetime.utcnow)


class PRState(str, Enum):
    """State of a pull request."""

    OPEN = "open"
    CLOSED = "closed"
    MERGED = "merged"


class TrackedPR(BaseModel):
    """A pull request being tracked by the orchestrator."""

    number: int = Field(description="GitHub PR number")
    title: str
    url: str
    state: PRState = PRState.OPEN
    head_branch: str
    base_branch: str

    # Association with tasks
    task_ids: list[str] = Field(default_factory=list)
    milestone_id: Optional[str] = None

    # Comment tracking
    last_seen_comment_id: Optional[int] = None
    pending_review_comments: int = 0

    # Timestamps
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    merged_at: Optional[datetime] = None


class Worker(BaseModel):
    """State of a worker instance."""

    id: str
    status: WorkerStatus = WorkerStatus.IDLE
    task_id: Optional[str] = None
    worktree_path: Optional[str] = None
    started_at: Optional[datetime] = None
    last_output: Optional[str] = None
    progress_percent: Optional[int] = None


class PendingConfirmation(BaseModel):
    """A confirmation awaiting human input."""

    id: str = Field(default_factory=lambda: datetime.utcnow().isoformat())
    confirmation_type: ConfirmationType
    message: str
    details: dict = Field(default_factory=dict)
    task_id: Optional[str] = None
    worker_id: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)
    resolved: bool = False
    approved: Optional[bool] = None
    feedback: Optional[str] = None


class GlobalState(BaseModel):
    """Root state object persisted to global_state.json."""

    version: str = "1.0.0"

    # Planning
    plan: Optional[ProjectPlan] = None

    # Task tracking
    tasks: dict[str, Task] = Field(default_factory=dict)
    task_order: list[str] = Field(default_factory=list)

    # Worker tracking
    workers: dict[str, Worker] = Field(default_factory=dict)

    # Execution state
    paused: bool = False
    active_goal: Optional[str] = None

    # Changes tracking
    file_changes: list[FileChange] = Field(default_factory=list)
    schema_changes: list[SchemaChange] = Field(default_factory=list)

    # Risk events
    risk_events: list[RiskEvent] = Field(default_factory=list)

    # Confirmations
    pending_confirmations: list[PendingConfirmation] = Field(default_factory=list)

    # Context for workers
    shared_context: dict = Field(default_factory=dict)

    # PR tracking
    tracked_prs: dict[int, TrackedPR] = Field(default_factory=dict)
    active_pr_number: Optional[int] = None

    # Timestamps
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)

    def get_completed_task_ids(self) -> set[str]:
        """Get IDs of all completed tasks."""
        return {
            task_id
            for task_id, task in self.tasks.items()
            if task.status == TaskStatus.COMPLETED
        }

    def get_ready_tasks(self) -> list[Task]:
        """Get tasks that are ready to execute (pending with deps met)."""
        completed = self.get_completed_task_ids()
        return [
            task
            for task in self.tasks.values()
            if task.status == TaskStatus.PENDING and task.dependencies_met(completed)
        ]

    def has_pending_confirmations(self) -> bool:
        """Check if there are unresolved confirmations."""
        return any(not c.resolved for c in self.pending_confirmations)
