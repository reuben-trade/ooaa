"""GitHub PR comment polling for automated review handling."""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import AsyncIterator, Optional, Union

import structlog

from src.github.pr_manager import PRComment, PRManager, PRReview

logger = structlog.get_logger()


@dataclass
class NewComment:
    """Represents a new comment that hasn't been seen before."""

    comment: PRComment
    pr_number: int
    is_review_comment: bool = False


@dataclass
class NewReview:
    """Represents a new review that hasn't been seen before."""

    review: PRReview
    pr_number: int


# Type alias for any new PR activity
NewActivity = Union[NewComment, NewReview]


@dataclass
class CommentPoller:
    """
    Polls GitHub PRs for new comments and reviews.

    Tracks which comments/reviews have been seen and yields only new ones.
    Supports both single-shot polling and continuous async iteration.

    Example usage:
        poller = CommentPoller(pr_manager, poll_interval=30.0)

        # Single-shot: get new comments
        new_comments = poller.poll_comments(pr_number=123)

        # Continuous polling with async iteration
        async for activity in poller.watch(pr_numbers=[123, 456]):
            if isinstance(activity, NewComment):
                print(f"New comment: {activity.comment.body}")
            elif isinstance(activity, NewReview):
                print(f"New review: {activity.review.state}")
    """

    pr_manager: PRManager
    poll_interval: float = 30.0  # seconds between polls

    # Track seen IDs per PR to avoid reprocessing
    _seen_comment_ids: dict[int, set[int]] = field(default_factory=dict)
    _seen_review_ids: dict[int, set[int]] = field(default_factory=dict)

    # Last poll time per PR for rate limiting
    _last_poll: dict[int, datetime] = field(default_factory=dict)

    # Control flag for stopping continuous polling
    _stop_requested: bool = field(default=False)

    def __post_init__(self) -> None:
        """Initialize tracking dictionaries."""
        if not isinstance(self._seen_comment_ids, dict):
            object.__setattr__(self, "_seen_comment_ids", {})
        if not isinstance(self._seen_review_ids, dict):
            object.__setattr__(self, "_seen_review_ids", {})
        if not isinstance(self._last_poll, dict):
            object.__setattr__(self, "_last_poll", {})
        object.__setattr__(self, "_stop_requested", False)

    def _ensure_pr_tracking(self, pr_number: int) -> None:
        """Ensure tracking sets exist for a PR."""
        if pr_number not in self._seen_comment_ids:
            self._seen_comment_ids[pr_number] = set()
        if pr_number not in self._seen_review_ids:
            self._seen_review_ids[pr_number] = set()

    def initialize_from_existing(self, pr_number: int) -> None:
        """
        Initialize seen IDs from existing comments/reviews.

        Call this before starting to poll to avoid treating existing
        comments as new.

        Args:
            pr_number: PR number to initialize tracking for
        """
        self._ensure_pr_tracking(pr_number)

        # Fetch and mark all existing comments as seen
        try:
            comments = self.pr_manager.list_comments(pr_number)
            for comment in comments:
                self._seen_comment_ids[pr_number].add(comment.id)

            reviews = self.pr_manager.list_reviews(pr_number)
            for review in reviews:
                self._seen_review_ids[pr_number].add(review.id)

            logger.info(
                "Initialized comment tracking",
                pr_number=pr_number,
                existing_comments=len(comments),
                existing_reviews=len(reviews),
            )
        except Exception as e:
            logger.warning(
                "Failed to initialize existing comments",
                pr_number=pr_number,
                error=str(e),
            )

    def poll_comments(self, pr_number: int) -> list[NewComment]:
        """
        Poll for new comments on a PR.

        Args:
            pr_number: PR number to check

        Returns:
            List of NewComment objects for comments not seen before
        """
        self._ensure_pr_tracking(pr_number)
        new_comments: list[NewComment] = []

        try:
            comments = self.pr_manager.list_comments(pr_number)

            for comment in comments:
                if comment.id not in self._seen_comment_ids[pr_number]:
                    self._seen_comment_ids[pr_number].add(comment.id)

                    # Determine if this is a review comment (has path/line)
                    is_review = comment.path is not None

                    new_comments.append(
                        NewComment(
                            comment=comment,
                            pr_number=pr_number,
                            is_review_comment=is_review,
                        )
                    )

                    logger.debug(
                        "Found new comment",
                        pr_number=pr_number,
                        comment_id=comment.id,
                        author=comment.author,
                        is_review_comment=is_review,
                    )

            self._last_poll[pr_number] = datetime.utcnow()

        except Exception as e:
            logger.error(
                "Failed to poll comments",
                pr_number=pr_number,
                error=str(e),
            )

        return new_comments

    def poll_reviews(self, pr_number: int) -> list[NewReview]:
        """
        Poll for new reviews on a PR.

        Args:
            pr_number: PR number to check

        Returns:
            List of NewReview objects for reviews not seen before
        """
        self._ensure_pr_tracking(pr_number)
        new_reviews: list[NewReview] = []

        try:
            reviews = self.pr_manager.list_reviews(pr_number)

            for review in reviews:
                if review.id not in self._seen_review_ids[pr_number]:
                    self._seen_review_ids[pr_number].add(review.id)

                    new_reviews.append(
                        NewReview(
                            review=review,
                            pr_number=pr_number,
                        )
                    )

                    logger.debug(
                        "Found new review",
                        pr_number=pr_number,
                        review_id=review.id,
                        author=review.author,
                        state=review.state,
                    )

        except Exception as e:
            logger.error(
                "Failed to poll reviews",
                pr_number=pr_number,
                error=str(e),
            )

        return new_reviews

    def poll_all(self, pr_number: int) -> list[NewActivity]:
        """
        Poll for all new activity (comments and reviews) on a PR.

        Args:
            pr_number: PR number to check

        Returns:
            List of NewComment and NewReview objects
        """
        activity: list[NewActivity] = []
        activity.extend(self.poll_comments(pr_number))
        activity.extend(self.poll_reviews(pr_number))
        return activity

    async def watch(
        self,
        pr_numbers: list[int],
        include_reviews: bool = True,
    ) -> AsyncIterator[NewActivity]:
        """
        Continuously watch PRs for new activity.

        This is an async generator that polls at the configured interval
        and yields new comments/reviews as they appear.

        Args:
            pr_numbers: List of PR numbers to watch
            include_reviews: Whether to also watch for reviews

        Yields:
            NewComment or NewReview objects as they appear
        """
        logger.info(
            "Starting comment watch",
            pr_numbers=pr_numbers,
            poll_interval=self.poll_interval,
            include_reviews=include_reviews,
        )

        # Initialize tracking for all PRs
        for pr_number in pr_numbers:
            self.initialize_from_existing(pr_number)

        self._stop_requested = False

        while not self._stop_requested:
            for pr_number in pr_numbers:
                if self._stop_requested:
                    break

                # Poll for new comments
                for new_comment in self.poll_comments(pr_number):
                    yield new_comment

                # Poll for new reviews if requested
                if include_reviews:
                    for new_review in self.poll_reviews(pr_number):
                        yield new_review

            # Wait before next poll cycle
            if not self._stop_requested:
                await asyncio.sleep(self.poll_interval)

        logger.info("Comment watch stopped")

    def stop(self) -> None:
        """Request stop of continuous watching."""
        self._stop_requested = True
        logger.debug("Stop requested for comment poller")

    def reset_tracking(self, pr_number: Optional[int] = None) -> None:
        """
        Reset tracking state for a PR or all PRs.

        This will cause previously seen comments to be treated as new
        on the next poll.

        Args:
            pr_number: Specific PR to reset, or None to reset all
        """
        if pr_number is not None:
            self._seen_comment_ids.pop(pr_number, None)
            self._seen_review_ids.pop(pr_number, None)
            self._last_poll.pop(pr_number, None)
            logger.debug("Reset tracking for PR", pr_number=pr_number)
        else:
            self._seen_comment_ids.clear()
            self._seen_review_ids.clear()
            self._last_poll.clear()
            logger.debug("Reset all tracking")

    def get_seen_count(self, pr_number: int) -> tuple[int, int]:
        """
        Get count of seen comments and reviews for a PR.

        Args:
            pr_number: PR number to check

        Returns:
            Tuple of (comment_count, review_count)
        """
        comments = len(self._seen_comment_ids.get(pr_number, set()))
        reviews = len(self._seen_review_ids.get(pr_number, set()))
        return comments, reviews

    def get_last_poll_time(self, pr_number: int) -> Optional[datetime]:
        """
        Get the last poll time for a PR.

        Args:
            pr_number: PR number to check

        Returns:
            Datetime of last poll, or None if never polled
        """
        return self._last_poll.get(pr_number)
