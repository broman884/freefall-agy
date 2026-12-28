"""Entry point for Freefall-AGY launcher (works under embedded Python `-I`)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from freefall_agy.launcher import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
