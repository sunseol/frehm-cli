"""Allow running Frehm CLI via `python -m frehm`."""

from __future__ import annotations

from frehm.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
