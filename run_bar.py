"""Entry point for the Freefall-AGY Ctrl+Alt+Space Instant Bar (works under `python.exe -I`)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from freefall_agy.instant_bar import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
