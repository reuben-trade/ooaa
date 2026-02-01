"""Confirmation workflow handling for risky operations."""

from dataclasses import dataclass
from datetime import datetime
from typing import Optional
import uuid

import structlog

from src.state.manager import StateManager
from src.state.schema import (
    ConfirmationType,
    PendingConfirmation,
    RiskLevel,
)

logger = structlog.get_logger()


@dataclass
class ConfirmationDecision:
    """Represents a user's decision on a confirmation."""

    confirmation_id: str
    approved: bool
    feedback: Optional[str] = None
    decided_at: datetime = None

    def __post_init__(self):
        if self.decided_at is None:
            self.decided_at = datetime.utcnow()


class ConfirmationHandler:
    """
    Handles confirmation workflows for risky operations.

    Provides a high-level API for:
    - Creating confirmation requests
    - Querying pending confirmations
    - Processing user decisions
    - Managing pause/resume state
    """

    def __init__(self, state_manager: StateManager):
        self.state_manager = state_manager

    async def request_confirmation(
        self,
        confirmation_type: ConfirmationType,
        message: str,
        task_id: Optional[str] = None,
        worker_id: Optional[str] = None,
        details: Optional[dict] = None,
    ) -> PendingConfirmation:
        """
        Request human confirmation for an operation.

        This will pause the system until the confirmation is resolved.

        Args:
            confirmation_type: The type of confirmation needed.
            message: Human-readable message explaining what needs confirmation.
            task_id: Associated task ID if applicable.
            worker_id: Associated worker ID if applicable.
            details: Additional context details.

        Returns:
            The created PendingConfirmation.
        """
        confirmation = PendingConfirmation(
            id=f"confirm-{uuid.uuid4().hex[:8]}",
            confirmation_type=confirmation_type,
            message=message,
            details=details or {},
            task_id=task_id,
            worker_id=worker_id,
            created_at=datetime.utcnow(),
        )

        await self.state_manager.add_confirmation(confirmation)

        logger.info(
            "Confirmation requested",
            confirmation_id=confirmation.id,
            type=confirmation_type.value,
            task_id=task_id,
        )

        return confirmation

    async def request_risk_confirmation(
        self,
        task_id: str,
        risk_level: RiskLevel,
        files: list[str],
        diff_snippets: Optional[dict[str, str]] = None,
    ) -> PendingConfirmation:
        """
        Request confirmation for high-risk file changes.

        Convenience method for the common case of risky file modifications.
        """
        file_list = "\n".join(f"  - {f}" for f in files)
        message = (
            f"Task {task_id} wants to modify {risk_level.value}-risk files:\n"
            f"{file_list}\n\n"
            "Please review and approve or reject these changes."
        )

        details = {
            "risk_level": risk_level.value,
            "files": files,
        }
        if diff_snippets:
            details["diff_snippets"] = diff_snippets

        return await self.request_confirmation(
            confirmation_type=ConfirmationType.HIGH_RISK_FILE,
            message=message,
            task_id=task_id,
            details=details,
        )

    async def get_pending(self) -> list[PendingConfirmation]:
        """Get all pending (unresolved) confirmations."""
        state = self.state_manager.state
        return [c for c in state.pending_confirmations if not c.resolved]

    async def get_by_task(self, task_id: str) -> list[PendingConfirmation]:
        """Get pending confirmations for a specific task."""
        pending = await self.get_pending()
        return [c for c in pending if c.task_id == task_id]

    async def get_by_id(self, confirmation_id: str) -> Optional[PendingConfirmation]:
        """Get a specific confirmation by ID."""
        state = self.state_manager.state
        for c in state.pending_confirmations:
            if c.id == confirmation_id:
                return c
        return None

    async def approve(
        self,
        confirmation_id: str,
        feedback: Optional[str] = None,
    ) -> ConfirmationDecision:
        """
        Approve a pending confirmation.

        If this is the last pending confirmation, the system will resume.
        """
        await self.state_manager.resolve_confirmation(
            confirmation_id, approved=True, feedback=feedback
        )

        logger.info(
            "Confirmation approved",
            confirmation_id=confirmation_id,
        )

        return ConfirmationDecision(
            confirmation_id=confirmation_id,
            approved=True,
            feedback=feedback,
        )

    async def reject(
        self,
        confirmation_id: str,
        feedback: Optional[str] = None,
    ) -> ConfirmationDecision:
        """
        Reject a pending confirmation.

        The associated task will typically need to be re-queued or cancelled.
        """
        await self.state_manager.resolve_confirmation(
            confirmation_id, approved=False, feedback=feedback
        )

        logger.warning(
            "Confirmation rejected",
            confirmation_id=confirmation_id,
            feedback=feedback,
        )

        return ConfirmationDecision(
            confirmation_id=confirmation_id,
            approved=False,
            feedback=feedback,
        )

    async def approve_all(self) -> list[ConfirmationDecision]:
        """Approve all pending confirmations."""
        pending = await self.get_pending()
        decisions = []
        for c in pending:
            decision = await self.approve(c.id)
            decisions.append(decision)
        return decisions

    async def reject_all(self, feedback: Optional[str] = None) -> list[ConfirmationDecision]:
        """Reject all pending confirmations."""
        pending = await self.get_pending()
        decisions = []
        for c in pending:
            decision = await self.reject(c.id, feedback)
            decisions.append(decision)
        return decisions

    def is_paused(self) -> bool:
        """Check if the system is paused due to pending confirmations."""
        return self.state_manager.state.paused

    async def force_resume(self) -> bool:
        """
        Force resume even with pending confirmations.

        Use with caution - this skips the confirmation workflow.
        Returns True if resumed, False if already running.
        """
        if not self.is_paused():
            return False

        # Mark all pending as resolved (neither approved nor rejected)
        state = self.state_manager.state
        for c in state.pending_confirmations:
            if not c.resolved:
                c.resolved = True
                c.feedback = "Force resumed - skipped"

        state.paused = False
        await self.state_manager.save()

        logger.warning("System force resumed, confirmations skipped")
        return True

    async def get_confirmation_summary(self) -> dict:
        """Get a summary of confirmation status."""
        state = self.state_manager.state

        pending = [c for c in state.pending_confirmations if not c.resolved]
        resolved = [c for c in state.pending_confirmations if c.resolved]
        approved = [c for c in resolved if c.approved]
        rejected = [c for c in resolved if c.approved is False]

        return {
            "total": len(state.pending_confirmations),
            "pending": len(pending),
            "approved": len(approved),
            "rejected": len(rejected),
            "system_paused": state.paused,
            "pending_details": [
                {
                    "id": c.id,
                    "type": c.confirmation_type.value,
                    "task_id": c.task_id,
                    "created_at": c.created_at.isoformat(),
                }
                for c in pending
            ],
        }
