#!/usr/bin/env python3
"""Package extension/ into dist/computer_agent_extension.xpi (plain zip)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from computer_agent.automation.extension_install import build_xpi  # noqa: E402


def main() -> int:
    out = build_xpi(ROOT)
    print(f"Built {out} ({out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
