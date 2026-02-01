"""Configuration management for the orchestrator."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml


@dataclass
class WorkerPoolConfig:
    """Configuration for the worker pool."""

    max_workers: int = 4
    task_timeout_seconds: int = 600
    poll_interval: float = 0.1


@dataclass
class SentryConfig:
    """Configuration for the sentry/review system."""

    high_risk_patterns_file: Path = Path("config/high_risk_files.yaml")
    auto_pause_on_risk: bool = True
    risk_diff_context_lines: int = 5


@dataclass
class GithubConfig:
    """Configuration for GitHub integration."""

    poll_interval_seconds: int = 60
    auto_create_pr: bool = True
    pr_draft: bool = False
    base_branch: str = "main"


@dataclass
class OrchestratorConfig:
    """Configuration for the orchestrator brain."""

    model: str = "gemini-2.5-pro"
    max_planning_retries: int = 3
    task_decomposition_depth: int = 2


@dataclass
class Settings:
    """Main settings container."""

    # Paths
    workspace_path: Path = field(default_factory=lambda: Path("/workspace"))
    state_path: Path = field(default_factory=lambda: Path("state/global_state.json"))
    worktrees_dir: Path = field(default_factory=lambda: Path(".trees"))

    # API Keys
    gemini_api_key: str = ""

    # Component configs
    worker_pool: WorkerPoolConfig = field(default_factory=WorkerPoolConfig)
    sentry: SentryConfig = field(default_factory=SentryConfig)
    github: GithubConfig = field(default_factory=GithubConfig)
    orchestrator: OrchestratorConfig = field(default_factory=OrchestratorConfig)

    # Runtime options
    log_level: str = "INFO"
    debug: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        """Load settings from environment variables."""
        settings = cls()

        # Required
        settings.gemini_api_key = os.environ.get("GEMINI_API_KEY", "")

        # Paths
        if workspace := os.environ.get("WORKSPACE_PATH"):
            settings.workspace_path = Path(workspace)
        if state := os.environ.get("STATE_PATH"):
            settings.state_path = Path(state)
        if trees := os.environ.get("WORKTREES_DIR"):
            settings.worktrees_dir = Path(trees)

        # Worker pool
        if max_workers := os.environ.get("MAX_WORKERS"):
            settings.worker_pool.max_workers = int(max_workers)
        if timeout := os.environ.get("TASK_TIMEOUT"):
            settings.worker_pool.task_timeout_seconds = int(timeout)

        # GitHub
        if poll := os.environ.get("GITHUB_POLL_INTERVAL"):
            settings.github.poll_interval_seconds = int(poll)
        if base := os.environ.get("GITHUB_BASE_BRANCH"):
            settings.github.base_branch = base

        # Orchestrator
        if model := os.environ.get("GEMINI_MODEL"):
            settings.orchestrator.model = model

        # Runtime
        if level := os.environ.get("LOG_LEVEL"):
            settings.log_level = level
        settings.debug = os.environ.get("DEBUG", "").lower() in ("true", "1", "yes")

        return settings

    def validate(self) -> list[str]:
        """Validate settings and return list of errors."""
        errors = []

        if not self.gemini_api_key:
            errors.append("GEMINI_API_KEY is required")

        if not self.workspace_path.exists():
            errors.append(f"Workspace path does not exist: {self.workspace_path}")

        return errors


def load_high_risk_patterns(path: Optional[Path] = None) -> dict[str, list[str]]:
    """Load high-risk file patterns from YAML config."""
    if path is None:
        path = Path("config/high_risk_files.yaml")

    if not path.exists():
        # Return defaults if file doesn't exist
        return {
            "critical": [
                r"schema\.prisma$",
                r"migrations/.*\.sql$",
                r"init_db\.sql$",
                r"\.env.*$",
            ],
            "high": [
                r"package\.json$",
                r"requirements\.txt$",
                r"Dockerfile$",
                r"docker-compose\.ya?ml$",
                r"\.github/workflows/.*\.ya?ml$",
            ],
        }

    with open(path) as f:
        return yaml.safe_load(f)
