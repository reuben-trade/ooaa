"""State synchronization after task completion."""

import re
from datetime import datetime
from typing import Optional

import structlog

from src.sentry.reviewer import ReviewResult, SentryReviewer
from src.state.manager import StateManager
from src.state.schema import (
    FileChange,
    RiskLevel,
    SchemaChange,
    Task,
    TaskResult,
    TaskStatus,
)

logger = structlog.get_logger()


class StateSynchronizer:
    """
    Synchronizes state after task execution.

    Responsibilities:
    - Record file changes from task results
    - Detect and mark schema changes
    - Add risk events and confirmations to state
    - Update task status
    - Prepare context for dependent tasks
    """

    # Patterns that indicate schema-related files
    SCHEMA_PATTERNS = [
        r"schema\.prisma$",
        r"migrations?/.*\.(sql|py)$",
        r"alembic/.*\.py$",
        r"init_db\.sql$",
        r"models?\.py$",
        r"\.sql$",
    ]

    def __init__(
        self,
        state_manager: StateManager,
        reviewer: Optional[SentryReviewer] = None,
    ):
        self.state_manager = state_manager
        self.reviewer = reviewer or SentryReviewer()
        self._schema_patterns = [re.compile(p) for p in self.SCHEMA_PATTERNS]

    async def sync_task_completion(
        self,
        task: Task,
        result: TaskResult,
    ) -> ReviewResult:
        """
        Synchronize state after a task completes.

        This is the main entry point called after each task execution.

        Args:
            task: The completed task.
            result: The execution result.

        Returns:
            ReviewResult from the sentry review.
        """
        logger.info(
            "Syncing task completion",
            task_id=task.id,
            status=result.status.value,
        )

        # Review the result for risks
        review = self.reviewer.review_task_result(task.id, result)

        # Record file changes
        await self._record_file_changes(task.id, review, result.commit_sha)

        # Check for schema changes
        await self._check_schema_changes(task.id, review)

        # Add risk events to state
        for event in review.risk_events:
            await self.state_manager.add_risk_event(event)

        # Add confirmations and pause if needed
        for confirmation in review.pending_confirmations:
            await self.state_manager.add_confirmation(confirmation)

        # Update task status
        await self.state_manager.update_task_status(
            task.id,
            result.status,
            result.model_dump() if result else None,
        )

        # Update shared context for dependent tasks
        await self._update_shared_context(task, review)

        logger.info(
            "Task sync complete",
            task_id=task.id,
            requires_confirmation=review.requires_confirmation,
            risk_events=len(review.risk_events),
        )

        return review

    async def _record_file_changes(
        self,
        task_id: str,
        review: ReviewResult,
        commit_sha: Optional[str],
    ) -> None:
        """Record individual file changes from the review."""
        for diff_file in review.changed_files:
            change = FileChange(
                task_id=task_id,
                file_path=diff_file.path,
                change_type=diff_file.change_type,
                commit_sha=commit_sha,
                timestamp=datetime.utcnow(),
            )
            await self.state_manager.record_file_change(change)

        logger.debug(
            "Recorded file changes",
            task_id=task_id,
            count=len(review.changed_files),
        )

    async def _check_schema_changes(
        self,
        task_id: str,
        review: ReviewResult,
    ) -> None:
        """Check if any changes are schema-related and record them."""
        schema_files = []

        for diff_file in review.changed_files:
            if self._is_schema_file(diff_file.path):
                schema_files.append(diff_file.path)

        if schema_files:
            change = SchemaChange(
                task_id=task_id,
                files=schema_files,
                timestamp=datetime.utcnow(),
                applied=False,
            )
            await self.state_manager.record_schema_change(change)
            logger.warning(
                "Schema changes detected",
                task_id=task_id,
                files=schema_files,
            )

    def _is_schema_file(self, path: str) -> bool:
        """Check if a file path matches schema patterns."""
        return any(pattern.search(path) for pattern in self._schema_patterns)

    async def _update_shared_context(
        self,
        task: Task,
        review: ReviewResult,
    ) -> None:
        """Update shared context for dependent tasks."""
        state = self.state_manager.state

        # Track which files were recently modified
        recently_modified = state.shared_context.get("recently_modified_files", [])
        for diff_file in review.changed_files:
            if diff_file.path not in recently_modified:
                recently_modified.append(diff_file.path)

        # Keep only last 50 files
        state.shared_context["recently_modified_files"] = recently_modified[-50:]

        # Track completed task summaries for context
        task_summaries = state.shared_context.get("completed_task_summaries", [])
        task_summaries.append({
            "task_id": task.id,
            "title": task.title,
            "files_changed": [f.path for f in review.changed_files],
            "risk_level": review.risk_level.value,
        })
        state.shared_context["completed_task_summaries"] = task_summaries[-20:]

        # Mark if there are unresolved schema changes
        pending_schemas = await self.state_manager.get_schema_status()
        state.shared_context["has_pending_schema_changes"] = len(pending_schemas) > 0

        await self.state_manager.save()

    async def get_context_for_task(self, task: Task) -> dict:
        """
        Build context information for a task about to execute.

        This provides dependent tasks with information about:
        - Recent file changes
        - Schema change status
        - Risk events from dependencies
        """
        state = self.state_manager.state
        context = {}

        # Get recently modified files that might be relevant
        recently_modified = state.shared_context.get("recently_modified_files", [])
        if recently_modified:
            # Filter to files that might be related to this task
            relevant_files = self._find_relevant_files(task, recently_modified)
            if relevant_files:
                context["recently_modified_relevant"] = relevant_files

        # Get summaries of dependency tasks
        if task.depends_on:
            dep_summaries = []
            completed_summaries = state.shared_context.get("completed_task_summaries", [])
            for summary in completed_summaries:
                if summary["task_id"] in task.depends_on:
                    dep_summaries.append(summary)
            if dep_summaries:
                context["dependency_summaries"] = dep_summaries

        # Warn about pending schema changes
        pending_schemas = await self.state_manager.get_schema_status()
        if pending_schemas:
            context["pending_schema_changes"] = [
                {"task_id": s.task_id, "files": s.files}
                for s in pending_schemas
            ]

        # Include any unresolved risk events
        unresolved_risks = [
            e for e in state.risk_events
            if not e.resolved and e.risk_level in (RiskLevel.HIGH, RiskLevel.CRITICAL)
        ]
        if unresolved_risks:
            context["unresolved_risks"] = [
                {"files": e.files, "reason": e.reason}
                for e in unresolved_risks[:5]
            ]

        return context

    def _find_relevant_files(
        self,
        task: Task,
        recent_files: list[str],
    ) -> list[str]:
        """Find recently modified files that might be relevant to a task."""
        relevant = []

        # If task has target files, find related ones
        if task.target_files:
            for recent in recent_files:
                for target in task.target_files:
                    # Same directory or same file type
                    if (
                        self._same_directory(recent, target)
                        or self._same_extension(recent, target)
                    ):
                        relevant.append(recent)
                        break

        # Limit to avoid overwhelming context
        return relevant[:10]

    def _same_directory(self, path1: str, path2: str) -> bool:
        """Check if two paths are in the same directory."""
        dir1 = "/".join(path1.replace("\\", "/").split("/")[:-1])
        dir2 = "/".join(path2.replace("\\", "/").split("/")[:-1])
        return dir1 == dir2 and dir1 != ""

    def _same_extension(self, path1: str, path2: str) -> bool:
        """Check if two paths have the same extension."""
        ext1 = path1.split(".")[-1] if "." in path1 else ""
        ext2 = path2.split(".")[-1] if "." in path2 else ""
        return ext1 == ext2 and ext1 != ""

    async def mark_schema_applied(self, task_id: str) -> None:
        """Mark schema changes from a task as applied."""
        state = self.state_manager.state
        for schema in state.schema_changes:
            if schema.task_id == task_id and not schema.applied:
                schema.applied = True
                schema.migration_status = "applied"
        await self.state_manager.save()
        logger.info("Schema changes marked as applied", task_id=task_id)

    async def handle_task_failure(
        self,
        task: Task,
        error: str,
    ) -> None:
        """Handle state updates when a task fails."""
        result = TaskResult(
            status=TaskStatus.FAILED,
            error=error,
        )

        await self.state_manager.update_task_status(
            task.id,
            TaskStatus.FAILED,
            result.model_dump(),
        )

        # Update shared context to note the failure
        state = self.state_manager.state
        failures = state.shared_context.get("recent_failures", [])
        failures.append({
            "task_id": task.id,
            "title": task.title,
            "error": error[:200],  # Truncate long errors
            "timestamp": datetime.utcnow().isoformat(),
        })
        state.shared_context["recent_failures"] = failures[-10:]
        await self.state_manager.save()

        logger.error(
            "Task failure recorded",
            task_id=task.id,
            error=error[:100],
        )
