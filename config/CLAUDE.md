# Agent Orchestration System - Claude Code Instructions

This file provides shared context for all Claude Code workers in the orchestration system.

## Project Overview

You are working as part of an autonomous coding system. Your work will be:
- Executed in an isolated git worktree
- Reviewed by the orchestrator
- Merged via pull request

## Working Guidelines

### Git Workflow
1. You are already on a task-specific branch
2. Make focused changes related ONLY to your assigned task
3. Stage changes with `git add <specific-files>`
4. Commit with descriptive messages following conventional commits:
   - `feat: add new feature`
   - `fix: resolve bug`
   - `refactor: improve code structure`
   - `docs: update documentation`
   - `test: add tests`

### Code Quality
- Follow existing code patterns in the repository
- Maintain consistent formatting and style
- Write clear, self-documenting code
- Add comments only where logic is non-obvious
- Don't over-engineer - solve the specific task

### Task Focus
- Read your `.claude.task.md` file for specific instructions
- Focus ONLY on the assigned task
- Don't fix unrelated issues you might notice
- Don't refactor code outside your task scope
- If blocked, document the issue and exit

### Dangerous Operations
Avoid without explicit instruction:
- Modifying package.json/requirements.txt
- Changing database schemas
- Altering CI/CD configuration
- Modifying authentication code
- Deleting files not related to your task

### Communication
- Your output is logged and reviewed
- Be clear about what you're doing and why
- Document any assumptions you make
- Note any concerns or blockers clearly

## Repository Conventions

(This section should be customized per-project)

### File Structure
- Source code: `src/`
- Tests: `tests/`
- Configuration: `config/`
- Documentation: `docs/`

### Testing
- Run tests before committing: `pytest`
- Ensure your changes don't break existing tests
- Add tests for new functionality when appropriate

### Type Hints
- Use type hints in Python code
- Run mypy if available: `mypy src/`

## Exit Conditions

Exit your session when:
1. Task is completed successfully
2. You encounter a blocking issue you cannot resolve
3. You need information not available in the codebase
4. The task requires changes outside your scope
