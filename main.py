#!/usr/bin/env python3
"""
Agent Orchestration System - Main Entry Point

Autonomous coding orchestration using Gemini Pro for planning
and Claude Code CLI for execution.
"""

import asyncio
import signal
import sys
from pathlib import Path

import structlog

from config.settings import Settings
from src.state.manager import StateManager
from src.ui.interactive import InteractiveCLI

# Configure structured logging
structlog.configure(
    processors=[
        structlog.stdlib.filter_by_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.UnicodeDecoder(),
        structlog.dev.ConsoleRenderer() if sys.stdout.isatty() else structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.stdlib.BoundLogger,
    context_class=dict,
    logger_factory=structlog.stdlib.LoggerFactory(),
    cache_logger_on_first_use=True,
)

logger = structlog.get_logger()


class AgentOrchestrator:
    """
    Main orchestration controller.

    Coordinates:
    - Gemini Pro for planning and task decomposition
    - Worker pool for Claude Code execution
    - State management for persistence
    - Sentry for risk detection
    - Interactive CLI for user control
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.state_manager = StateManager(settings.state_path)
        self.cli: InteractiveCLI | None = None
        self._shutdown_event = asyncio.Event()
        self._tasks: list[asyncio.Task] = []

    async def initialize(self) -> None:
        """Initialize all components."""
        logger.info("Initializing orchestrator...")

        # Ensure state directory exists
        self.settings.state_path.parent.mkdir(parents=True, exist_ok=True)

        # Load or create state
        await self.state_manager.load()

        # Initialize CLI
        self.cli = InteractiveCLI(
            state_manager=self.state_manager,
            on_pause=self._on_pause,
            on_resume=self._on_resume,
            on_shutdown=self._on_shutdown,
        )

        logger.info("Orchestrator initialized")

    async def run(self, goal: str | None = None) -> None:
        """
        Main execution loop.

        Args:
            goal: Optional goal to start working on. If None, enters interactive mode.
        """
        logger.info("Starting orchestrator", goal=goal)

        if goal:
            await self.state_manager.set_goal(goal)

        # Start CLI in background
        cli_task = asyncio.create_task(self.cli.start())
        self._tasks.append(cli_task)

        # Main loop
        try:
            while not self._shutdown_event.is_set():
                state = self.state_manager.state

                # Check if paused
                if state.paused:
                    await asyncio.sleep(1)
                    continue

                # Check for pending confirmations
                if state.has_pending_confirmations():
                    await asyncio.sleep(1)
                    continue

                # Get ready tasks
                ready_tasks = await self.state_manager.get_ready_tasks(
                    limit=self.settings.worker_pool.max_workers
                )

                if not ready_tasks:
                    # No tasks ready, wait a bit
                    await asyncio.sleep(2)
                    continue

                # TODO: Execute tasks via worker pool
                # For now, just log
                logger.info(
                    "Ready tasks found",
                    count=len(ready_tasks),
                    tasks=[t.title for t in ready_tasks],
                )
                await asyncio.sleep(5)

        except asyncio.CancelledError:
            logger.info("Main loop cancelled")
        finally:
            await self.shutdown()

    async def _on_pause(self) -> None:
        """Handle pause request from CLI."""
        logger.info("Pause requested")
        # TODO: Pause all workers

    async def _on_resume(self) -> None:
        """Handle resume request from CLI."""
        logger.info("Resume requested")
        # TODO: Resume all workers

    async def _on_shutdown(self) -> None:
        """Handle shutdown request from CLI."""
        logger.info("Shutdown requested")
        self._shutdown_event.set()

    async def shutdown(self) -> None:
        """Graceful shutdown."""
        logger.info("Shutting down orchestrator...")

        # Cancel all background tasks
        for task in self._tasks:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        # Save final state
        await self.state_manager.save()

        logger.info("Orchestrator shutdown complete")


async def main() -> int:
    """Main entry point."""
    # Load settings
    settings = Settings.from_env()

    # Validate settings
    errors = settings.validate()
    if errors:
        for error in errors:
            logger.error("Configuration error", error=error)
        print("\nConfiguration errors found. Please check environment variables.")
        print("Required: GEMINI_API_KEY")
        return 1

    # Create orchestrator
    orchestrator = AgentOrchestrator(settings)

    # Set up signal handlers
    loop = asyncio.get_event_loop()

    def signal_handler():
        logger.info("Signal received, initiating shutdown...")
        asyncio.create_task(orchestrator.shutdown())

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, signal_handler)

    # Initialize and run
    try:
        await orchestrator.initialize()

        # Get goal from command line or environment
        goal = None
        if len(sys.argv) > 1:
            goal = " ".join(sys.argv[1:])
        elif goal_env := os.environ.get("PROJECT_GOAL"):
            goal = goal_env

        await orchestrator.run(goal)
        return 0

    except Exception as e:
        logger.exception("Orchestrator failed", error=str(e))
        return 1


if __name__ == "__main__":
    import os
    sys.exit(asyncio.run(main()))
