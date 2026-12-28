"""Freefall-AGY launcher: registers the `agy:` provider and runs Freefall's brain.

Usage:
    python -m freefall_agy.launcher --check
    python -m freefall_agy.launcher --provider agy: --port 8765
    python -m freefall_agy.launcher --provider agy:gemini-2.5-pro --port 8765
"""

from __future__ import annotations

import argparse
import json
import sys

from .agy_provider import check_agy_status, register_with_freefall


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="freefall-agy",
        description="Launch Freefall brain with the Antigravity CLI (agy:) provider.",
    )
    parser.add_argument("--check", action="store_true", help="Check agy CLI, Freefall registration, and exit.")
    parser.add_argument("--provider", default="agy:", help="Provider spec (default: agy:).")
    parser.add_argument("--decider", default="local", help="Decision backend (default: local).")
    parser.add_argument("--port", type=int, default=8765, help="Loopback WebSocket port (default: 8765).")
    parser.add_argument("--host", default="127.0.0.1", help="Listen host (default: 127.0.0.1).")
    args, extra = parser.parse_known_args(argv)

    register_with_freefall()

    if args.check:
        import freefall
        import freefall.providers as ff_providers

        status = check_agy_status()
        report = {
            "freefall_version": getattr(freefall, "__version__", "unknown"),
            "agy_registered": "agy" in ff_providers.VENDORS,
            "spec_ok": ff_providers.spec_problem(args.provider) is None,
            "agy_cli": status,
        }
        print(json.dumps(report, indent=2))
        return 0 if report["agy_registered"] and report["spec_ok"] else 1

    # Hand off to Freefall's own `serve` CLI with `agy:` registered in-process.
    from freefall.cli import main as freefall_main

    serve_args = [
        "serve",
        "--host",
        args.host,
        "--port",
        str(args.port),
        "--provider",
        args.provider,
        "--decider",
        args.decider,
        *extra,
    ]
    return int(freefall_main(serve_args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
