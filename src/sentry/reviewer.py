"""Sentry reviewer for analyzing task results and detecting risks."""

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import structlog

from config.settings import SentryConfig
from src.sentry.risk_detector import RiskDetector
from src.state.schema import (
    ConfirmationType,
    PendingConfirmation,
    RiskEvent,
    RiskLevel,
    TaskResult,
)

logger = structlog.get_logger()


@dataclass
class DiffFile:
    """Represents a file change extracted from a diff."""

    path: str
    change_type: str  # "added", "modified", "deleted"
    additions: int = 0
    deletions: int = 0
    diff_content: str = ""


@dataclass
class ReviewResult:
    """Result of reviewing a task's changes."""

    requires_confirmation: bool
    risk_level: RiskLevel
    risk_events: list[RiskEvent]
    pending_confirmations: list[PendingConfirmation]
    changed_files: list[DiffFile]
    summary: str


class SentryReviewer:
    """
    Reviews task results for risks and triggers confirmations.

    The Sentry acts as a watchdog that:
    - Analyzes git diffs from completed tasks
    - Detects high-risk file changes
    - Creates risk events and confirmation requests
    - Pauses execution when human input is needed
    """

    def __init__(
        self,
        config: Optional[SentryConfig] = None,
        risk_detector: Optional[RiskDetector] = None,
    ):
        self.config = config or SentryConfig()
        self.risk_detector = risk_detector or RiskDetector(
            self.config.high_risk_patterns_file
        )

    def review_task_result(
        self,
        task_id: str,
        result: TaskResult,
    ) -> ReviewResult:
        """
        Review a task's result for risks.

        Args:
            task_id: The task identifier.
            result: The task execution result.

        Returns:
            ReviewResult with risk assessment and any required confirmations.
        """
        logger.info("Reviewing task result", task_id=task_id)

        # Parse the diff to extract changed files
        changed_files = self._parse_diff(result.diff) if result.diff else []

        # Also include files from result.files_changed if not in diff
        diff_paths = {f.path for f in changed_files}
        for path in result.files_changed:
            if path not in diff_paths:
                changed_files.append(DiffFile(path=path, change_type="modified"))

        file_paths = [f.path for f in changed_files]

        # Check risk levels
        requires_confirm, risk_level, risky_files = self.risk_detector.requires_confirmation(
            file_paths, self.config.auto_pause_on_risk
        )

        # Build risk events
        risk_events = self._create_risk_events(
            task_id, changed_files, risky_files, risk_level, result.diff
        )

        # Build pending confirmations if needed
        pending_confirmations = []
        if requires_confirm and risky_files:
            confirmation = self._create_confirmation(
                task_id, risk_level, risky_files, changed_files, result.diff
            )
            pending_confirmations.append(confirmation)

        # Generate summary
        summary = self._generate_summary(
            changed_files, risk_level, len(risk_events), requires_confirm
        )

        logger.info(
            "Review complete",
            task_id=task_id,
            risk_level=risk_level.value,
            requires_confirmation=requires_confirm,
            risky_files=risky_files,
        )

        return ReviewResult(
            requires_confirmation=requires_confirm,
            risk_level=risk_level,
            risk_events=risk_events,
            pending_confirmations=pending_confirmations,
            changed_files=changed_files,
            summary=summary,
        )

    def _parse_diff(self, diff: str) -> list[DiffFile]:
        """Parse a git diff to extract file changes."""
        files: list[DiffFile] = []

        if not diff:
            return files

        # Split by file headers
        file_pattern = re.compile(
            r"diff --git a/(.+?) b/(.+?)$",
            re.MULTILINE,
        )

        matches = list(file_pattern.finditer(diff))

        for i, match in enumerate(matches):
            old_path = match.group(1)
            new_path = match.group(2)

            # Get the diff content for this file
            start = match.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(diff)
            file_diff = diff[start:end]

            # Determine change type
            change_type = self._determine_change_type(file_diff, old_path, new_path)

            # Count additions/deletions
            additions = len(re.findall(r"^\+[^+]", file_diff, re.MULTILINE))
            deletions = len(re.findall(r"^-[^-]", file_diff, re.MULTILINE))

            files.append(
                DiffFile(
                    path=new_path,
                    change_type=change_type,
                    additions=additions,
                    deletions=deletions,
                    diff_content=file_diff.strip(),
                )
            )

        return files

    def _determine_change_type(
        self, file_diff: str, old_path: str, new_path: str
    ) -> str:
        """Determine if a file was added, modified, or deleted."""
        if "new file mode" in file_diff:
            return "added"
        if "deleted file mode" in file_diff:
            return "deleted"
        if old_path != new_path:
            return "renamed"
        return "modified"

    def _create_risk_events(
        self,
        task_id: str,
        changed_files: list[DiffFile],
        risky_files: list[str],
        risk_level: RiskLevel,
        full_diff: Optional[str],
    ) -> list[RiskEvent]:
        """Create risk events for detected risky changes."""
        events = []

        if risk_level == RiskLevel.LOW:
            return events

        # Create event for each risky file
        for file_path in risky_files:
            # Find the corresponding DiffFile
            diff_file = next(
                (f for f in changed_files if f.path == file_path), None
            )

            # Get snippet of the diff
            diff_snippet = None
            if diff_file and diff_file.diff_content:
                lines = diff_file.diff_content.split("\n")
                snippet_lines = lines[: self.config.risk_diff_context_lines * 2]
                diff_snippet = "\n".join(snippet_lines)
                if len(lines) > len(snippet_lines):
                    diff_snippet += f"\n... ({len(lines) - len(snippet_lines)} more lines)"

            reason = self.risk_detector.get_risk_reason(file_path)

            event = RiskEvent(
                id=f"risk-{uuid.uuid4().hex[:8]}",
                task_id=task_id,
                risk_level=self.risk_detector.get_risk_level(file_path),
                files=[file_path],
                reason=reason,
                diff_snippet=diff_snippet,
                detected_at=datetime.utcnow(),
            )
            events.append(event)

        return events

    def _create_confirmation(
        self,
        task_id: str,
        risk_level: RiskLevel,
        risky_files: list[str],
        changed_files: list[DiffFile],
        full_diff: Optional[str],
    ) -> PendingConfirmation:
        """Create a confirmation request for risky changes."""
        # Determine confirmation type based on file patterns
        conf_type = self._infer_confirmation_type(risky_files)

        # Build detailed message
        file_summary = []
        for path in risky_files:
            diff_file = next((f for f in changed_files if f.path == path), None)
            if diff_file:
                file_summary.append(
                    f"  - {path} ({diff_file.change_type}, "
                    f"+{diff_file.additions}/-{diff_file.deletions})"
                )
            else:
                file_summary.append(f"  - {path}")

        message = (
            f"Task {task_id} modified {risk_level.value}-risk files:\n"
            + "\n".join(file_summary)
            + "\n\nPlease review the changes and approve or reject."
        )

        # Prepare details dict with context
        details = {
            "risk_level": risk_level.value,
            "files": risky_files,
            "total_files_changed": len(changed_files),
        }

        # Add diff snippets for critical files
        if risk_level == RiskLevel.CRITICAL:
            snippets = {}
            for path in risky_files:
                diff_file = next(
                    (f for f in changed_files if f.path == path), None
                )
                if diff_file and diff_file.diff_content:
                    lines = diff_file.diff_content.split("\n")
                    snippets[path] = "\n".join(
                        lines[: self.config.risk_diff_context_lines * 3]
                    )
            if snippets:
                details["diff_snippets"] = snippets

        return PendingConfirmation(
            id=f"confirm-{uuid.uuid4().hex[:8]}",
            confirmation_type=conf_type,
            message=message,
            details=details,
            task_id=task_id,
            created_at=datetime.utcnow(),
        )

    def _infer_confirmation_type(self, files: list[str]) -> ConfirmationType:
        """Infer the type of confirmation based on file patterns."""
        for path in files:
            lower = path.lower()

            if "migration" in lower or "schema" in lower or "alembic" in lower:
                return ConfirmationType.SCHEMA_CHANGE

            if any(
                p in lower
                for p in [".env", "credentials", "secrets", ".pem", ".key"]
            ):
                return ConfirmationType.HIGH_RISK_FILE

            if any(p in lower for p in ["auth", "permission", "security"]):
                return ConfirmationType.HIGH_RISK_FILE

        return ConfirmationType.HIGH_RISK_FILE

    def _generate_summary(
        self,
        changed_files: list[DiffFile],
        risk_level: RiskLevel,
        num_risk_events: int,
        requires_confirmation: bool,
    ) -> str:
        """Generate a human-readable summary of the review."""
        total_additions = sum(f.additions for f in changed_files)
        total_deletions = sum(f.deletions for f in changed_files)

        parts = [
            f"Changed {len(changed_files)} files (+{total_additions}/-{total_deletions})",
            f"Risk level: {risk_level.value}",
        ]

        if num_risk_events:
            parts.append(f"Risk events: {num_risk_events}")

        if requires_confirmation:
            parts.append("⚠️ Requires confirmation")

        return " | ".join(parts)

    def review_multiple(
        self,
        results: dict[str, TaskResult],
    ) -> dict[str, ReviewResult]:
        """Review multiple task results.

        Args:
            results: Dict mapping task_id to TaskResult.

        Returns:
            Dict mapping task_id to ReviewResult.
        """
        return {
            task_id: self.review_task_result(task_id, result)
            for task_id, result in results.items()
        }

    def should_pause_execution(self, review_result: ReviewResult) -> bool:
        """Determine if execution should pause based on review."""
        if review_result.requires_confirmation:
            return True

        # Also pause on critical risk even if somehow confirmation wasn't triggered
        if review_result.risk_level == RiskLevel.CRITICAL:
            return True

        return False
