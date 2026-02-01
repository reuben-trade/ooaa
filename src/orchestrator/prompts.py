"""Prompt management for the orchestrator brain."""

import subprocess
import structlog
from pathlib import Path
from typing import Optional

from jinja2 import Environment, FileSystemLoader, select_autoescape

from src.state.schema import GlobalState


logger = structlog.get_logger(__name__)


class PromptManager:
    """Manages prompt templates for the orchestrator."""

    def __init__(
        self,
        templates_dir: Path = Path("templates"),
        workspace_path: Path = Path("/workspace"),
    ) -> None:
        """Initialize the prompt manager.

        Args:
            templates_dir: Path to the templates directory.
            workspace_path: Path to the workspace/repository.
        """
        self.templates_dir = templates_dir
        self.workspace_path = workspace_path

        # Set up Jinja2 environment
        self._env = Environment(
            loader=FileSystemLoader(templates_dir),
            autoescape=select_autoescape(["html", "xml"]),
            trim_blocks=True,
            lstrip_blocks=True,
        )

        logger.info(
            "prompt_manager_initialized",
            templates_dir=str(templates_dir),
            workspace_path=str(workspace_path),
        )

    def get_file_tree(self, max_depth: int = 4, max_files: int = 200) -> str:
        """Get a string representation of the file tree.

        Args:
            max_depth: Maximum directory depth to traverse.
            max_files: Maximum number of files to include.

        Returns:
            String representation of the file tree.
        """
        try:
            # Use git ls-files if in a git repo
            result = subprocess.run(
                ["git", "ls-files"],
                cwd=self.workspace_path,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode == 0 and result.stdout.strip():
                files = result.stdout.strip().split("\n")[:max_files]
                return "\n".join(files)
        except (subprocess.SubprocessError, FileNotFoundError):
            pass

        # Fallback: walk directory
        files = []
        for path in self.workspace_path.rglob("*"):
            if path.is_file():
                # Skip hidden files and common ignore patterns
                parts = path.relative_to(self.workspace_path).parts
                if any(p.startswith(".") for p in parts):
                    continue
                if any(
                    p in ["node_modules", "__pycache__", "venv", ".venv", "dist", "build"]
                    for p in parts
                ):
                    continue
                if len(parts) <= max_depth:
                    files.append(str(path.relative_to(self.workspace_path)))
                    if len(files) >= max_files:
                        break

        return "\n".join(sorted(files))

    def get_claude_md(self) -> Optional[str]:
        """Get the contents of CLAUDE.md if it exists.

        Returns:
            Contents of CLAUDE.md or None.
        """
        claude_md_path = self.workspace_path / "CLAUDE.md"
        if claude_md_path.exists():
            try:
                return claude_md_path.read_text()
            except Exception as e:
                logger.warning("failed_to_read_claude_md", error=str(e))
        return None

    def render_system_prompt(self, state: GlobalState) -> str:
        """Render the main system prompt for the orchestrator.

        Args:
            state: Current global state.

        Returns:
            Rendered system prompt.
        """
        template = self._env.get_template("system_prompt.md.j2")

        return template.render(
            file_tree=self.get_file_tree(),
            claude_md=self.get_claude_md(),
            state=state,
        )

    def render_task_prompt(
        self,
        task_title: str,
        task_description: str,
        target_files: list[str],
        context: dict,
    ) -> str:
        """Render a task prompt for Claude Code workers.

        Args:
            task_title: Title of the task.
            task_description: Detailed task description.
            target_files: Files the task should focus on.
            context: Additional context from state.

        Returns:
            Rendered task prompt.
        """
        template = self._env.get_template("claude_task.md.j2")

        return template.render(
            task_title=task_title,
            task_description=task_description,
            target_files=target_files,
            context=context,
        )


# Prompt templates as constants for direct use without Jinja2
PLANNING_PROMPT = """You are an expert software architect planning the implementation of a software project.

Your task is to break down the given goal into:
1. **Milestones**: Major checkpoints that represent meaningful progress
2. **Tasks**: Atomic, executable coding tasks within each milestone

## Guidelines

### For Milestones:
- Each milestone should be independently valuable
- Order milestones by logical dependency (earlier ones enable later ones)
- A milestone is "done" when all its tasks are complete

### For Tasks:
- Each task should be completable in a single focused coding session
- Tasks should have clear acceptance criteria
- Identify file dependencies to enable parallel execution
- Tasks without dependencies can run in parallel

### Risk Awareness:
Flag any tasks that touch:
- Database schemas or migrations
- Authentication/authorization
- CI/CD configuration
- Environment variables or secrets
- Payment or billing code

These require human confirmation before execution.
"""

TASK_DECOMPOSITION_PROMPT = """Break down the following milestone into atomic, executable tasks.

Each task should:
1. Have a clear, specific goal
2. Be completable in one coding session
3. Specify which files will be modified
4. Note any dependencies on other tasks

For each task, provide a detailed prompt that a coding assistant could follow
to implement it without additional context.
"""

RISK_ANALYSIS_PROMPT = """Analyze the following code changes for potential risks.

Consider:
1. Security implications (auth, data access, input validation)
2. Data integrity (schema changes, migrations, data transformations)
3. Breaking changes (API changes, removed functionality)
4. Performance impact (N+1 queries, large data operations)
5. Configuration changes (environment variables, feature flags)

Classify the risk level and recommend whether human review is needed.
"""

REPLAN_PROMPT = """A task has failed during execution. Analyze the failure and suggest how to proceed.

Consider:
1. Is this a transient error that might succeed on retry?
2. Does the original approach need modification?
3. Are there prerequisite tasks that should have been completed first?
4. Should the task be split into smaller pieces?

Provide revised tasks if the approach needs to change.
"""
