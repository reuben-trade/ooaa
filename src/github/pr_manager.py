"""GitHub Pull Request management via gh CLI."""

import json
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import structlog

logger = structlog.get_logger()


class PRError(Exception):
    """Error during PR operations."""

    pass


class GHCLINotFoundError(PRError):
    """gh CLI not found or not authenticated."""

    pass


@dataclass
class PRComment:
    """A comment on a pull request."""

    id: int
    author: str
    body: str
    created_at: datetime
    updated_at: datetime
    path: Optional[str] = None  # File path for review comments
    line: Optional[int] = None  # Line number for review comments
    in_reply_to_id: Optional[int] = None

    @classmethod
    def from_gh_json(cls, data: dict) -> "PRComment":
        """Create PRComment from gh CLI JSON output."""
        return cls(
            id=data["id"],
            author=data.get("author", {}).get("login", "unknown"),
            body=data.get("body", ""),
            created_at=datetime.fromisoformat(
                data["createdAt"].replace("Z", "+00:00")
            ),
            updated_at=datetime.fromisoformat(
                data["updatedAt"].replace("Z", "+00:00")
            ),
            path=data.get("path"),
            line=data.get("line"),
            in_reply_to_id=data.get("replyTo", {}).get("id") if data.get("replyTo") else None,
        )


@dataclass
class PRReview:
    """A review on a pull request."""

    id: int
    author: str
    state: str  # APPROVED, CHANGES_REQUESTED, COMMENTED, PENDING
    body: str
    submitted_at: Optional[datetime]
    comments: list[PRComment]

    @classmethod
    def from_gh_json(cls, data: dict) -> "PRReview":
        """Create PRReview from gh CLI JSON output."""
        submitted = data.get("submittedAt")
        return cls(
            id=data["id"],
            author=data.get("author", {}).get("login", "unknown"),
            state=data.get("state", "COMMENTED"),
            body=data.get("body", ""),
            submitted_at=(
                datetime.fromisoformat(submitted.replace("Z", "+00:00"))
                if submitted
                else None
            ),
            comments=[],  # Reviews with comments loaded separately
        )


@dataclass
class PullRequest:
    """A GitHub pull request."""

    number: int
    title: str
    body: str
    state: str  # OPEN, CLOSED, MERGED
    head_branch: str
    base_branch: str
    url: str
    author: str
    created_at: datetime
    updated_at: datetime
    merged_at: Optional[datetime] = None
    draft: bool = False
    mergeable: Optional[str] = None  # MERGEABLE, CONFLICTING, UNKNOWN
    additions: int = 0
    deletions: int = 0
    changed_files: int = 0

    @classmethod
    def from_gh_json(cls, data: dict) -> "PullRequest":
        """Create PullRequest from gh CLI JSON output."""
        merged = data.get("mergedAt")
        return cls(
            number=data["number"],
            title=data["title"],
            body=data.get("body", ""),
            state=data["state"],
            head_branch=data["headRefName"],
            base_branch=data["baseRefName"],
            url=data["url"],
            author=data.get("author", {}).get("login", "unknown"),
            created_at=datetime.fromisoformat(
                data["createdAt"].replace("Z", "+00:00")
            ),
            updated_at=datetime.fromisoformat(
                data["updatedAt"].replace("Z", "+00:00")
            ),
            merged_at=(
                datetime.fromisoformat(merged.replace("Z", "+00:00"))
                if merged
                else None
            ),
            draft=data.get("isDraft", False),
            mergeable=data.get("mergeable"),
            additions=data.get("additions", 0),
            deletions=data.get("deletions", 0),
            changed_files=data.get("changedFiles", 0),
        )


class PRManager:
    """
    Manages GitHub pull requests via the gh CLI.

    Provides methods to create, update, and query PRs and their comments.
    Requires gh CLI to be installed and authenticated.
    """

    def __init__(self, repo_path: Optional[Path] = None):
        """
        Initialize PR Manager.

        Args:
            repo_path: Path to the git repository. Defaults to current directory.
        """
        self.repo_path = repo_path or Path.cwd()
        self._verify_gh_cli()

    def _verify_gh_cli(self) -> None:
        """Verify gh CLI is installed and authenticated."""
        try:
            result = subprocess.run(
                ["gh", "auth", "status"],
                capture_output=True,
                text=True,
                cwd=self.repo_path,
            )
            if result.returncode != 0:
                logger.warning("gh CLI not authenticated", stderr=result.stderr)
                raise GHCLINotFoundError(
                    "gh CLI not authenticated. Run 'gh auth login' first."
                )
            logger.debug("gh CLI authenticated")
        except FileNotFoundError:
            raise GHCLINotFoundError(
                "gh CLI not found. Install from https://cli.github.com/"
            )

    def _run_gh(
        self,
        args: list[str],
        check: bool = True,
    ) -> subprocess.CompletedProcess:
        """
        Run a gh CLI command.

        Args:
            args: Arguments to pass to gh CLI
            check: Whether to raise on non-zero exit code

        Returns:
            CompletedProcess with command output
        """
        cmd = ["gh"] + args
        logger.debug("Running gh command", cmd=" ".join(cmd))

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=self.repo_path,
        )

        if check and result.returncode != 0:
            logger.error(
                "gh command failed",
                cmd=" ".join(cmd),
                returncode=result.returncode,
                stderr=result.stderr,
            )
            raise PRError(f"gh command failed: {result.stderr}")

        return result

    def create_pr(
        self,
        title: str,
        body: str,
        head_branch: str,
        base_branch: str = "main",
        draft: bool = False,
    ) -> PullRequest:
        """
        Create a new pull request.

        Args:
            title: PR title
            body: PR description/body
            head_branch: Branch with changes
            base_branch: Target branch to merge into
            draft: Whether to create as draft PR

        Returns:
            Created PullRequest object
        """
        logger.info(
            "Creating pull request",
            title=title,
            head=head_branch,
            base=base_branch,
            draft=draft,
        )

        args = [
            "pr",
            "create",
            "--title",
            title,
            "--body",
            body,
            "--head",
            head_branch,
            "--base",
            base_branch,
            "--json",
            "number,title,body,state,headRefName,baseRefName,url,author,createdAt,updatedAt,isDraft",
        ]

        if draft:
            args.append("--draft")

        result = self._run_gh(args)

        pr_data = json.loads(result.stdout)
        pr = PullRequest.from_gh_json(pr_data)

        logger.info("Pull request created", number=pr.number, url=pr.url)
        return pr

    def get_pr(self, pr_number: int) -> PullRequest:
        """
        Get details of a pull request.

        Args:
            pr_number: PR number to fetch

        Returns:
            PullRequest object
        """
        logger.debug("Fetching PR details", pr_number=pr_number)

        result = self._run_gh([
            "pr",
            "view",
            str(pr_number),
            "--json",
            "number,title,body,state,headRefName,baseRefName,url,author,"
            "createdAt,updatedAt,mergedAt,isDraft,mergeable,additions,"
            "deletions,changedFiles",
        ])

        pr_data = json.loads(result.stdout)
        return PullRequest.from_gh_json(pr_data)

    def list_prs(
        self,
        state: str = "open",
        limit: int = 30,
        base_branch: Optional[str] = None,
        author: Optional[str] = None,
    ) -> list[PullRequest]:
        """
        List pull requests.

        Args:
            state: Filter by state (open, closed, merged, all)
            limit: Maximum number of PRs to return
            base_branch: Filter by base branch
            author: Filter by author

        Returns:
            List of PullRequest objects
        """
        logger.debug("Listing PRs", state=state, limit=limit)

        args = [
            "pr",
            "list",
            "--state",
            state,
            "--limit",
            str(limit),
            "--json",
            "number,title,body,state,headRefName,baseRefName,url,author,"
            "createdAt,updatedAt,isDraft",
        ]

        if base_branch:
            args.extend(["--base", base_branch])
        if author:
            args.extend(["--author", author])

        result = self._run_gh(args)

        prs_data = json.loads(result.stdout)
        return [PullRequest.from_gh_json(pr) for pr in prs_data]

    def list_comments(self, pr_number: int) -> list[PRComment]:
        """
        List all comments on a pull request.

        This includes both issue comments and review comments.

        Args:
            pr_number: PR number to get comments for

        Returns:
            List of PRComment objects sorted by creation time
        """
        logger.debug("Fetching PR comments", pr_number=pr_number)

        # Get issue comments (general PR discussion)
        issue_result = self._run_gh([
            "api",
            f"repos/{{owner}}/{{repo}}/issues/{pr_number}/comments",
            "--jq",
            "[.[] | {id: .id, author: {login: .user.login}, body: .body, "
            "createdAt: .created_at, updatedAt: .updated_at}]",
        ])

        # Get review comments (inline code comments)
        review_result = self._run_gh([
            "api",
            f"repos/{{owner}}/{{repo}}/pulls/{pr_number}/comments",
            "--jq",
            "[.[] | {id: .id, author: {login: .user.login}, body: .body, "
            "createdAt: .created_at, updatedAt: .updated_at, path: .path, "
            "line: .line, replyTo: {id: .in_reply_to_id}}]",
        ])

        comments = []

        # Parse issue comments
        if issue_result.stdout.strip():
            for c in json.loads(issue_result.stdout):
                comments.append(PRComment.from_gh_json(c))

        # Parse review comments
        if review_result.stdout.strip():
            for c in json.loads(review_result.stdout):
                comments.append(PRComment.from_gh_json(c))

        # Sort by creation time
        comments.sort(key=lambda c: c.created_at)

        logger.debug("Found comments", count=len(comments), pr_number=pr_number)
        return comments

    def list_reviews(self, pr_number: int) -> list[PRReview]:
        """
        List all reviews on a pull request.

        Args:
            pr_number: PR number to get reviews for

        Returns:
            List of PRReview objects
        """
        logger.debug("Fetching PR reviews", pr_number=pr_number)

        result = self._run_gh([
            "api",
            f"repos/{{owner}}/{{repo}}/pulls/{pr_number}/reviews",
            "--jq",
            "[.[] | {id: .id, author: {login: .user.login}, state: .state, "
            "body: .body, submittedAt: .submitted_at}]",
        ])

        reviews = []
        if result.stdout.strip():
            for r in json.loads(result.stdout):
                reviews.append(PRReview.from_gh_json(r))

        logger.debug("Found reviews", count=len(reviews), pr_number=pr_number)
        return reviews

    def add_comment(self, pr_number: int, body: str) -> PRComment:
        """
        Add a comment to a pull request.

        Args:
            pr_number: PR number to comment on
            body: Comment body (markdown supported)

        Returns:
            Created PRComment object
        """
        logger.info("Adding comment to PR", pr_number=pr_number)

        result = self._run_gh([
            "pr",
            "comment",
            str(pr_number),
            "--body",
            body,
        ])

        # gh pr comment doesn't return JSON, so fetch the latest comment
        comments = self.list_comments(pr_number)
        if comments:
            return comments[-1]

        # Fallback: create a minimal comment object
        now = datetime.utcnow()
        return PRComment(
            id=0,
            author="",
            body=body,
            created_at=now,
            updated_at=now,
        )

    def add_review_comment(
        self,
        pr_number: int,
        body: str,
        commit_sha: str,
        path: str,
        line: int,
    ) -> None:
        """
        Add an inline review comment to a specific line in a PR.

        Args:
            pr_number: PR number
            body: Comment body
            commit_sha: Commit SHA to comment on
            path: File path relative to repo root
            line: Line number in the diff
        """
        logger.info(
            "Adding review comment",
            pr_number=pr_number,
            path=path,
            line=line,
        )

        self._run_gh([
            "api",
            f"repos/{{owner}}/{{repo}}/pulls/{pr_number}/comments",
            "-f",
            f"body={body}",
            "-f",
            f"commit_id={commit_sha}",
            "-f",
            f"path={path}",
            "-F",
            f"line={line}",
        ])

    def update_pr(
        self,
        pr_number: int,
        title: Optional[str] = None,
        body: Optional[str] = None,
    ) -> PullRequest:
        """
        Update a pull request's title or body.

        Args:
            pr_number: PR number to update
            title: New title (if provided)
            body: New body (if provided)

        Returns:
            Updated PullRequest object
        """
        logger.info("Updating PR", pr_number=pr_number)

        args = ["pr", "edit", str(pr_number)]

        if title:
            args.extend(["--title", title])
        if body:
            args.extend(["--body", body])

        self._run_gh(args)

        return self.get_pr(pr_number)

    def merge_pr(
        self,
        pr_number: int,
        merge_method: str = "merge",
        delete_branch: bool = True,
    ) -> bool:
        """
        Merge a pull request.

        Args:
            pr_number: PR number to merge
            merge_method: One of 'merge', 'squash', 'rebase'
            delete_branch: Whether to delete the head branch after merge

        Returns:
            True if merge succeeded
        """
        logger.info(
            "Merging PR",
            pr_number=pr_number,
            method=merge_method,
        )

        args = [
            "pr",
            "merge",
            str(pr_number),
            f"--{merge_method}",
        ]

        if delete_branch:
            args.append("--delete-branch")

        result = self._run_gh(args, check=False)

        if result.returncode != 0:
            logger.error("Failed to merge PR", pr_number=pr_number, stderr=result.stderr)
            return False

        logger.info("PR merged successfully", pr_number=pr_number)
        return True

    def close_pr(self, pr_number: int) -> PullRequest:
        """
        Close a pull request without merging.

        Args:
            pr_number: PR number to close

        Returns:
            Updated PullRequest object
        """
        logger.info("Closing PR", pr_number=pr_number)

        self._run_gh(["pr", "close", str(pr_number)])

        return self.get_pr(pr_number)

    def reopen_pr(self, pr_number: int) -> PullRequest:
        """
        Reopen a closed pull request.

        Args:
            pr_number: PR number to reopen

        Returns:
            Updated PullRequest object
        """
        logger.info("Reopening PR", pr_number=pr_number)

        self._run_gh(["pr", "reopen", str(pr_number)])

        return self.get_pr(pr_number)

    def get_pr_diff(self, pr_number: int) -> str:
        """
        Get the diff for a pull request.

        Args:
            pr_number: PR number

        Returns:
            Diff as a string
        """
        result = self._run_gh(["pr", "diff", str(pr_number)])
        return result.stdout

    def get_pr_files(self, pr_number: int) -> list[dict]:
        """
        Get list of files changed in a pull request.

        Args:
            pr_number: PR number

        Returns:
            List of file change dictionaries with keys:
            - filename: File path
            - status: added, removed, modified, renamed
            - additions: Lines added
            - deletions: Lines deleted
        """
        result = self._run_gh([
            "api",
            f"repos/{{owner}}/{{repo}}/pulls/{pr_number}/files",
            "--jq",
            "[.[] | {filename: .filename, status: .status, "
            "additions: .additions, deletions: .deletions}]",
        ])

        if result.stdout.strip():
            return json.loads(result.stdout)
        return []

    def request_reviewers(
        self,
        pr_number: int,
        reviewers: list[str],
    ) -> None:
        """
        Request reviewers for a pull request.

        Args:
            pr_number: PR number
            reviewers: List of GitHub usernames to request review from
        """
        logger.info(
            "Requesting reviewers",
            pr_number=pr_number,
            reviewers=reviewers,
        )

        args = ["pr", "edit", str(pr_number)]
        for reviewer in reviewers:
            args.extend(["--add-reviewer", reviewer])

        self._run_gh(args)

    def mark_ready(self, pr_number: int) -> PullRequest:
        """
        Mark a draft PR as ready for review.

        Args:
            pr_number: PR number

        Returns:
            Updated PullRequest object
        """
        logger.info("Marking PR ready for review", pr_number=pr_number)

        self._run_gh(["pr", "ready", str(pr_number)])

        return self.get_pr(pr_number)
