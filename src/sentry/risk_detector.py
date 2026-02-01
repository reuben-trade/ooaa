"""Risk detection for file changes."""

import re
from pathlib import Path
from typing import Optional

import structlog

from config.settings import load_high_risk_patterns
from src.state.schema import RiskLevel

logger = structlog.get_logger()


class RiskDetector:
    """Detects high-risk files based on pattern matching."""

    def __init__(self, patterns_file: Optional[Path] = None):
        """Initialize the risk detector.

        Args:
            patterns_file: Path to high_risk_files.yaml. Uses default if None.
        """
        self._patterns = load_high_risk_patterns(patterns_file)
        self._compiled: dict[str, list[re.Pattern]] = {}
        self._compile_patterns()

    def _compile_patterns(self) -> None:
        """Compile regex patterns for each risk level."""
        for level, patterns in self._patterns.items():
            self._compiled[level] = [
                re.compile(pattern) for pattern in patterns
            ]
        logger.debug(
            "Compiled risk patterns",
            levels=list(self._compiled.keys()),
            pattern_counts={k: len(v) for k, v in self._compiled.items()},
        )

    def get_risk_level(self, file_path: str) -> RiskLevel:
        """Get the risk level for a file path.

        Args:
            file_path: Path to the file (relative or absolute).

        Returns:
            The highest matching risk level, or LOW if no patterns match.
        """
        # Normalize path separators
        normalized = file_path.replace("\\", "/")

        # Check in order of severity
        if self._matches_any(normalized, "critical"):
            return RiskLevel.CRITICAL

        if self._matches_any(normalized, "high"):
            return RiskLevel.HIGH

        if self._matches_any(normalized, "medium"):
            return RiskLevel.MEDIUM

        return RiskLevel.LOW

    def _matches_any(self, file_path: str, level: str) -> bool:
        """Check if file matches any pattern at the given level."""
        patterns = self._compiled.get(level, [])
        return any(pattern.search(file_path) for pattern in patterns)

    def classify_files(self, file_paths: list[str]) -> dict[RiskLevel, list[str]]:
        """Classify multiple files by risk level.

        Args:
            file_paths: List of file paths to classify.

        Returns:
            Dictionary mapping risk levels to files at that level.
        """
        result: dict[RiskLevel, list[str]] = {
            RiskLevel.CRITICAL: [],
            RiskLevel.HIGH: [],
            RiskLevel.MEDIUM: [],
            RiskLevel.LOW: [],
        }

        for path in file_paths:
            level = self.get_risk_level(path)
            result[level].append(path)

        return result

    def get_highest_risk(self, file_paths: list[str]) -> tuple[RiskLevel, list[str]]:
        """Get the highest risk level among files and list the risky files.

        Args:
            file_paths: List of file paths to check.

        Returns:
            Tuple of (highest_risk_level, list_of_files_at_that_level).
        """
        classified = self.classify_files(file_paths)

        # Return highest non-empty level
        for level in [RiskLevel.CRITICAL, RiskLevel.HIGH, RiskLevel.MEDIUM]:
            if classified[level]:
                return level, classified[level]

        return RiskLevel.LOW, classified[RiskLevel.LOW]

    def requires_confirmation(
        self, file_paths: list[str], auto_pause_on_risk: bool = True
    ) -> tuple[bool, Optional[RiskLevel], list[str]]:
        """Check if changes require human confirmation.

        Args:
            file_paths: List of changed files.
            auto_pause_on_risk: Whether to pause on high-risk files.

        Returns:
            Tuple of (requires_confirmation, risk_level, risky_files).
        """
        highest_level, risky_files = self.get_highest_risk(file_paths)

        # Critical always requires confirmation
        if highest_level == RiskLevel.CRITICAL:
            logger.warning(
                "Critical risk files detected",
                files=risky_files,
            )
            return True, highest_level, risky_files

        # High requires confirmation if auto_pause_on_risk is enabled
        if highest_level == RiskLevel.HIGH and auto_pause_on_risk:
            logger.warning(
                "High risk files detected",
                files=risky_files,
                auto_pause=auto_pause_on_risk,
            )
            return True, highest_level, risky_files

        # Medium and low don't require confirmation
        return False, highest_level, risky_files

    def get_risk_reason(self, file_path: str) -> str:
        """Get a human-readable reason for why a file is risky.

        Args:
            file_path: Path to the file.

        Returns:
            Description of why the file is considered risky.
        """
        level = self.get_risk_level(file_path)
        normalized = file_path.replace("\\", "/")

        if level == RiskLevel.LOW:
            return "No special risk patterns matched"

        # Find which pattern matched
        for pattern_level, patterns in self._compiled.items():
            for pattern in patterns:
                if pattern.search(normalized):
                    return self._describe_pattern(pattern.pattern)

        return f"Matched {level.value} risk pattern"

    def _describe_pattern(self, pattern: str) -> str:
        """Generate human-readable description for a pattern."""
        descriptions = {
            r"schema\.prisma$": "Database schema file",
            r"migrations/.*\.sql$": "Database migration",
            r"init_db\.sql$": "Database initialization script",
            r"\\balembic/.*\\.py$": "Alembic migration file",
            r"\.env.*$": "Environment/secrets file",
            r"credentials\.json$": "Credentials file",
            r"secrets\.ya?ml$": "Secrets configuration",
            r"\.pem$": "Certificate/key file",
            r"\.key$": "Private key file",
            r"auth.*\.py$": "Authentication code",
            r"permissions.*\.py$": "Permissions/authorization code",
            r"security.*\.py$": "Security-related code",
            r"package\.json$": "Package dependencies",
            r"requirements\.txt$": "Python dependencies",
            r"Dockerfile$": "Container configuration",
            r"docker-compose\.ya?ml$": "Docker compose configuration",
            r"\.github/workflows/.*\.ya?ml$": "CI/CD workflow",
        }

        for pat, desc in descriptions.items():
            if pat in pattern or pattern in pat:
                return desc

        return f"Matches sensitive file pattern: {pattern}"
