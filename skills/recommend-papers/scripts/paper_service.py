#!/usr/bin/env python3
from __future__ import annotations

import json
import sys


MINIMUM_PYTHON = (3, 10)
sys.dont_write_bytecode = True


def bootstrap_error(message: str, **details: object) -> int:
    payload = {
        "status": "error",
        "error_type": "runtime_setup",
        "message": message,
        "python": sys.executable,
        "python_version": sys.version.split()[0],
        **details,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 2


def run() -> int:
    if sys.version_info < MINIMUM_PYTHON:
        return bootstrap_error("recommend-papers requires Python 3.10 or newer.")
    try:
        from recommend_service.cli import main
    except ModuleNotFoundError as exc:
        return bootstrap_error(
            "A required Python package is unavailable.",
            missing_module=exc.name or "unknown",
        )
    return main()


if __name__ == "__main__":
    raise SystemExit(run())
