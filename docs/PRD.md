# Agent Orchestration System - Product Requirements Document

## Overview

A Docker-based autonomous coding system that enables hands-off software development with human oversight. The system uses **Gemini Pro** as the orchestration brain for planning and task decomposition, with **Claude Code CLI** instances as parallel workers executing tasks via PTY subprocess.

## Problem Statement

Modern AI coding assistants require constant human interaction. This system aims to automate the orchestration layer, allowing developers to review completed PRs rather than supervising every coding session, while maintaining critical human-in-the-loop controls for safety.

## Goals

1. **Autonomous Execution**: Run multiple Claude Code instances in parallel on isolated git worktrees
2. **Intelligent Planning**: Use Gemini Pro to decompose high-level goals into atomic, parallelizable tasks
3. **Human Oversight**: Pause for confirmation on risky operations; allow real-time monitoring and control
4. **PR Integration**: Automatically create PRs and respond to review comments
5. **State Persistence**: Maintain global state for coordination and recovery

## Non-Goals

- Replacing human code review entirely
- Handling authentication/secrets management (uses pre-existing auth)
- Multi-repository orchestration (single repo focus)
- Custom model fine-tuning

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                     Docker Container                            │
│  ┌───────────────────────────────────────────────────────────┐  │
│  │                  Orchestrator (Python)                    │  │
│  │  ┌─────────────┐    ┌─────────────┐    ┌──────────────┐   │  │
│  │  │ Gemini Pro  │◄──►│    State    │◄──►│    Sentry    │   │  │
│  │  │   Planner   │    │  Manager    │    │   (Review)   │   │  │
│  │  └─────────────┘    └─────────────┘    └──────────────┘   │  │
│  │         │                  │                   │          │  │
│  │         ▼                  ▼                   ▼          │  │
│  │  ┌───────────────────────────────────────────────────────┐│  │
│  │  │              Task Queue & Dependency Graph            ││  │
│  │  └───────────────────────────────────────────────────────┘│  │
│  │                          │                                │  │
│  │         ┌────────────────┼────────────────┐               │  │
│  │         ▼                ▼                ▼               │  │
│  │  ┌───────────┐    ┌───────────┐    ┌───────────┐          │  │
│  │  │  Worker 1 │    │  Worker 2 │    │  Worker N │          │  │
│  │  │(CC + PTY) │    │(CC + PTY) │    │(CC + PTY) │          │  │
│  │  └─────┬─────┘    └─────┬─────┘    └─────┬─────┘          │  │
│  │        ▼                ▼                ▼                │  │
│  │  ┌───────────┐    ┌───────────┐    ┌───────────┐          │  │
│  │  │ Worktree  │    │ Worktree  │    │ Worktree  │          │  │
│  │  │   task-1  │    │   task-2  │    │   task-N  │          │  │
│  │  └───────────┘    └───────────┘    └───────────┘          │  │
│  └───────────────────────────────────────────────────────────┘  │
│              │                               │                  │
│       /workspace (repo)              /claude-config             │
└─────────────────────────────────────────────────────────────────┘
```

## Core Components

### 1. Orchestrator Brain (Gemini Pro)
- Receives high-level goals and repository context
- Decomposes goals into milestones and atomic tasks
- Identifies task dependencies and parallelization opportunities
- Handles risk events and re-planning

### 2. Worker Execution Layer
- Spawns Claude Code CLI via pexpect/PTY
- Uses `--dangerously-skip-permissions` for automation
- Manages git worktrees for task isolation
- Parses output and captures results

### 3. State Manager
- Persists `global_state.json` with file locking
- Tracks tasks, workers, file changes, risk events
- Enables recovery after interruption

### 4. Sentry (Review Loop)
- Analyzes git diffs for high-risk changes
- Pauses workers when risky operations detected
- Synchronizes state across workers
- Manages confirmation workflows

### 5. GitHub Integration
- Creates PRs via `gh` CLI
- Polls for review comments
- Spawns workers to address review feedback

### 6. User Interface
- Real-time dashboard showing worker status
- Interactive CLI for commands
- Log streaming for individual workers
- Confirmation prompts for risky operations

## Human-in-the-Loop Controls

### Automatic Pause Triggers
- Schema/migration file changes detected
- Destructive git operations
- Ambiguous or conflicting task requirements
- Worker failures requiring decision
- Changes to CI/CD configuration
- Tasks exceeding defined thresholds

### User Commands
| Command | Description |
|---------|-------------|
| `status` | Show all workers and current state |
| `workers` | List active workers with task info |
| `worker <id>` | Stream logs from specific worker |
| `pause [id]` | Pause all or specific worker |
| `resume [id]` | Resume all or specific worker |
| `cancel <id>` | Cancel specific task/worker |
| `approve` | Approve pending confirmation |
| `reject` | Reject with feedback |
| `tasks` | Show task queue |
| `plan` | Show current plan |
| `quit` | Graceful shutdown |

## Technical Requirements

### Environment
- Python 3.11+
- Docker with compose v2
- Claude Code CLI (authenticated via Max subscription)
- GitHub CLI (authenticated)
- Gemini Pro API key

### Dependencies
- `google-genai` - Gemini Pro SDK
- `pexpect` - PTY subprocess management
- `pydantic` - Data validation
- `structlog` - Structured logging
- `filelock` - State file locking
- `rich` - Terminal UI
- `prompt-toolkit` - Interactive CLI

### Volume Mounts
```yaml
volumes:
  - ~/.claude:/home/agent/.claude:ro      # Claude auth
  - ~/.config/gh:/home/agent/.config/gh:ro # GitHub auth
  - ${REPO_PATH}:/workspace:rw            # Target repo
```

## Success Metrics

1. **Autonomy**: Complete multi-task milestones without human intervention (except confirmations)
2. **Safety**: Zero unapproved destructive operations
3. **Visibility**: User can always see what's happening
4. **Recovery**: System resumes correctly after interruption
5. **Quality**: PRs pass CI and require minimal review cycles

## Risks and Mitigations

| Risk | Mitigation |
|------|------------|
| Runaway costs | Task timeout limits, cost threshold pauses |
| Data loss | Worktree isolation, confirmation on destructive ops |
| Misalignment | Human confirmation on ambiguous tasks |
| Auth expiry | Health checks, graceful re-auth prompts |
| State corruption | File locking, atomic updates, backup on write |

## Future Considerations

- Mobile approval interface (push notifications)
- Multi-repository coordination
- Custom risk pattern configuration
- Cost tracking and budgets
- Integration with other AI models
