"""High-level planner that coordinates task decomposition and scheduling."""

import structlog
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from src.state.schema import (
    GlobalState,
    Task,
    Milestone,
    ProjectPlan,
    TaskStatus,
)
from src.state.manager import StateManager

from .brain import OrchestratorBrain
from .prompts import PromptManager, PLANNING_PROMPT


logger = structlog.get_logger(__name__)


@dataclass
class Planner:
    """Coordinates planning and task decomposition using the orchestrator brain."""

    brain: OrchestratorBrain
    prompt_manager: PromptManager
    state_manager: StateManager

    # Planning settings
    max_tasks_per_milestone: int = 10
    max_parallel_tasks: int = 4

    async def create_plan_from_goal(self, goal: str) -> ProjectPlan:
        """Create a complete project plan from a high-level goal.

        This is the main entry point for planning. It:
        1. Creates a project plan with milestones
        2. Decomposes each milestone into tasks
        3. Updates the state with the plan and tasks

        Args:
            goal: High-level goal to accomplish.

        Returns:
            The created ProjectPlan.
        """
        logger.info("creating_plan_from_goal", goal=goal)

        # Get current state and render system prompt
        state = await self.state_manager.load()
        system_prompt = self.prompt_manager.render_system_prompt(state)

        # Set the active goal
        await self.state_manager.set_goal(goal)

        # Create the high-level plan
        plan = await self.brain.create_plan(
            goal=goal,
            state=state,
            system_prompt=system_prompt + "\n\n" + PLANNING_PROMPT,
        )

        logger.info(
            "plan_created",
            goal=plan.goal,
            num_milestones=len(plan.milestones),
        )

        # Decompose each milestone into tasks
        all_tasks: list[Task] = []
        for milestone in plan.milestones:
            tasks = await self.decompose_milestone(milestone, state, system_prompt)

            # Update milestone with task IDs
            milestone.task_ids = [t.id for t in tasks]
            all_tasks.extend(tasks)

            logger.info(
                "milestone_decomposed",
                milestone=milestone.name,
                num_tasks=len(tasks),
            )

        # Analyze dependencies across milestones
        all_tasks = self._resolve_cross_milestone_dependencies(plan, all_tasks)

        # Update state with plan and tasks
        await self.state_manager.update_plan(plan)
        for task in all_tasks:
            await self.state_manager.add_task(task)

        logger.info(
            "plan_complete",
            goal=goal,
            total_tasks=len(all_tasks),
        )

        return plan

    async def decompose_milestone(
        self,
        milestone: Milestone,
        state: GlobalState,
        system_prompt: str,
    ) -> list[Task]:
        """Decompose a single milestone into tasks.

        Args:
            milestone: The milestone to decompose.
            state: Current global state.
            system_prompt: System prompt for context.

        Returns:
            List of tasks for this milestone.
        """
        tasks = await self.brain.decompose_milestone(
            milestone=milestone,
            state=state,
            system_prompt=system_prompt,
        )

        # Limit tasks per milestone
        if len(tasks) > self.max_tasks_per_milestone:
            logger.warning(
                "too_many_tasks_per_milestone",
                milestone=milestone.name,
                num_tasks=len(tasks),
                max_tasks=self.max_tasks_per_milestone,
            )
            tasks = tasks[: self.max_tasks_per_milestone]

        return tasks

    def _resolve_cross_milestone_dependencies(
        self,
        plan: ProjectPlan,
        tasks: list[Task],
    ) -> list[Task]:
        """Resolve dependencies between tasks across milestones.

        Tasks in later milestones implicitly depend on earlier milestones.
        This ensures proper ordering.

        Args:
            plan: The project plan with ordered milestones.
            tasks: All tasks from all milestones.

        Returns:
            Tasks with updated dependencies.
        """
        # Build task lookup
        task_by_id = {t.id: t for t in tasks}

        # Get last task of each milestone
        milestone_last_tasks: dict[str, str] = {}
        for i, milestone in enumerate(plan.milestones):
            if milestone.task_ids:
                # Find the task with no dependents within this milestone
                milestone_task_ids = set(milestone.task_ids)
                for task_id in reversed(milestone.task_ids):
                    task = task_by_id.get(task_id)
                    if task:
                        # Check if any other task in milestone depends on this one
                        has_dependent = any(
                            task_id in task_by_id.get(other_id, Task(id="", title="", description="", prompt="")).depends_on
                            for other_id in milestone_task_ids
                            if other_id != task_id
                        )
                        if not has_dependent:
                            milestone_last_tasks[milestone.id] = task_id
                            break

        # Make first tasks of later milestones depend on previous milestone completion
        prev_milestone_id: Optional[str] = None
        for milestone in plan.milestones:
            if prev_milestone_id and prev_milestone_id in milestone_last_tasks:
                prev_last_task = milestone_last_tasks[prev_milestone_id]
                # Find tasks in this milestone with no dependencies within the milestone
                milestone_task_ids = set(milestone.task_ids)
                for task_id in milestone.task_ids:
                    task = task_by_id.get(task_id)
                    if task and not any(
                        dep in milestone_task_ids for dep in task.depends_on
                    ):
                        # This task has no internal dependencies - add previous milestone
                        if prev_last_task not in task.depends_on:
                            task.depends_on.append(prev_last_task)

            prev_milestone_id = milestone.id

        return list(task_by_id.values())

    async def get_ready_tasks(self, max_tasks: Optional[int] = None) -> list[Task]:
        """Get tasks that are ready for execution.

        A task is ready if:
        1. Status is PENDING
        2. All dependencies are COMPLETED

        Args:
            max_tasks: Maximum number of tasks to return.

        Returns:
            List of ready tasks, prioritized by priority then creation order.
        """
        state = await self.state_manager.load()
        ready = state.get_ready_tasks()

        # Sort by priority (critical first) then by creation time
        priority_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        ready.sort(
            key=lambda t: (priority_order.get(t.priority.value, 2), t.created_at)
        )

        if max_tasks:
            ready = ready[:max_tasks]

        return ready

    async def get_parallel_batch(self) -> list[Task]:
        """Get a batch of tasks that can run in parallel.

        Returns tasks that:
        1. Are ready for execution
        2. Don't conflict with each other (different target files)

        Returns:
            List of tasks that can safely run in parallel.
        """
        ready = await self.get_ready_tasks()

        if not ready:
            return []

        # Select non-conflicting tasks
        batch: list[Task] = []
        used_files: set[str] = set()

        for task in ready:
            if len(batch) >= self.max_parallel_tasks:
                break

            # Check for file conflicts
            task_files = set(task.target_files)
            if not task_files.intersection(used_files):
                batch.append(task)
                used_files.update(task_files)

        logger.info(
            "parallel_batch_selected",
            batch_size=len(batch),
            total_ready=len(ready),
        )

        return batch

    async def handle_task_completion(
        self,
        task_id: str,
        success: bool,
        error: Optional[str] = None,
    ) -> None:
        """Handle task completion and trigger replanning if needed.

        Args:
            task_id: ID of the completed task.
            success: Whether the task succeeded.
            error: Error message if failed.
        """
        state = await self.state_manager.load()
        task = state.tasks.get(task_id)

        if not task:
            logger.error("task_not_found_for_completion", task_id=task_id)
            return

        if success:
            await self.state_manager.update_task_status(task_id, TaskStatus.COMPLETED)
            logger.info("task_completed", task_id=task_id, title=task.title)

            # Check if milestone is complete
            await self._check_milestone_completion(state)
        else:
            await self.state_manager.update_task_status(task_id, TaskStatus.FAILED)
            logger.warning(
                "task_failed",
                task_id=task_id,
                title=task.title,
                error=error,
            )

            # Trigger replanning
            if error:
                await self._handle_task_failure(task, error)

    async def _check_milestone_completion(self, state: GlobalState) -> None:
        """Check if any milestones have been completed."""
        if not state.plan:
            return

        for milestone in state.plan.milestones:
            if milestone.status == TaskStatus.COMPLETED:
                continue

            # Check if all tasks in milestone are complete
            all_complete = all(
                state.tasks.get(task_id, Task(id="", title="", description="", prompt="", status=TaskStatus.PENDING)).status
                == TaskStatus.COMPLETED
                for task_id in milestone.task_ids
            )

            if all_complete:
                milestone.status = TaskStatus.COMPLETED
                await self.state_manager.update_plan(state.plan)
                logger.info(
                    "milestone_completed",
                    milestone=milestone.name,
                )

    async def _handle_task_failure(self, task: Task, error: str) -> None:
        """Handle a task failure by replanning.

        Args:
            task: The failed task.
            error: Error message.
        """
        state = await self.state_manager.load()
        system_prompt = self.prompt_manager.render_system_prompt(state)

        # Get replacement tasks from brain
        new_tasks = await self.brain.replan_after_failure(
            failed_task=task,
            error_message=error,
            state=state,
            system_prompt=system_prompt,
        )

        # Add new tasks to state
        for new_task in new_tasks:
            await self.state_manager.add_task(new_task)

        logger.info(
            "replanned_after_failure",
            failed_task=task.id,
            new_tasks=[t.id for t in new_tasks],
        )

    async def add_adhoc_task(
        self,
        title: str,
        description: str,
        prompt: str,
        priority: str = "medium",
        target_files: Optional[list[str]] = None,
    ) -> Task:
        """Add an ad-hoc task outside of the planning process.

        Useful for human-requested tasks or fixes.

        Args:
            title: Task title.
            description: Task description.
            prompt: Full prompt for the task.
            priority: Task priority.
            target_files: Files this task targets.

        Returns:
            The created task.
        """
        from datetime import datetime
        from src.state.schema import TaskPriority

        priority_map = {
            "low": TaskPriority.LOW,
            "medium": TaskPriority.MEDIUM,
            "high": TaskPriority.HIGH,
            "critical": TaskPriority.CRITICAL,
        }

        task = Task(
            id=f"adhoc-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}",
            title=title,
            description=description,
            prompt=prompt,
            priority=priority_map.get(priority, TaskPriority.MEDIUM),
            target_files=target_files or [],
        )

        await self.state_manager.add_task(task)
        logger.info("adhoc_task_added", task_id=task.id, title=title)

        return task
