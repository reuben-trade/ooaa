"""Gemini-based orchestrator brain for task planning and coordination."""

import json
import structlog
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from google import genai
from google.genai import types
from pydantic import BaseModel

from src.state.schema import GlobalState, Task, Milestone, ProjectPlan


logger = structlog.get_logger(__name__)


class ConversationMessage(BaseModel):
    """A message in the conversation history."""

    role: str  # "user" or "model"
    content: str
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class OrchestratorBrain:
    """Gemini-based brain for orchestrating task decomposition and planning."""

    api_key: str
    model_name: str = "gemini-2.5-pro"
    max_retries: int = 3

    # Internal state
    _client: Optional[genai.Client] = field(default=None, init=False, repr=False)
    _conversation_history: list[types.Content] = field(
        default_factory=list, init=False, repr=False
    )

    def __post_init__(self) -> None:
        """Initialize the Gemini client."""
        self._client = genai.Client(api_key=self.api_key)
        self._conversation_history = []
        logger.info("orchestrator_brain_initialized", model=self.model_name)

    async def generate(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        response_schema: Optional[type[BaseModel]] = None,
        temperature: float = 0.7,
    ) -> str:
        """Generate a response from Gemini.

        Args:
            prompt: The user prompt to send.
            system_prompt: Optional system instructions.
            response_schema: Optional Pydantic model for structured output.
            temperature: Sampling temperature (0.0-2.0).

        Returns:
            The model's response text.
        """
        # Build the contents
        contents = list(self._conversation_history)
        contents.append(types.Content(role="user", parts=[types.Part(text=prompt)]))

        # Build generation config
        config = types.GenerateContentConfig(
            temperature=temperature,
            system_instruction=system_prompt,
        )

        # Add JSON schema if response_schema provided
        if response_schema:
            config.response_mime_type = "application/json"
            config.response_schema = response_schema

        # Generate with retries
        last_error: Optional[Exception] = None
        for attempt in range(self.max_retries):
            try:
                response = await self._client.aio.models.generate_content(
                    model=self.model_name,
                    contents=contents,
                    config=config,
                )

                # Extract text from response
                if response.text:
                    # Add to conversation history
                    self._conversation_history.append(
                        types.Content(role="user", parts=[types.Part(text=prompt)])
                    )
                    self._conversation_history.append(
                        types.Content(
                            role="model", parts=[types.Part(text=response.text)]
                        )
                    )
                    return response.text
                else:
                    logger.warning(
                        "empty_response_from_gemini",
                        attempt=attempt + 1,
                        finish_reason=response.candidates[0].finish_reason
                        if response.candidates
                        else None,
                    )
                    last_error = ValueError("Empty response from Gemini")

            except Exception as e:
                logger.error(
                    "gemini_generation_error",
                    error=str(e),
                    attempt=attempt + 1,
                    max_retries=self.max_retries,
                )
                last_error = e

        raise last_error or ValueError("Failed to generate response")

    async def generate_structured(
        self,
        prompt: str,
        response_model: type[BaseModel],
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
    ) -> BaseModel:
        """Generate a structured response matching a Pydantic model.

        Args:
            prompt: The user prompt to send.
            response_model: Pydantic model class for the expected response.
            system_prompt: Optional system instructions.
            temperature: Sampling temperature.

        Returns:
            An instance of response_model populated with the response.
        """
        response_text = await self.generate(
            prompt=prompt,
            system_prompt=system_prompt,
            response_schema=response_model,
            temperature=temperature,
        )

        # Parse JSON response into Pydantic model
        try:
            data = json.loads(response_text)
            return response_model.model_validate(data)
        except json.JSONDecodeError as e:
            logger.error("json_parse_error", response=response_text[:500], error=str(e))
            raise ValueError(f"Failed to parse JSON response: {e}")

    def clear_history(self) -> None:
        """Clear conversation history."""
        self._conversation_history = []
        logger.debug("conversation_history_cleared")

    def get_history_length(self) -> int:
        """Get the number of messages in conversation history."""
        return len(self._conversation_history)

    async def analyze_codebase(
        self,
        file_tree: str,
        claude_md: Optional[str] = None,
    ) -> dict[str, Any]:
        """Analyze a codebase structure for planning context.

        Args:
            file_tree: String representation of the file tree.
            claude_md: Optional CLAUDE.md content for project context.

        Returns:
            Analysis results with identified patterns and suggestions.
        """
        prompt = f"""Analyze this codebase structure and provide insights for task planning:

## File Tree
```
{file_tree}
```

{f"## Project Documentation (CLAUDE.md)\n{claude_md}" if claude_md else ""}

Provide a JSON response with:
1. "primary_language": The main programming language
2. "framework": Any detected framework (e.g., "FastAPI", "React", "Django")
3. "architecture_patterns": List of detected patterns (e.g., ["MVC", "microservices"])
4. "key_directories": Dict mapping purpose to directory (e.g., {{"tests": "tests/", "source": "src/"}})
5. "risk_areas": List of files/directories that might need careful handling
6. "parallelization_opportunities": Suggestions for parallel task execution
"""

        response = await self.generate(
            prompt=prompt,
            system_prompt="You are a code architecture analyst. Respond only with valid JSON.",
            temperature=0.3,
        )

        try:
            return json.loads(response)
        except json.JSONDecodeError:
            logger.warning("failed_to_parse_codebase_analysis", response=response[:500])
            return {"error": "Failed to parse analysis", "raw_response": response}

    async def create_plan(
        self,
        goal: str,
        state: GlobalState,
        system_prompt: str,
    ) -> ProjectPlan:
        """Create a project plan from a high-level goal.

        Args:
            goal: The high-level goal to accomplish.
            state: Current global state for context.
            system_prompt: System prompt with context.

        Returns:
            A ProjectPlan with milestones.
        """

        class MilestoneResponse(BaseModel):
            id: str
            name: str
            description: str

        class PlanResponse(BaseModel):
            goal: str
            milestones: list[MilestoneResponse]

        prompt = f"""Create a project plan to accomplish this goal:

**Goal:** {goal}

Break this down into logical milestones. Each milestone should represent a meaningful checkpoint in the project.

Respond with a JSON object containing:
- "goal": The high-level goal (restate it)
- "milestones": Array of milestone objects with "id", "name", "description"

Order milestones by execution sequence. Later milestones may depend on earlier ones."""

        response = await self.generate_structured(
            prompt=prompt,
            response_model=PlanResponse,
            system_prompt=system_prompt,
            temperature=0.5,
        )

        # Convert to ProjectPlan
        milestones = [
            Milestone(
                id=m.id,
                name=m.name,
                description=m.description,
            )
            for m in response.milestones
        ]

        return ProjectPlan(
            goal=response.goal,
            milestones=milestones,
        )

    async def decompose_milestone(
        self,
        milestone: Milestone,
        state: GlobalState,
        system_prompt: str,
    ) -> list[Task]:
        """Decompose a milestone into atomic tasks.

        Args:
            milestone: The milestone to decompose.
            state: Current global state for context.
            system_prompt: System prompt with context.

        Returns:
            List of Task objects for this milestone.
        """

        class TaskResponse(BaseModel):
            id: str
            title: str
            description: str
            prompt: str
            priority: str = "medium"
            depends_on: list[str] = []
            target_files: list[str] = []

        class TasksResponse(BaseModel):
            tasks: list[TaskResponse]

        # Gather context about completed tasks
        completed_tasks = [
            t for t in state.tasks.values() if t.status.value == "completed"
        ]
        completed_summary = (
            "\n".join([f"- {t.title}" for t in completed_tasks[-10:]])
            if completed_tasks
            else "None yet"
        )

        prompt = f"""Decompose this milestone into atomic, executable tasks:

**Milestone:** {milestone.name}
**Description:** {milestone.description}

**Recently Completed Tasks:**
{completed_summary}

Create specific, atomic tasks that can each be completed in a single focused coding session.

For each task provide:
- "id": Unique identifier (e.g., "{milestone.id}-task-1")
- "title": Short descriptive title
- "description": Detailed description of what needs to be done
- "prompt": The full prompt to send to the coding assistant (be specific!)
- "priority": "low", "medium", "high", or "critical"
- "depends_on": Array of task IDs this depends on (from this milestone)
- "target_files": Array of files/paths this task will likely touch

Respond with a JSON object: {{"tasks": [...]}}"""

        response = await self.generate_structured(
            prompt=prompt,
            response_model=TasksResponse,
            system_prompt=system_prompt,
            temperature=0.5,
        )

        # Convert to Task objects
        from src.state.schema import TaskPriority, TaskStatus

        tasks = []
        for t in response.tasks:
            priority_map = {
                "low": TaskPriority.LOW,
                "medium": TaskPriority.MEDIUM,
                "high": TaskPriority.HIGH,
                "critical": TaskPriority.CRITICAL,
            }
            tasks.append(
                Task(
                    id=t.id,
                    title=t.title,
                    description=t.description,
                    prompt=t.prompt,
                    priority=priority_map.get(t.priority, TaskPriority.MEDIUM),
                    depends_on=t.depends_on,
                    target_files=t.target_files,
                    status=TaskStatus.PENDING,
                )
            )

        return tasks

    async def handle_risk_event(
        self,
        risk_description: str,
        affected_files: list[str],
        state: GlobalState,
        system_prompt: str,
    ) -> dict[str, Any]:
        """Get guidance on handling a risk event.

        Args:
            risk_description: Description of the risk detected.
            affected_files: Files involved in the risk.
            state: Current global state.
            system_prompt: System prompt with context.

        Returns:
            Recommendations for handling the risk.
        """
        in_progress_tasks = [
            t.title for t in state.tasks.values() if t.status.value == "in_progress"
        ]

        prompt = f"""A risk event has been detected. Provide guidance on how to handle it.

**Risk:** {risk_description}
**Affected Files:** {', '.join(affected_files)}

**Currently In-Progress Tasks:**
{chr(10).join(f'- {t}' for t in in_progress_tasks) if in_progress_tasks else 'None'}

Respond with JSON containing:
- "severity": "low", "medium", "high", or "critical"
- "should_pause": Boolean, whether to pause affected workers
- "requires_confirmation": Boolean, whether human confirmation is needed
- "affected_task_ids": List of task IDs that might be affected
- "recommendation": String with your recommendation
- "alternative_approach": Optional alternative if current approach is risky"""

        response = await self.generate(
            prompt=prompt,
            system_prompt=system_prompt,
            temperature=0.3,
        )

        try:
            return json.loads(response)
        except json.JSONDecodeError:
            return {
                "severity": "high",
                "should_pause": True,
                "requires_confirmation": True,
                "recommendation": response,
            }

    async def replan_after_failure(
        self,
        failed_task: Task,
        error_message: str,
        state: GlobalState,
        system_prompt: str,
    ) -> list[Task]:
        """Replan after a task failure.

        Args:
            failed_task: The task that failed.
            error_message: Error message from the failure.
            state: Current global state.
            system_prompt: System prompt with context.

        Returns:
            New tasks to replace or fix the failed task.
        """

        class TaskResponse(BaseModel):
            id: str
            title: str
            description: str
            prompt: str
            priority: str = "high"
            depends_on: list[str] = []
            target_files: list[str] = []

        class ReplanResponse(BaseModel):
            analysis: str
            tasks: list[TaskResponse]

        prompt = f"""A task has failed and needs replanning.

**Failed Task:** {failed_task.title}
**Task Description:** {failed_task.description}
**Error:** {error_message}

Analyze what went wrong and create replacement tasks to accomplish the goal.

Respond with JSON:
{{
  "analysis": "Brief analysis of what went wrong",
  "tasks": [... new tasks to fix/replace the failed task ...]
}}"""

        response = await self.generate_structured(
            prompt=prompt,
            response_model=ReplanResponse,
            system_prompt=system_prompt,
            temperature=0.5,
        )

        logger.info("replanned_after_failure", analysis=response.analysis)

        # Convert to Task objects
        from src.state.schema import TaskPriority, TaskStatus

        tasks = []
        for t in response.tasks:
            priority_map = {
                "low": TaskPriority.LOW,
                "medium": TaskPriority.MEDIUM,
                "high": TaskPriority.HIGH,
                "critical": TaskPriority.CRITICAL,
            }
            tasks.append(
                Task(
                    id=t.id,
                    title=t.title,
                    description=t.description,
                    prompt=t.prompt,
                    priority=priority_map.get(t.priority, TaskPriority.HIGH),
                    depends_on=t.depends_on,
                    target_files=t.target_files,
                    status=TaskStatus.PENDING,
                )
            )

        return tasks
