"""GitHub PR review response handling."""

import asyncio
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional

import structlog

from src.github.comment_poller import NewActivity, NewComment, NewReview
from src.github.pr_manager import PRComment, PRManager, PRReview
from src.state.manager import StateManager
from src.state.schema import Task, TaskPriority, TaskResult, TaskStatus
from src.worker.pool import WorkerPool

logger = structlog.get_logger()


class CommentType(str, Enum):
    """Classification of comment intent."""

    FIX_REQUEST = "fix_request"  # Requires code changes
    QUESTION = "question"  # Needs clarification response
    SUGGESTION = "suggestion"  # Optional improvement
    APPROVAL = "approval"  # Positive feedback
    INFORMATIONAL = "informational"  # No action needed


@dataclass
class ParsedComment:
    """A parsed and classified review comment."""

    comment: PRComment
    comment_type: CommentType
    pr_number: int
    file_path: Optional[str] = None
    line_number: Optional[int] = None
    extracted_request: Optional[str] = None
    confidence: float = 0.5

    @property
    def is_actionable(self) -> bool:
        """Check if this comment requires action."""
        return self.comment_type in (
            CommentType.FIX_REQUEST,
            CommentType.SUGGESTION,
        )

    @property
    def requires_code_change(self) -> bool:
        """Check if this comment requires code changes."""
        return self.comment_type == CommentType.FIX_REQUEST


@dataclass
class FixTask:
    """A fix task created from a review comment."""

    task: Task
    comment: ParsedComment
    pr_number: int


@dataclass
class FixResult:
    """Result of processing a fix task."""

    fix_task: FixTask
    success: bool
    task_result: Optional[TaskResult] = None
    error: Optional[str] = None
    response_comment: Optional[str] = None


@dataclass
class ReviewResponder:
    """
    Responds to GitHub PR review comments by creating fix tasks.

    Parses review comments to identify actionable requests,
    creates tasks for workers to address them, and posts
    results back to the PR.

    Example usage:
        responder = ReviewResponder(
            pr_manager=pr_manager,
            worker_pool=worker_pool,
            state_manager=state_manager,
        )

        # Process new comments
        async for result in responder.process_activity(activity_list):
            print(f"Fixed: {result.success}")

        # Or handle single comment
        fix_result = await responder.handle_comment(new_comment)
    """

    pr_manager: PRManager
    worker_pool: WorkerPool
    state_manager: StateManager

    # Configuration
    auto_respond: bool = True  # Automatically post responses to PR
    create_tasks_for_suggestions: bool = False  # Treat suggestions as fix requests
    min_confidence_for_action: float = 0.6  # Minimum confidence to act

    # Patterns for classifying comments
    _fix_patterns: list[re.Pattern] = field(default_factory=list)
    _question_patterns: list[re.Pattern] = field(default_factory=list)
    _approval_patterns: list[re.Pattern] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Initialize regex patterns for comment classification."""
        # Fix request patterns
        self._fix_patterns = [
            re.compile(r"\bplease\s+(fix|change|update|remove|add|rename)\b", re.I),
            re.compile(r"\bshould\s+(be|use|have|return)\b", re.I),
            re.compile(r"\bneed(?:s)?\s+to\b", re.I),
            re.compile(r"\bmust\s+(be|have|use)\b", re.I),
            re.compile(r"\bcan\s+you\s+(fix|change|update)\b", re.I),
            re.compile(r"\bthis\s+(is\s+)?(wrong|incorrect|broken)\b", re.I),
            re.compile(r"\bmissing\b", re.I),
            re.compile(r"\bunused\b", re.I),
            re.compile(r"\bredundant\b", re.I),
            re.compile(r"\b(bug|error|issue)\b", re.I),
        ]

        # Question patterns
        self._question_patterns = [
            re.compile(r"\?\s*$"),
            re.compile(r"\bwhy\s+(is|does|did|are|do)\b", re.I),
            re.compile(r"\bwhat\s+(is|does|are)\b", re.I),
            re.compile(r"\bhow\s+(does|is|do|should)\b", re.I),
            re.compile(r"\bcan\s+you\s+explain\b", re.I),
            re.compile(r"\bcould\s+you\s+(clarify|explain)\b", re.I),
        ]

        # Approval patterns
        self._approval_patterns = [
            re.compile(r"\blgtm\b", re.I),
            re.compile(r"\blooks\s+good\b", re.I),
            re.compile(r"\bnice\s+(work|job)\b", re.I),
            re.compile(r"\b(great|awesome|perfect)\b", re.I),
            re.compile(r"\bapproved?\b", re.I),
            re.compile(r"\bship\s+it\b", re.I),
            re.compile(r"^\s*\+1\s*$"),
            re.compile(r"^:(?:thumbsup|\+1):$"),
        ]

    def parse_comment(
        self,
        comment: PRComment,
        pr_number: int,
        is_review_comment: bool = False,
    ) -> ParsedComment:
        """
        Parse and classify a comment.

        Args:
            comment: The PR comment to parse
            pr_number: PR number the comment belongs to
            is_review_comment: Whether this is an inline review comment

        Returns:
            ParsedComment with classification and metadata
        """
        body = comment.body.strip()
        confidence = 0.5

        # Check approval patterns first (short-circuit)
        for pattern in self._approval_patterns:
            if pattern.search(body):
                return ParsedComment(
                    comment=comment,
                    comment_type=CommentType.APPROVAL,
                    pr_number=pr_number,
                    file_path=comment.path,
                    line_number=comment.line,
                    confidence=0.9,
                )

        # Check for fix request patterns
        fix_matches = sum(1 for p in self._fix_patterns if p.search(body))
        if fix_matches > 0:
            confidence = min(0.5 + (fix_matches * 0.15), 0.95)

            # Inline review comments with fix language are high confidence
            if is_review_comment and comment.path:
                confidence = min(confidence + 0.2, 0.98)

            return ParsedComment(
                comment=comment,
                comment_type=CommentType.FIX_REQUEST,
                pr_number=pr_number,
                file_path=comment.path,
                line_number=comment.line,
                extracted_request=self._extract_request(body),
                confidence=confidence,
            )

        # Check for questions
        question_matches = sum(1 for p in self._question_patterns if p.search(body))
        if question_matches > 0:
            return ParsedComment(
                comment=comment,
                comment_type=CommentType.QUESTION,
                pr_number=pr_number,
                file_path=comment.path,
                line_number=comment.line,
                confidence=0.7 + (question_matches * 0.1),
            )

        # Check for suggestions (softer language)
        suggestion_patterns = [
            re.compile(r"\bmaybe\s+(we\s+)?(could|should)\b", re.I),
            re.compile(r"\bconsider\b", re.I),
            re.compile(r"\bmight\s+(be|want)\b", re.I),
            re.compile(r"\boptionally\b", re.I),
            re.compile(r"\bnit:?\b", re.I),
            re.compile(r"\bminor:?\b", re.I),
        ]

        if any(p.search(body) for p in suggestion_patterns):
            return ParsedComment(
                comment=comment,
                comment_type=CommentType.SUGGESTION,
                pr_number=pr_number,
                file_path=comment.path,
                line_number=comment.line,
                extracted_request=self._extract_request(body),
                confidence=0.6,
            )

        # Default to informational
        return ParsedComment(
            comment=comment,
            comment_type=CommentType.INFORMATIONAL,
            pr_number=pr_number,
            file_path=comment.path,
            line_number=comment.line,
            confidence=0.5,
        )

    def _extract_request(self, body: str) -> str:
        """Extract the core request from a comment body."""
        # Remove common prefixes
        cleaned = re.sub(r"^(nit:?|minor:?|suggestion:?)\s*", "", body, flags=re.I)

        # Take first sentence or line if body is long
        lines = cleaned.split("\n")
        first_line = lines[0].strip()

        if len(first_line) > 200:
            # Truncate at sentence boundary
            sentences = re.split(r"[.!?]+", first_line)
            if sentences:
                return sentences[0].strip()

        return first_line

    def create_fix_task(self, parsed: ParsedComment) -> FixTask:
        """
        Create a Task from a parsed comment.

        Args:
            parsed: The parsed comment to create a task for

        Returns:
            FixTask containing the Task and source comment
        """
        task_id = f"fix-{parsed.comment.id}-{uuid.uuid4().hex[:8]}"

        # Build context for the prompt
        context_parts = []

        if parsed.file_path:
            context_parts.append(f"File: {parsed.file_path}")
            if parsed.line_number:
                context_parts.append(f"Line: {parsed.line_number}")

        context_parts.append(f"Reviewer comment: {parsed.comment.body}")

        if parsed.extracted_request:
            context_parts.append(f"Core request: {parsed.extracted_request}")

        context = "\n".join(context_parts)

        # Build the prompt
        if parsed.file_path:
            prompt = f"""Address this code review comment on PR #{parsed.pr_number}.

{context}

Instructions:
1. Read the file at {parsed.file_path}
2. Understand the reviewer's concern
3. Make the necessary changes to address the feedback
4. Ensure the fix doesn't break existing functionality
5. Commit the changes with a clear message referencing the review comment

If the comment is unclear or you need more context, explain what clarification is needed."""
        else:
            prompt = f"""Address this PR review comment on PR #{parsed.pr_number}.

{context}

Instructions:
1. Understand what the reviewer is asking for
2. Make the necessary changes to address the feedback
3. Ensure the fix doesn't break existing functionality
4. Commit the changes with a clear message referencing the review comment

If the comment is unclear or you need more context, explain what clarification is needed."""

        # Determine priority based on comment type
        priority = TaskPriority.MEDIUM
        if parsed.comment_type == CommentType.FIX_REQUEST:
            if parsed.confidence > 0.8:
                priority = TaskPriority.HIGH
        elif parsed.comment_type == CommentType.SUGGESTION:
            priority = TaskPriority.LOW

        task = Task(
            id=task_id,
            title=f"Fix: {parsed.extracted_request or parsed.comment.body[:50]}...",
            description=f"Address review comment from {parsed.comment.author}",
            prompt=prompt,
            priority=priority,
            target_files=[parsed.file_path] if parsed.file_path else [],
        )

        return FixTask(
            task=task,
            comment=parsed,
            pr_number=parsed.pr_number,
        )

    async def handle_comment(self, new_comment: NewComment) -> Optional[FixResult]:
        """
        Handle a single new comment.

        Parses the comment, creates a fix task if needed,
        executes the fix, and posts the result.

        Args:
            new_comment: The new comment to handle

        Returns:
            FixResult if a fix was attempted, None otherwise
        """
        logger.info(
            "Handling review comment",
            comment_id=new_comment.comment.id,
            pr_number=new_comment.pr_number,
            author=new_comment.comment.author,
        )

        # Parse the comment
        parsed = self.parse_comment(
            new_comment.comment,
            new_comment.pr_number,
            is_review_comment=new_comment.is_review_comment,
        )

        logger.debug(
            "Comment classified",
            comment_id=new_comment.comment.id,
            comment_type=parsed.comment_type,
            confidence=parsed.confidence,
        )

        # Check if we should act on this comment
        if not self._should_process(parsed):
            logger.debug(
                "Skipping comment",
                comment_id=new_comment.comment.id,
                reason="not actionable or low confidence",
            )
            return None

        # Create fix task
        fix_task = self.create_fix_task(parsed)

        # Add to state
        await self.state_manager.add_task(fix_task.task)

        # Execute the fix
        result = await self._execute_fix(fix_task)

        # Post response to PR
        if self.auto_respond:
            await self._post_result(result)

        return result

    async def handle_review(self, new_review: NewReview) -> list[FixResult]:
        """
        Handle a new review submission.

        Processes reviews that request changes.

        Args:
            new_review: The new review to handle

        Returns:
            List of FixResults for any fixes attempted
        """
        results: list[FixResult] = []

        # Only act on CHANGES_REQUESTED reviews with body content
        if new_review.review.state != "CHANGES_REQUESTED":
            logger.debug(
                "Skipping review",
                review_id=new_review.review.id,
                state=new_review.review.state,
            )
            return results

        if not new_review.review.body:
            logger.debug(
                "Skipping review without body",
                review_id=new_review.review.id,
            )
            return results

        logger.info(
            "Handling changes requested review",
            review_id=new_review.review.id,
            pr_number=new_review.pr_number,
            author=new_review.review.author,
        )

        # Create a synthetic comment from the review body
        synthetic_comment = PRComment(
            id=new_review.review.id,
            author=new_review.review.author,
            body=new_review.review.body,
            created_at=new_review.review.submitted_at or datetime.utcnow(),
            updated_at=new_review.review.submitted_at or datetime.utcnow(),
        )

        # Parse as a comment
        parsed = self.parse_comment(
            synthetic_comment,
            new_review.pr_number,
            is_review_comment=False,
        )

        # Force as fix request since it's CHANGES_REQUESTED
        parsed.comment_type = CommentType.FIX_REQUEST
        parsed.confidence = 0.9

        if self._should_process(parsed):
            fix_task = self.create_fix_task(parsed)
            await self.state_manager.add_task(fix_task.task)
            result = await self._execute_fix(fix_task)

            if self.auto_respond:
                await self._post_result(result)

            results.append(result)

        return results

    async def process_activity(
        self,
        activities: list[NewActivity],
    ) -> list[FixResult]:
        """
        Process a batch of new PR activity.

        Args:
            activities: List of new comments and reviews

        Returns:
            List of FixResults for all fixes attempted
        """
        results: list[FixResult] = []

        for activity in activities:
            if isinstance(activity, NewComment):
                result = await self.handle_comment(activity)
                if result:
                    results.append(result)
            elif isinstance(activity, NewReview):
                review_results = await self.handle_review(activity)
                results.extend(review_results)

        return results

    def _should_process(self, parsed: ParsedComment) -> bool:
        """Determine if a parsed comment should be processed."""
        # Skip non-actionable comments
        if not parsed.is_actionable:
            return False

        # Check confidence threshold
        if parsed.confidence < self.min_confidence_for_action:
            return False

        # Handle suggestions based on config
        if parsed.comment_type == CommentType.SUGGESTION:
            return self.create_tasks_for_suggestions

        return True

    async def _execute_fix(self, fix_task: FixTask) -> FixResult:
        """Execute a fix task using the worker pool."""
        logger.info(
            "Executing fix task",
            task_id=fix_task.task.id,
            comment_id=fix_task.comment.comment.id,
        )

        try:
            # Submit to worker pool
            async for task, result in self.worker_pool.submit_tasks([fix_task.task]):
                logger.info(
                    "Fix task completed",
                    task_id=task.id,
                    status=result.status,
                )

                return FixResult(
                    fix_task=fix_task,
                    success=result.status == TaskStatus.COMPLETED,
                    task_result=result,
                    response_comment=self._build_response_comment(fix_task, result),
                )

            # No results (shouldn't happen)
            return FixResult(
                fix_task=fix_task,
                success=False,
                error="No result from worker pool",
            )

        except Exception as e:
            logger.error(
                "Fix task failed",
                task_id=fix_task.task.id,
                error=str(e),
            )
            return FixResult(
                fix_task=fix_task,
                success=False,
                error=str(e),
            )

    async def _post_result(self, result: FixResult) -> None:
        """Post fix result as a comment on the PR."""
        if not result.response_comment:
            return

        try:
            self.pr_manager.add_comment(
                result.fix_task.pr_number,
                result.response_comment,
            )
            logger.info(
                "Posted fix result to PR",
                pr_number=result.fix_task.pr_number,
                success=result.success,
            )
        except Exception as e:
            logger.error(
                "Failed to post result comment",
                pr_number=result.fix_task.pr_number,
                error=str(e),
            )

    def _build_response_comment(
        self,
        fix_task: FixTask,
        result: TaskResult,
    ) -> str:
        """Build a response comment for the PR."""
        comment = fix_task.comment.comment

        if result.status == TaskStatus.COMPLETED:
            response = f"✅ **Addressed review comment**\n\n"
            response += f"> {comment.body[:200]}{'...' if len(comment.body) > 200 else ''}\n\n"

            if result.files_changed:
                response += "**Files modified:**\n"
                for f in result.files_changed[:10]:
                    response += f"- `{f}`\n"
                if len(result.files_changed) > 10:
                    response += f"- ... and {len(result.files_changed) - 10} more\n"
                response += "\n"

            if result.commit_sha:
                response += f"**Commit:** `{result.commit_sha}`\n"

            response += "\n---\n*🤖 Auto-generated by Agent Orchestrator*"

        else:
            response = f"⚠️ **Could not automatically address review comment**\n\n"
            response += f"> {comment.body[:200]}{'...' if len(comment.body) > 200 else ''}\n\n"

            if result.error:
                response += f"**Error:** {result.error}\n\n"

            response += "Please review manually or provide more details.\n"
            response += "\n---\n*🤖 Auto-generated by Agent Orchestrator*"

        return response

    def get_pending_fix_tasks(self) -> list[str]:
        """Get IDs of fix tasks that haven't been processed yet."""
        state = self.state_manager.state
        return [
            task_id
            for task_id, task in state.tasks.items()
            if task_id.startswith("fix-") and task.status == TaskStatus.PENDING
        ]
