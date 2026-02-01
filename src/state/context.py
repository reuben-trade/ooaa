"""Context builder for worker task execution."""

from pathlib import Path
from typing import Optional

import structlog
from jinja2 import Environment, FileSystemLoader, TemplateNotFound

from .schema import FileChange, GlobalState, SchemaChange, Task

logger = structlog.get_logger()


class ContextBuilder:
    """
    Builds rich context for Claude Code workers.

    Aggregates recent file changes, schema changes, and task-specific
    instructions to provide workers with relevant context for execution.
    """

    def __init__(
        self,
        templates_dir: Optional[Path] = None,
        recent_changes_limit: int = 20,
        schema_changes_limit: int = 10,
    ):
        """
        Initialize the context builder.

        Args:
            templates_dir: Path to Jinja2 templates directory
            recent_changes_limit: Max number of recent file changes to include
            schema_changes_limit: Max number of schema changes to include
        """
        self.recent_changes_limit = recent_changes_limit
        self.schema_changes_limit = schema_changes_limit

        # Set up Jinja2 environment
        if templates_dir is None:
            templates_dir = Path(__file__).parent.parent.parent / "templates"

        self._jinja_env = Environment(
            loader=FileSystemLoader(templates_dir),
            autoescape=False,  # We're generating markdown, not HTML
            trim_blocks=True,
            lstrip_blocks=True,
        )

    def build_context(
        self,
        task: Task,
        state: GlobalState,
        extra_context: Optional[dict] = None,
    ) -> str:
        """
        Build complete context markdown for a task.

        Args:
            task: The task being executed
            state: Current global state
            extra_context: Additional context to include

        Returns:
            Rendered markdown context string
        """
        # Gather relevant file changes
        recent_changes = self._get_relevant_file_changes(task, state)

        # Gather relevant schema changes
        schema_changes = self._get_relevant_schema_changes(task, state)

        # Generate warnings
        warnings = self._generate_warnings(task, state, recent_changes, schema_changes)

        # Build template context
        template_context = {
            "task": task,
            "recent_changes": recent_changes,
            "schema_changes": schema_changes,
            "warnings": warnings,
        }

        # Merge extra context
        if extra_context:
            template_context.update(extra_context)

        # Render template
        try:
            template = self._jinja_env.get_template("claude_task.md.j2")
            return template.render(**template_context)
        except TemplateNotFound:
            logger.warning("Template not found, using fallback context")
            return self._build_fallback_context(task, recent_changes, schema_changes, warnings)

    def _get_relevant_file_changes(
        self,
        task: Task,
        state: GlobalState,
    ) -> list[FileChange]:
        """
        Get file changes relevant to the current task.

        Prioritizes changes to files the task will work on, then includes
        other recent changes for general awareness.
        """
        all_changes = state.file_changes[-self.recent_changes_limit * 2:]

        # Separate relevant vs general changes
        relevant_changes: list[FileChange] = []
        general_changes: list[FileChange] = []

        target_files = set(task.target_files) if task.target_files else set()
        target_dirs = {str(Path(f).parent) for f in target_files}

        for change in all_changes:
            # Skip changes from this same task (shouldn't exist yet, but safety check)
            if change.task_id == task.id:
                continue

            change_path = Path(change.file_path)
            change_dir = str(change_path.parent)

            # Check if this change is directly relevant
            if (
                change.file_path in target_files
                or change_dir in target_dirs
                or self._files_share_context(change.file_path, target_files)
            ):
                relevant_changes.append(change)
            else:
                general_changes.append(change)

        # Combine with relevant changes first, limited to configured amount
        combined = relevant_changes + general_changes
        return combined[-self.recent_changes_limit:]

    def _files_share_context(self, file_path: str, target_files: set[str]) -> bool:
        """
        Check if a file shares context with target files.

        Files share context if they're in the same module/package or have
        related names (e.g., test files, related components).
        """
        if not target_files:
            return False

        file_path_obj = Path(file_path)
        file_stem = file_path_obj.stem

        for target in target_files:
            target_obj = Path(target)
            target_stem = target_obj.stem

            # Same directory
            if file_path_obj.parent == target_obj.parent:
                return True

            # Test file relationship
            if (
                file_stem.startswith("test_") and file_stem[5:] == target_stem
                or target_stem.startswith("test_") and target_stem[5:] == file_stem
                or file_stem == f"{target_stem}_test"
                or target_stem == f"{file_stem}_test"
            ):
                return True

            # Same module name (e.g., foo.py and foo/bar.py)
            if file_stem == target_obj.parent.name or target_stem == file_path_obj.parent.name:
                return True

        return False

    def _get_relevant_schema_changes(
        self,
        task: Task,
        state: GlobalState,
    ) -> list[SchemaChange]:
        """
        Get schema changes relevant to the current task.

        Returns unapplied schema changes that may affect the task.
        """
        # Get recent schema changes (prioritize unapplied ones)
        schema_changes = state.schema_changes[-self.schema_changes_limit * 2:]

        # Filter to unapplied or recently applied
        relevant = [
            change
            for change in schema_changes
            if not change.applied or self._schema_affects_task(change, task)
        ]

        return relevant[-self.schema_changes_limit:]

    def _schema_affects_task(self, schema_change: SchemaChange, task: Task) -> bool:
        """Check if a schema change might affect the task."""
        if not task.target_files:
            return True  # Include all if no target files specified

        target_dirs = {str(Path(f).parent) for f in task.target_files}

        for schema_file in schema_change.files:
            schema_dir = str(Path(schema_file).parent)
            # Schema files often affect sibling modules
            if schema_dir in target_dirs:
                return True

        return False

    def _generate_warnings(
        self,
        task: Task,
        state: GlobalState,
        recent_changes: list[FileChange],
        schema_changes: list[SchemaChange],
    ) -> list[str]:
        """
        Generate warnings for the task context.

        Warns about potential conflicts, schema changes, and other
        important considerations.
        """
        warnings: list[str] = []

        # Check for concurrent modifications to target files
        concurrent_conflicts = self._detect_concurrent_conflicts(task, state, recent_changes)
        if concurrent_conflicts:
            warnings.append(
                f"CONFLICT WARNING: Files recently modified by other tasks: "
                f"{', '.join(concurrent_conflicts)}. Check for merge conflicts."
            )

        # Warn about unapplied schema changes
        unapplied_schemas = [s for s in schema_changes if not s.applied]
        if unapplied_schemas:
            warnings.append(
                f"SCHEMA WARNING: {len(unapplied_schemas)} unapplied schema change(s). "
                f"Ensure code is compatible with pending migrations."
            )

        # Warn about failed dependent tasks
        failed_deps = self._get_failed_dependencies(task, state)
        if failed_deps:
            warnings.append(
                f"DEPENDENCY WARNING: Some dependencies failed: {', '.join(failed_deps)}. "
                f"Proceed with caution."
            )

        # Warn about risk events on target files
        risk_warnings = self._get_risk_warnings(task, state)
        warnings.extend(risk_warnings)

        return warnings

    def _detect_concurrent_conflicts(
        self,
        task: Task,
        state: GlobalState,
        recent_changes: list[FileChange],
    ) -> list[str]:
        """Detect files that may have concurrent modifications."""
        if not task.target_files:
            return []

        target_set = set(task.target_files)
        conflicts = []

        # Check running workers
        for worker in state.workers.values():
            if worker.task_id and worker.task_id != task.id:
                other_task = state.tasks.get(worker.task_id)
                if other_task and other_task.target_files:
                    overlap = target_set.intersection(set(other_task.target_files))
                    conflicts.extend(overlap)

        # Check very recent changes (last 5 changes to same files)
        for change in recent_changes[-5:]:
            if change.file_path in target_set:
                conflicts.append(change.file_path)

        return list(set(conflicts))

    def _get_failed_dependencies(self, task: Task, state: GlobalState) -> list[str]:
        """Get list of failed task dependencies."""
        from .schema import TaskStatus

        failed = []
        for dep_id in task.depends_on:
            dep_task = state.tasks.get(dep_id)
            if dep_task and dep_task.status == TaskStatus.FAILED:
                failed.append(f"{dep_id}: {dep_task.title}")
        return failed

    def _get_risk_warnings(self, task: Task, state: GlobalState) -> list[str]:
        """Get warnings based on risk events affecting target files."""
        if not task.target_files:
            return []

        warnings = []
        target_set = set(task.target_files)

        # Check recent unresolved risk events
        for event in state.risk_events[-10:]:
            if not event.resolved:
                overlap = target_set.intersection(set(event.files))
                if overlap:
                    warnings.append(
                        f"RISK WARNING: Unresolved {event.risk_level.value} risk on "
                        f"{', '.join(overlap)}: {event.reason}"
                    )

        return warnings

    def _build_fallback_context(
        self,
        task: Task,
        recent_changes: list[FileChange],
        schema_changes: list[SchemaChange],
        warnings: list[str],
    ) -> str:
        """Build context without Jinja2 template (fallback)."""
        lines = [
            f"# Task: {task.title}",
            "",
            "## Instructions",
            "",
            task.description,
            "",
            "## Your Prompt",
            "",
            task.prompt,
            "",
        ]

        if task.target_files:
            lines.extend([
                "## Target Files",
                "",
                "Focus your work on these files:",
            ])
            for f in task.target_files:
                lines.append(f"- {f}")
            lines.append("")

        if recent_changes:
            lines.extend([
                "## Recent Changes (Context)",
                "",
                "Other tasks have made these recent changes:",
            ])
            for change in recent_changes:
                lines.append(f"- {change.file_path} ({change.change_type} by task {change.task_id})")
            lines.append("")

        if schema_changes:
            lines.extend([
                "## Schema Changes (IMPORTANT)",
                "",
                "The following schema changes have been made:",
            ])
            for change in schema_changes:
                files_str = ", ".join(change.files)
                lines.append(f"- {files_str} (task {change.task_id})")
            lines.append("")
            lines.append("Make sure your code is compatible with these schema changes.")
            lines.append("")

        if warnings:
            lines.extend([
                "## Warnings",
                "",
            ])
            for warning in warnings:
                lines.append(f"- {warning}")
            lines.append("")

        lines.extend([
            "## Completion Checklist",
            "",
            "When you have completed the task:",
            "",
            "1. [ ] Stage your changes with `git add <files>`",
            "2. [ ] Commit with a descriptive message: `git commit -m \"feat: <description>\"`",
            "3. [ ] Verify the changes work as expected",
            "4. [ ] Exit",
            "",
            "## Constraints",
            "",
            "- Focus ONLY on this task. Do not modify unrelated files.",
            "- Follow the existing code style and patterns in the repository.",
            "- If you encounter issues that block completion, document them and exit.",
            "- Do not make changes to package.json, requirements.txt, or other dependency files unless explicitly required.",
        ])

        return "\n".join(lines)

    def get_task_instructions(self, task: Task, state: GlobalState) -> dict:
        """
        Get structured task instructions as a dictionary.

        Useful when you need the context components separately
        rather than rendered as markdown.
        """
        return {
            "task": {
                "id": task.id,
                "title": task.title,
                "description": task.description,
                "prompt": task.prompt,
                "target_files": task.target_files,
                "depends_on": task.depends_on,
            },
            "recent_changes": [
                {
                    "file_path": c.file_path,
                    "change_type": c.change_type,
                    "task_id": c.task_id,
                }
                for c in self._get_relevant_file_changes(task, state)
            ],
            "schema_changes": [
                {
                    "files": c.files,
                    "task_id": c.task_id,
                    "applied": c.applied,
                }
                for c in self._get_relevant_schema_changes(task, state)
            ],
            "warnings": self._generate_warnings(
                task, state,
                self._get_relevant_file_changes(task, state),
                self._get_relevant_schema_changes(task, state),
            ),
        }
