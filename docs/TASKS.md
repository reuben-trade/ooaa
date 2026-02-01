# Implementation Tasks

Tasks are organized by phase. Within each phase, tasks marked with `[P]` can run in parallel; tasks marked with `[S]` must run sequentially after their dependencies.

## Phase 1: Core Infrastructure

### 1.1 Project Scaffold [P]
- [x] Create directory structure
- [x] Create pyproject.toml with dependencies
- [x] Create __init__.py files
- [x] Set up basic logging configuration

### 1.2 State Management [P]
- [x] Define Pydantic models in `src/state/schema.py`
  - GlobalState, Task, TaskResult, ProjectPlan, Milestone
  - RiskEvent, SchemaChange, WorkerStatus
- [x] Implement StateManager in `src/state/manager.py`
  - File locking with filelock
  - Atomic read/write operations
  - In-memory cache with disk sync

### 1.3 Git Worktree Manager [P]
- [x] Implement WorktreeManager in `src/worker/worktree.py`
  - Create worktree for task
  - Inject .claude.task.md context file
  - Get diff from worktree
  - Cleanup worktree after completion

### 1.4 Configuration [P]
- [x] Implement Settings in `config/settings.py`
  - Environment variable loading
  - Default values
  - Validation
- [x] Create high_risk_files.yaml patterns

---

## Phase 2: Worker Execution

### 2.1 Claude Code Executor [S] (depends on 1.2, 1.3)
- [x] Implement ClaudeWorker in `src/worker/executor.py`
  - pexpect spawn with PTY
  - Output streaming and parsing
  - Timeout handling
  - Error capture and reporting

### 2.2 Worker Pool [S] (depends on 2.1)
- [x] Implement WorkerPool in `src/worker/pool.py`
  - Dynamic worker scaling (1 to max_workers)
  - ThreadPoolExecutor integration
  - Task submission and result collection
  - Pause/resume all workers

### 2.3 Context Injection [P]
- [x] Create claude_task.md.j2 template
- [x] Implement context builder in `src/state/context.py`
  - Include recent file changes
  - Include relevant schema changes
  - Include task-specific instructions

### 2.4 Output Parsing [P]
- [x] Parse Claude Code stream-json output
- [x] Extract file changes, commits, errors
- [x] Build TaskResult from output

---

## Phase 3: Orchestrator Brain

### 3.1 Gemini Integration [P]
- [x] Implement OrchestratorBrain in `src/orchestrator/brain.py`
  - Google GenAI SDK setup
  - Conversation history management
  - Structured output parsing

### 3.2 System Prompts [P]
- [x] Create system_prompt.md.j2 template
- [x] Define prompts in `src/orchestrator/prompts.py`
  - Project planning prompt
  - Task decomposition prompt
  - Risk handling prompt

### 3.3 Task Decomposition [S] (depends on 3.1, 3.2)
- [x] Implement Planner in `src/orchestrator/planner.py`
  - Convert goals to milestones
  - Convert milestones to tasks
  - Identify dependencies
  - Determine parallelization

### 3.4 Task Queue [P]
- [x] Implement TaskQueue in `src/tasks/queue.py`
  - Priority queue with dependencies
  - Ready task identification
  - Dependency resolution on completion

---

## Phase 4: Sentry (Review Loop)

### 4.1 Risk Detection [P]
- [x] Implement RiskDetector in `src/sentry/risk_detector.py`
  - Pattern matching against high_risk_files.yaml
  - Risk level classification (high, critical)

### 4.2 Diff Analysis [S] (depends on 4.1)
- [x] Implement SentryReviewer in `src/sentry/reviewer.py`
  - Parse git diff output
  - Extract changed files
  - Detect risk events
  - Trigger confirmation workflow

### 4.3 State Synchronization [S] (depends on 1.2)
- [x] Implement StateSynchronizer in `src/sentry/sync.py`
  - Update state after task completion
  - Record file changes for context
  - Mark schema changes
  - Prepare context for next tasks

### 4.4 Confirmation Workflow [P]
- [x] Define confirmation types
- [x] Implement pause/resume on confirmation
- [x] Store confirmation decisions in state

---

## Phase 5: GitHub Integration

### 5.1 PR Manager [P]
- [x] Implement PRManager in `src/github/pr_manager.py`
  - Create PR via gh CLI
  - Get PR details
  - List PR comments

### 5.2 Comment Polling [S] (depends on 5.1)
- [ ] Implement CommentPoller in `src/github/comment_poller.py`
  - Poll interval configuration
  - Track seen comments
  - Yield new comments

### 5.3 Review Response [S] (depends on 5.2, 2.1)
- [ ] Implement ReviewResponder in `src/github/reviewer.py`
  - Parse review comments
  - Create fix tasks from comments
  - Spawn workers for fixes
  - Update PR with results

---

## Phase 6: User Interface

### 6.1 Interactive CLI [P]
- [x] Implement InteractiveCLI in `src/ui/interactive.py`
  - Command parsing
  - Help system
  - Input handling during async operations

### 6.2 Dashboard [S] (depends on 6.1)
- [ ] Implement Dashboard in `src/ui/dashboard.py`
  - Rich live display
  - Worker status table
  - Task progress
  - Confirmation prompts

### 6.3 Worker Log Viewer [P]
- [ ] Implement WorkerView in `src/ui/worker_view.py`
  - Stream logs from specific worker
  - Scrollback buffer
  - Filter/search

---

## Phase 7: Docker Setup

### 7.1 Dockerfile [P]
- [ ] Create Dockerfile
  - Ubuntu 22.04 base
  - Python 3.11, Node.js
  - Claude Code CLI installation
  - gh CLI installation
  - Non-root user setup

### 7.2 Docker Compose [P]
- [ ] Create docker-compose.yml
  - Volume mounts for auth
  - Environment variables
  - Resource limits
  - Health checks

### 7.3 Entrypoint [P]
- [ ] Create entrypoint.sh
  - Environment validation
  - Git configuration
  - State directory setup

---

## Phase 8: Main Loop & Integration

### 8.1 Main Entry Point [S] (depends on all above)
- [x] Implement main.py
  - Settings loading
  - Component initialization
  - Signal handling
  - Main orchestration loop

### 8.2 Integration Testing [S] (depends on 8.1)
- [ ] Test: spawn single worker, execute task
- [ ] Test: parallel workers, independent tasks
- [ ] Test: dependent tasks, sequential execution
- [ ] Test: risk detection, pause/confirm workflow
- [ ] Test: PR creation and comment polling
- [ ] Test: recovery after interruption

---

## Task Dependencies Graph

```
Phase 1 (all parallel)
    │
    ├──► Phase 2.1 ──► Phase 2.2
    │         │
    │         └──► Phase 2.3, 2.4 (parallel)
    │
    ├──► Phase 3.1, 3.2 (parallel) ──► Phase 3.3
    │         │
    │         └──► Phase 3.4 (parallel)
    │
    ├──► Phase 4.1 ──► Phase 4.2
    │         │
    │         └──► Phase 4.3, 4.4 (parallel)
    │
    ├──► Phase 5.1 ──► Phase 5.2 ──► Phase 5.3
    │
    └──► Phase 6.1 ──► Phase 6.2
              │
              └──► Phase 6.3 (parallel)

Phase 7 (all parallel, can start anytime)

Phase 8 (after all others complete)
```

## Estimated Parallel Execution Groups

**Group A** (can start immediately, parallel):
- 1.1, 1.2, 1.3, 1.4
- 3.1, 3.2, 3.4
- 4.1, 4.4
- 5.1
- 6.1, 6.3
- 7.1, 7.2, 7.3

**Group B** (after Group A dependencies):
- 2.1, 2.3, 2.4
- 3.3
- 4.2, 4.3
- 5.2
- 6.2

**Group C** (after Group B):
- 2.2
- 5.3

**Group D** (final):
- 8.1, 8.2
