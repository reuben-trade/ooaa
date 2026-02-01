"""Git worktree management for task isolation."""

import subprocess
from pathlib import Path
from typing import Optional

import structlog

from src.state.schema import Task

logger = structlog.get_logger()


class WorktreeError(Exception):
    """Error during worktree operations."""

    pass


class WorktreeManager:
    """
    Manages git worktrees for task isolation.

    Each task gets its own worktree with a dedicated branch,
    allowing parallel execution without conflicts.
    """

    def __init__(
        self,
        repo_path: Path,
        worktrees_dir: Optional[Path] = None,
    ):
        self.repo_path = repo_path
        self.worktrees_dir = worktrees_dir or repo_path / ".trees"
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)

    def create_worktree(
        self,
        task_id: str,
        base_branch: str = "main",
    ) -> Path:
        """
        Create an isolated worktree for a task.

        Args:
            task_id: Unique task identifier
            base_branch: Branch to base the worktree on

        Returns:
            Path to the created worktree
        """
        worktree_path = self.worktrees_dir / f"task-{task_id}"
        branch_name = f"task/{task_id}"

        if worktree_path.exists():
            logger.warning("Worktree already exists", task_id=task_id)
            return worktree_path

        logger.info(
            "Creating worktree",
            task_id=task_id,
            base_branch=base_branch,
            path=str(worktree_path),
        )

        try:
            # Create new branch and worktree
            result = subprocess.run(
                [
                    "git",
                    "worktree",
                    "add",
                    "-b",
                    branch_name,
                    str(worktree_path),
                    base_branch,
                ],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                check=True,
            )
            logger.debug("Worktree created", stdout=result.stdout)

        except subprocess.CalledProcessError as e:
            logger.error(
                "Failed to create worktree",
                task_id=task_id,
                stderr=e.stderr,
            )
            raise WorktreeError(f"Failed to create worktree: {e.stderr}")

        return worktree_path

    def inject_task_context(
        self,
        worktree_path: Path,
        task: Task,
        additional_context: Optional[dict] = None,
    ) -> None:
        """
        Create .claude.task.md with task-specific instructions.

        This file provides focused context to Claude Code for the task.
        """
        context_parts = [
            f"# Task: {task.title}",
            "",
            "## Instructions",
            task.description,
            "",
            "## Prompt",
            task.prompt,
            "",
        ]

        if task.target_files:
            context_parts.extend([
                "## Target Files",
                "Focus on these files:",
                "",
            ])
            for f in task.target_files:
                context_parts.append(f"- {f}")
            context_parts.append("")

        if additional_context:
            context_parts.extend([
                "## Additional Context",
                "",
            ])
            for key, value in additional_context.items():
                context_parts.append(f"### {key}")
                context_parts.append(str(value))
                context_parts.append("")

        context_parts.extend([
            "## Completion",
            "When done:",
            "1. Stage your changes with `git add`",
            "2. Commit with a descriptive message",
            "3. Exit",
        ])

        task_md_path = worktree_path / ".claude.task.md"
        task_md_path.write_text("\n".join(context_parts))

        logger.debug("Task context injected", path=str(task_md_path))

    def get_diff(self, task_id: str) -> str:
        """
        Get git diff for worktree changes.

        Returns the diff of all uncommitted changes in the worktree.
        """
        worktree_path = self.worktrees_dir / f"task-{task_id}"

        if not worktree_path.exists():
            logger.warning("Worktree not found for diff", task_id=task_id)
            return ""

        try:
            result = subprocess.run(
                ["git", "diff", "HEAD"],
                cwd=worktree_path,
                capture_output=True,
                text=True,
            )
            return result.stdout
        except subprocess.CalledProcessError as e:
            logger.error("Failed to get diff", task_id=task_id, error=e.stderr)
            return ""

    def get_changed_files(self, task_id: str) -> list[str]:
        """Get list of changed files in worktree."""
        worktree_path = self.worktrees_dir / f"task-{task_id}"

        if not worktree_path.exists():
            return []

        try:
            result = subprocess.run(
                ["git", "diff", "--name-only", "HEAD"],
                cwd=worktree_path,
                capture_output=True,
                text=True,
            )
            return [f.strip() for f in result.stdout.splitlines() if f.strip()]
        except subprocess.CalledProcessError:
            return []

    def commit_changes(
        self,
        task_id: str,
        message: str,
    ) -> Optional[str]:
        """
        Commit changes in worktree.

        Returns commit SHA if successful, None otherwise.
        """
        worktree_path = self.worktrees_dir / f"task-{task_id}"

        if not worktree_path.exists():
            logger.warning("Worktree not found for commit", task_id=task_id)
            return None

        try:
            # Stage all changes
            subprocess.run(
                ["git", "add", "-A"],
                cwd=worktree_path,
                check=True,
            )

            # Commit
            result = subprocess.run(
                ["git", "commit", "-m", message],
                cwd=worktree_path,
                capture_output=True,
                text=True,
                check=True,
            )

            # Get commit SHA
            sha_result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=worktree_path,
                capture_output=True,
                text=True,
            )
            commit_sha = sha_result.stdout.strip()

            logger.info(
                "Changes committed",
                task_id=task_id,
                commit_sha=commit_sha[:8],
            )
            return commit_sha

        except subprocess.CalledProcessError as e:
            logger.error(
                "Failed to commit changes",
                task_id=task_id,
                stderr=e.stderr,
            )
            return None

    def cleanup_worktree(self, task_id: str, force: bool = False) -> None:
        """
        Remove worktree after task completion.

        Args:
            task_id: Task identifier
            force: Force removal even with uncommitted changes
        """
        worktree_path = self.worktrees_dir / f"task-{task_id}"

        if not worktree_path.exists():
            return

        logger.info("Cleaning up worktree", task_id=task_id)

        try:
            cmd = ["git", "worktree", "remove", str(worktree_path)]
            if force:
                cmd.append("--force")

            subprocess.run(
                cmd,
                cwd=self.repo_path,
                check=True,
            )

            # Also try to delete the branch
            branch_name = f"task/{task_id}"
            subprocess.run(
                ["git", "branch", "-D", branch_name],
                cwd=self.repo_path,
                capture_output=True,  # Suppress errors if branch doesn't exist
            )

        except subprocess.CalledProcessError as e:
            logger.warning(
                "Failed to cleanup worktree",
                task_id=task_id,
                error=str(e),
            )

    def list_worktrees(self) -> list[dict]:
        """List all active worktrees."""
        try:
            result = subprocess.run(
                ["git", "worktree", "list", "--porcelain"],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
            )

            worktrees = []
            current = {}

            for line in result.stdout.splitlines():
                if line.startswith("worktree "):
                    if current:
                        worktrees.append(current)
                    current = {"path": line[9:]}
                elif line.startswith("HEAD "):
                    current["head"] = line[5:]
                elif line.startswith("branch "):
                    current["branch"] = line[7:]

            if current:
                worktrees.append(current)

            return worktrees

        except subprocess.CalledProcessError:
            return []
