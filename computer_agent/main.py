"""Entry point: ``python -m computer_agent.main`` or ``python -m computer_agent``."""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
