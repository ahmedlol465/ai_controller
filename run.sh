#!/usr/bin/env bash
# Launcher for the Autonomous Computer Agent.
# Usage: ./run.sh [--setup | --doctor | --probe-deepseek | --task "..."]
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
  echo "[INFO] First run: creating virtualenv and installing dependencies..."
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
  .venv/bin/playwright install firefox
fi

exec .venv/bin/python -m computer_agent.main "$@"
