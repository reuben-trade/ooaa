# Agent Orchestration System - Docker Image
# Uses Claude Code CLI with Max subscription authentication

FROM ubuntu:22.04

# Prevent interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

# Install system dependencies
RUN apt-get update && apt-get install -y \
    curl \
    wget \
    git \
    python3.11 \
    python3.11-venv \
    python3-pip \
    nodejs \
    npm \
    gh \
    jq \
    && rm -rf /var/lib/apt/lists/*

# Install Claude Code CLI
# Note: This assumes the claude CLI installer is available
RUN curl -fsSL https://claude.ai/install.sh | bash || \
    npm install -g @anthropic-ai/claude-code

# Create non-root user for security
RUN useradd -m -s /bin/bash -u 1000 agent
USER agent
WORKDIR /home/agent

# Set up Python virtual environment
RUN python3.11 -m venv /home/agent/venv
ENV PATH="/home/agent/venv/bin:$PATH"
ENV VIRTUAL_ENV="/home/agent/venv"

# Install Python dependencies
COPY --chown=agent:agent requirements.txt /home/agent/app/
WORKDIR /home/agent/app
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY --chown=agent:agent src/ /home/agent/app/src/
COPY --chown=agent:agent config/ /home/agent/app/config/
COPY --chown=agent:agent templates/ /home/agent/app/templates/
COPY --chown=agent:agent main.py /home/agent/app/
COPY --chown=agent:agent pyproject.toml /home/agent/app/

# Create necessary directories
RUN mkdir -p /home/agent/app/state \
    /home/agent/.claude \
    /home/agent/.config/gh

# Set working directory
WORKDIR /home/agent/app

# Environment variables (to be overridden at runtime)
ENV GEMINI_API_KEY=""
ENV WORKSPACE_PATH="/workspace"
ENV STATE_PATH="/home/agent/app/state/global_state.json"
ENV LOG_LEVEL="INFO"
ENV MAX_WORKERS="4"
ENV PYTHONUNBUFFERED="1"
ENV PYTHONDONTWRITEBYTECODE="1"

# Claude config directory
ENV CLAUDE_CONFIG_DIR="/home/agent/.claude"

# Copy and set up entrypoint
COPY --chown=agent:agent docker/entrypoint.sh /home/agent/
RUN chmod +x /home/agent/entrypoint.sh

ENTRYPOINT ["/home/agent/entrypoint.sh"]
CMD ["python", "main.py"]
