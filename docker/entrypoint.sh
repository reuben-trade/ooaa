#!/bin/bash
set -e

echo "==================================="
echo "Agent Orchestrator - Starting Up"
echo "==================================="

# Verify required environment variables
if [ -z "$GEMINI_API_KEY" ]; then
    echo "ERROR: GEMINI_API_KEY environment variable is not set"
    echo "Please set it in docker-compose.yml or pass via -e flag"
    exit 1
fi

# Check for Claude authentication
if [ ! -f "$CLAUDE_CONFIG_DIR/config.json" ] && [ ! -f "$CLAUDE_CONFIG_DIR/credentials.json" ]; then
    echo "WARNING: Claude Code authentication not found"
    echo "Please run 'claude auth' locally and mount ~/.claude to the container"
    echo "The orchestrator will continue but workers may fail to authenticate"
fi

# Check for GitHub authentication
if [ ! -f "/home/agent/.config/gh/hosts.yml" ]; then
    echo "WARNING: GitHub CLI authentication not found"
    echo "Please run 'gh auth login' locally and mount ~/.config/gh to the container"
    echo "PR creation and polling features will not work"
fi

# Configure git for the agent
git config --global user.email "agent@orchestrator.local"
git config --global user.name "Agent Orchestrator"
git config --global init.defaultBranch main

# Configure git to handle the mounted workspace safely
git config --global --add safe.directory /workspace

# Ensure state directory exists
mkdir -p /home/agent/app/state

# Ensure worktrees directory exists in workspace
if [ -d "/workspace" ]; then
    mkdir -p /workspace/.trees
fi

# Display configuration
echo ""
echo "Configuration:"
echo "  Workspace: $WORKSPACE_PATH"
echo "  State file: $STATE_PATH"
echo "  Max workers: ${MAX_WORKERS:-4}"
echo "  Log level: ${LOG_LEVEL:-INFO}"
echo "  Gemini model: ${GEMINI_MODEL:-gemini-2.5-pro}"
echo ""

# Check if workspace is a git repository
if [ -d "/workspace/.git" ]; then
    echo "Workspace is a git repository"
    cd /workspace
    echo "  Branch: $(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo 'unknown')"
    echo "  Commit: $(git rev-parse --short HEAD 2>/dev/null || echo 'unknown')"
    cd /home/agent/app
else
    echo "WARNING: Workspace is not a git repository"
    echo "Some features (worktrees, PRs) will not work"
fi

echo ""
echo "Starting orchestrator..."
echo "==================================="
echo ""

# Execute the command
exec "$@"
