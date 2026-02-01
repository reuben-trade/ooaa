"""Interactive CLI for user commands and control."""

import asyncio
from typing import Callable, Optional

from prompt_toolkit import PromptSession
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
import structlog

from src.state.manager import StateManager
from src.state.schema import TaskStatus, WorkerStatus

logger = structlog.get_logger()


class InteractiveCLI:
    """
    Interactive command-line interface for orchestrator control.

    Provides commands for status, pause/resume, worker control,
    and confirmation handling.
    """

    COMMANDS = {
        "help": "Show available commands",
        "status": "Show orchestrator status",
        "workers": "List all workers and their status",
        "worker <id>": "Show details for specific worker",
        "tasks": "List all tasks",
        "task <id>": "Show details for specific task",
        "pause": "Pause all workers",
        "pause <id>": "Pause specific worker",
        "resume": "Resume all workers",
        "resume <id>": "Resume specific worker",
        "cancel <id>": "Cancel specific task/worker",
        "approve": "Approve pending confirmation",
        "reject [reason]": "Reject pending confirmation with optional reason",
        "confirmations": "List pending confirmations",
        "plan": "Show current plan",
        "logs <worker_id>": "Show recent logs from worker",
        "quit": "Graceful shutdown",
    }

    def __init__(
        self,
        state_manager: StateManager,
        on_pause: Optional[Callable[[], asyncio.Future]] = None,
        on_resume: Optional[Callable[[], asyncio.Future]] = None,
        on_shutdown: Optional[Callable[[], asyncio.Future]] = None,
    ):
        self.state = state_manager
        self.on_pause = on_pause
        self.on_resume = on_resume
        self.on_shutdown = on_shutdown
        self._running = False
        self._session: Optional[PromptSession] = None
        self._worker_logs: dict[str, list[str]] = {}

    async def start(self) -> None:
        """Start the interactive CLI loop."""
        self._running = True
        self._session = PromptSession(
            history=InMemoryHistory(),
            auto_suggest=AutoSuggestFromHistory(),
        )

        print("\nAgent Orchestrator - Interactive Mode")
        print("Type 'help' for available commands.\n")

        while self._running:
            try:
                # Use prompt_toolkit's async prompt
                command = await self._session.prompt_async("> ")
                if command.strip():
                    await self._handle_command(command.strip())
            except EOFError:
                # Ctrl+D
                await self._handle_command("quit")
            except KeyboardInterrupt:
                # Ctrl+C - just continue
                print()
                continue
            except Exception as e:
                logger.error("CLI error", error=str(e))
                print(f"Error: {e}")

    def stop(self) -> None:
        """Stop the CLI loop."""
        self._running = False

    async def _handle_command(self, command: str) -> None:
        """Parse and execute a command."""
        parts = command.split(maxsplit=1)
        cmd = parts[0].lower()
        args = parts[1] if len(parts) > 1 else ""

        handlers = {
            "help": self._cmd_help,
            "status": self._cmd_status,
            "workers": self._cmd_workers,
            "worker": lambda: self._cmd_worker(args),
            "tasks": self._cmd_tasks,
            "task": lambda: self._cmd_task(args),
            "pause": lambda: self._cmd_pause(args),
            "resume": lambda: self._cmd_resume(args),
            "cancel": lambda: self._cmd_cancel(args),
            "approve": self._cmd_approve,
            "reject": lambda: self._cmd_reject(args),
            "confirmations": self._cmd_confirmations,
            "plan": self._cmd_plan,
            "logs": lambda: self._cmd_logs(args),
            "quit": self._cmd_quit,
            "exit": self._cmd_quit,
        }

        handler = handlers.get(cmd)
        if handler:
            result = handler()
            if asyncio.iscoroutine(result):
                await result
        else:
            print(f"Unknown command: {cmd}. Type 'help' for available commands.")

    async def _cmd_help(self) -> None:
        """Show help information."""
        print("\nAvailable Commands:")
        print("-" * 40)
        for cmd, desc in self.COMMANDS.items():
            print(f"  {cmd:<20} {desc}")
        print()

    async def _cmd_status(self) -> None:
        """Show orchestrator status."""
        state = self.state.state

        status = "PAUSED" if state.paused else "RUNNING"
        active_workers = sum(
            1 for w in state.workers.values() if w.status == WorkerStatus.RUNNING
        )
        total_workers = len(state.workers)
        completed_tasks = sum(
            1 for t in state.tasks.values() if t.status == TaskStatus.COMPLETED
        )
        total_tasks = len(state.tasks)
        pending_confs = sum(1 for c in state.pending_confirmations if not c.resolved)

        print(f"\n{'='*50}")
        print(f"  Status: {status}")
        print(f"  Goal: {state.active_goal or 'None set'}")
        print(f"  Workers: {active_workers}/{total_workers} active")
        print(f"  Tasks: {completed_tasks}/{total_tasks} completed")
        if pending_confs:
            print(f"  PENDING CONFIRMATIONS: {pending_confs}")
        print(f"{'='*50}\n")

    async def _cmd_workers(self) -> None:
        """List all workers."""
        workers = self.state.state.workers

        if not workers:
            print("No workers registered.")
            return

        print(f"\n{'ID':<12} {'Status':<12} {'Task':<20} {'Progress':<10}")
        print("-" * 54)
        for worker in workers.values():
            progress = f"{worker.progress_percent}%" if worker.progress_percent else "-"
            task = worker.task_id or "-"
            print(f"{worker.id:<12} {worker.status.value:<12} {task:<20} {progress:<10}")
        print()

    async def _cmd_worker(self, worker_id: str) -> None:
        """Show details for a specific worker."""
        if not worker_id:
            print("Usage: worker <id>")
            return

        worker = self.state.state.workers.get(worker_id)
        if not worker:
            print(f"Worker not found: {worker_id}")
            return

        print(f"\nWorker: {worker.id}")
        print(f"  Status: {worker.status.value}")
        print(f"  Task: {worker.task_id or 'None'}")
        print(f"  Worktree: {worker.worktree_path or 'None'}")
        print(f"  Progress: {worker.progress_percent or 0}%")
        if worker.last_output:
            print(f"  Last output: {worker.last_output[:100]}...")
        print()

    async def _cmd_tasks(self) -> None:
        """List all tasks."""
        tasks = self.state.state.tasks

        if not tasks:
            print("No tasks in queue.")
            return

        print(f"\n{'ID':<12} {'Status':<12} {'Priority':<10} {'Title':<30}")
        print("-" * 64)
        for task in tasks.values():
            title = task.title[:28] + ".." if len(task.title) > 30 else task.title
            print(
                f"{task.id:<12} {task.status.value:<12} {task.priority.value:<10} {title:<30}"
            )
        print()

    async def _cmd_task(self, task_id: str) -> None:
        """Show details for a specific task."""
        if not task_id:
            print("Usage: task <id>")
            return

        task = self.state.state.tasks.get(task_id)
        if not task:
            print(f"Task not found: {task_id}")
            return

        print(f"\nTask: {task.id}")
        print(f"  Title: {task.title}")
        print(f"  Status: {task.status.value}")
        print(f"  Priority: {task.priority.value}")
        print(f"  Description: {task.description[:200]}...")
        if task.depends_on:
            print(f"  Depends on: {', '.join(task.depends_on)}")
        if task.worker_id:
            print(f"  Worker: {task.worker_id}")
        print()

    async def _cmd_pause(self, target: str = "") -> None:
        """Pause workers."""
        if target:
            # Pause specific worker
            print(f"Pausing worker {target}...")
            # TODO: Implement per-worker pause
        else:
            # Pause all
            await self.state.pause()
            if self.on_pause:
                await self.on_pause()
            print("All workers paused.")

    async def _cmd_resume(self, target: str = "") -> None:
        """Resume workers."""
        if self.state.state.has_pending_confirmations():
            print("Cannot resume: pending confirmations exist.")
            print("Use 'confirmations' to view, 'approve' or 'reject' to resolve.")
            return

        if target:
            # Resume specific worker
            print(f"Resuming worker {target}...")
            # TODO: Implement per-worker resume
        else:
            # Resume all
            await self.state.resume()
            if self.on_resume:
                await self.on_resume()
            print("All workers resumed.")

    async def _cmd_cancel(self, target: str) -> None:
        """Cancel a task or worker."""
        if not target:
            print("Usage: cancel <task_id or worker_id>")
            return

        # Try as task first
        if target in self.state.state.tasks:
            await self.state.update_task_status(target, TaskStatus.FAILED)
            print(f"Task {target} cancelled.")
            return

        # Try as worker
        if target in self.state.state.workers:
            # TODO: Implement worker cancellation through pool
            print(f"Worker {target} cancel requested.")
            return

        print(f"Not found: {target}")

    async def _cmd_approve(self) -> None:
        """Approve the first pending confirmation."""
        pending = [
            c for c in self.state.state.pending_confirmations if not c.resolved
        ]
        if not pending:
            print("No pending confirmations.")
            return

        conf = pending[0]
        await self.state.resolve_confirmation(conf.id, approved=True)
        print(f"Approved: {conf.confirmation_type.value}")
        print(f"  {conf.message}")

    async def _cmd_reject(self, reason: str = "") -> None:
        """Reject the first pending confirmation."""
        pending = [
            c for c in self.state.state.pending_confirmations if not c.resolved
        ]
        if not pending:
            print("No pending confirmations.")
            return

        conf = pending[0]
        await self.state.resolve_confirmation(
            conf.id, approved=False, feedback=reason or None
        )
        print(f"Rejected: {conf.confirmation_type.value}")
        if reason:
            print(f"  Reason: {reason}")

    async def _cmd_confirmations(self) -> None:
        """List pending confirmations."""
        pending = [
            c for c in self.state.state.pending_confirmations if not c.resolved
        ]

        if not pending:
            print("No pending confirmations.")
            return

        print("\nPending Confirmations:")
        print("-" * 50)
        for i, conf in enumerate(pending, 1):
            print(f"\n[{i}] {conf.confirmation_type.value}")
            print(f"    {conf.message}")
            if conf.task_id:
                print(f"    Task: {conf.task_id}")
        print()

    async def _cmd_plan(self) -> None:
        """Show current plan."""
        plan = self.state.state.plan

        if not plan:
            print("No plan set.")
            return

        print(f"\nPlan: {plan.goal}")
        print("-" * 50)
        for ms in plan.milestones:
            status_icon = (
                "[x]" if ms.status == TaskStatus.COMPLETED else "[ ]"
            )
            print(f"{status_icon} {ms.name}")
            print(f"    {ms.description[:100]}...")
        print()

    async def _cmd_logs(self, worker_id: str) -> None:
        """Show recent logs from a worker."""
        if not worker_id:
            print("Usage: logs <worker_id>")
            return

        logs = self._worker_logs.get(worker_id, [])
        if not logs:
            print(f"No logs for worker {worker_id}")
            return

        print(f"\nLogs for {worker_id} (last 50 lines):")
        print("-" * 50)
        for line in logs[-50:]:
            print(line)
        print()

    async def _cmd_quit(self) -> None:
        """Graceful shutdown."""
        print("Shutting down...")
        self._running = False
        if self.on_shutdown:
            await self.on_shutdown()

    def add_worker_log(self, worker_id: str, line: str) -> None:
        """Add a log line for a worker (called by orchestrator)."""
        if worker_id not in self._worker_logs:
            self._worker_logs[worker_id] = []
        self._worker_logs[worker_id].append(line)
        # Keep only last 1000 lines
        if len(self._worker_logs[worker_id]) > 1000:
            self._worker_logs[worker_id] = self._worker_logs[worker_id][-1000:]
