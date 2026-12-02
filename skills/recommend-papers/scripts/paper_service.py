#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True

from runtime_layout import managed_python, same_path


MINIMUM_PYTHON = (3, 10)
RUNTIME_HANDOFF = "RECOMMEND_PAPERS_RUNTIME_HANDOFF"


def same_executable(left: Path, right: Path) -> bool:
    return same_path(left, right)


def use_managed_runtime() -> str | None:
    target = managed_python()
    if target is None:
        return "The installer-managed taste virtual environment is unavailable."
    if same_executable(target, Path(sys.executable)) and sys.flags.utf8_mode:
        os.environ.pop(RUNTIME_HANDOFF, None)
        return None
    if os.environ.get(RUNTIME_HANDOFF) == "1":
        return "The installer-managed Python runtime could not be activated."
    environment = os.environ.copy()
    environment[RUNTIME_HANDOFF] = "1"
    environment["PYTHONUTF8"] = "1"
    try:
        os.execve(
            str(target),
            [str(target), str(Path(__file__).resolve()), *sys.argv[1:]],
            environment,
        )
    except OSError as exc:
        return f"The installer-managed Python runtime could not be activated ({exc})."
    return None


def bootstrap_error(message: str, **details: object) -> int:
    installer = Path(__file__).resolve().parents[1] / "install.py"
    command = [sys.executable, str(installer)]
    setup_command = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
    payload = {
        "status": "error",
        "error_type": "runtime_setup",
        "message": f"{message} Run the installer included in this skill, then retry.",
        "setup_command": setup_command,
        "python": sys.executable,
        "python_version": sys.version.split()[0],
        **details,
    }
    print(json.dumps(payload, ensure_ascii=True, indent=2))
    return 2


def run() -> int:
    handoff_error = use_managed_runtime()
    if handoff_error:
        return bootstrap_error(handoff_error)
    if sys.version_info < MINIMUM_PYTHON:
        return bootstrap_error(
            "The recommend-papers runtime is not installed."
        )
    try:
        from recommend_service.cli import main
    except ModuleNotFoundError as exc:
        return bootstrap_error(
            "The recommend-papers runtime is incomplete.",
            missing_module=exc.name or "unknown",
        )
    return main()


if __name__ == "__main__":
    raise SystemExit(run())
