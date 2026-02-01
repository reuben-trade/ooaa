#!/usr/bin/env python3
"""
Agent Orchestration System - Main Entry Point

Autonomous coding orchestration using Gemini Pro for planning
and Claude Code CLI for execution.
"""

import asyncio
import os
import signal
import sys
from pathlib import Path

import structlog

from config.settings import Settings
from src.state.manager import StateManager
from src.state.schema import TaskStatus
from src.ui.interactive import InteractiveCLI
from src.orchestrator.brain import OrchestratorBrain
from src.orchestrator.planner import Planner
from src.orchestrator.prompts import PromptManager
from src.tasks.queue import TaskQueue
from src.worker.pool import WorkerPool, PoolConfig
from src.worker.worktree import WorktreeManager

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

        # Components (initialized in initialize())
        self.brain: OrchestratorBrain | None = None
        self.planner: Planner | None = None
        self.prompt_manager: PromptManager | None = None
        self.task_queue: TaskQueue | None = None
        self.worker_pool: WorkerPool | None = None
        self.worktree_manager: WorktreeManager | None = None
        self.cli: InteractiveCLI | None = None

        # Control
        self._shutdown_event = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._worker_outputs: dict[str, list[str]] = {}

    async def initialize(self) -> None:
        """Initialize all components."""
        logger.info("Initializing orchestrator...")

        # Ensure state directory exists
        self.settings.state_path.parent.mkdir(parents=True, exist_ok=True)

        # Load or create state
        await self.state_manager.load()

        # Initialize orchestrator brain (Gemini)
        self.brain = OrchestratorBrain(
            api_key=self.settings.gemini_api_key,
            model_name=self.settings.orchestrator.model,
            max_retries=self.settings.orchestrator.max_planning_retries,
        )

        # Initialize prompt manager
        self.prompt_manager = PromptManager(
            templates_dir=Path("templates"),
            workspace_path=self.settings.workspace_path,
        )

        # Initialize planner
        self.planner = Planner(
            brain=self.brain,
            prompt_manager=self.prompt_manager,
            state_manager=self.state_manager,
            max_parallel_tasks=self.settings.worker_pool.max_workers,
        )

        # Initialize worktree manager
        self.worktree_manager = WorktreeManager(
            repo_path=self.settings.workspace_path,
            worktrees_dir=self.settings.worktrees_dir,
        )

        # Initialize worker pool
        pool_config = PoolConfig(
            max_workers=self.settings.worker_pool.max_workers,
            task_timeout_seconds=self.settings.worker_pool.task_timeout_seconds,
            base_branch=self.settings.github.base_branch,
        )
        self.worker_pool = WorkerPool(
            config=pool_config,
            state_manager=self.state_manager,
            worktree_manager=self.worktree_manager,
            on_output=self._on_worker_output,
        )

        # Initialize task queue from state
        state = self.state_manager.state
        self.task_queue = TaskQueue.from_state(state.tasks)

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
            # Create plan from goal
            await self._create_plan_from_goal(goal)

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

                # Get ready tasks from queue
                ready_tasks = self.task_queue.get_parallel_batch(
                    max_count=self.settings.worker_pool.max_workers,
                )

                if not ready_tasks:
                    # Check if all tasks are complete
                    stats = self.task_queue.get_stats()
                    if stats["total"] > 0 and stats["pending"] == 0 and stats["in_progress"] == 0:
                        logger.info("All tasks completed!", stats=stats)
                        # Keep running for user interaction
                    await asyncio.sleep(2)
                    continue

                logger.info(
                    "Executing parallel batch",
                    count=len(ready_tasks),
                    tasks=[t.title for t in ready_tasks],
                )

                # Mark tasks in progress
                for task in ready_tasks:
                    self.task_queue.mark_in_progress(task.id)

                # Submit tasks to worker pool
                async for task, result in self.worker_pool.submit_tasks(ready_tasks):
                    # Update task queue with result
                    if result.status == TaskStatus.COMPLETED:
                        self.task_queue.mark_completed(task.id)
                        await self.planner.handle_task_completion(task.id, success=True)
                    else:
                        self.task_queue.mark_failed(task.id, error=result.error)
                        await self.planner.handle_task_completion(
                            task.id, success=False, error=result.error
                        )

                    logger.info(
                        "Task finished",
                        task_id=task.id,
                        status=result.status.value,
                        files_changed=result.files_changed,
                    )

        except asyncio.CancelledError:
            logger.info("Main loop cancelled")
        finally:
            await self.shutdown()

    async def _create_plan_from_goal(self, goal: str) -> None:
        """Create a plan from a high-level goal."""
        logger.info("Creating plan from goal", goal=goal)

        try:
            plan = await self.planner.create_plan_from_goal(goal)

            # Load tasks into queue
            state = await self.state_manager.load()
            for task in state.tasks.values():
                if task.id not in self.task_queue:
                    self.task_queue.add(task)

            logger.info(
                "Plan created",
                goal=plan.goal,
                milestones=len(plan.milestones),
                total_tasks=len(state.tasks),
            )

        except Exception as e:
            logger.error("Failed to create plan", error=str(e))
            raise

    def _on_worker_output(self, worker_id: str, line: str) -> None:
        """Callback for worker output."""
        if worker_id not in self._worker_outputs:
            self._worker_outputs[worker_id] = []
        self._worker_outputs[worker_id].append(line)

        # Keep only last 1000 lines per worker
        if len(self._worker_outputs[worker_id]) > 1000:
            self._worker_outputs[worker_id] = self._worker_outputs[worker_id][-1000:]

    async def _on_pause(self) -> None:
        """Handle pause request from CLI."""
        logger.info("Pause requested")
        if self.worker_pool:
            await self.worker_pool.pause_all()

    async def _on_resume(self) -> None:
        """Handle resume request from CLI."""
        logger.info("Resume requested")
        if self.worker_pool:
            await self.worker_pool.resume_all()

    async def _on_shutdown(self) -> None:
        """Handle shutdown request from CLI."""
        logger.info("Shutdown requested")
        self._shutdown_event.set()

    async def shutdown(self) -> None:
        """Graceful shutdown."""
        logger.info("Shutting down orchestrator...")

        # Shutdown worker pool
        if self.worker_pool:
            await self.worker_pool.shutdown()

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

    def get_worker_logs(self, worker_id: str, lines: int = 50) -> list[str]:
        """Get recent logs from a worker."""
        if worker_id not in self._worker_outputs:
            return []
        return self._worker_outputs[worker_id][-lines:]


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
    sys.exit(asyncio.run(main()))
