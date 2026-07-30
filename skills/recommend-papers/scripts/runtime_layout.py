from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any


SKILL_NAME = "recommend-papers"
ENVIRONMENT_BASENAME = "taste"


def work_root() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        configured = Path(base).expanduser() if base else None
        root = configured if configured is not None and configured.is_absolute() else Path.home() / "AppData" / "Local"
        return (root / "TASTE" / SKILL_NAME).resolve(strict=False)
    if sys.platform == "darwin":
        return (Path.home() / "Library" / "Application Support" / "TASTE" / SKILL_NAME).resolve(strict=False)
    base = str(os.environ.get("XDG_DATA_HOME") or "").strip()
    configured = Path(base).expanduser() if base else None
    root = configured if configured is not None and configured.is_absolute() else Path.home() / ".local" / "share"
    return (root / "taste" / SKILL_NAME).resolve(strict=False)


def same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def environment_root(python: Path) -> Path:
    return python.parent.parent


def environment_name_is_valid(name: str) -> bool:
    suffix = name[len(ENVIRONMENT_BASENAME):] if name.startswith(ENVIRONMENT_BASENAME) else ""
    return name == ENVIRONMENT_BASENAME or (suffix.isdecimal() and int(suffix) >= 1 and str(int(suffix)) == suffix)


def environment_is_managed(root: Path, root_dir: Path | None = None) -> bool:
    owner = root_dir or work_root()
    return environment_name_is_valid(root.name) and same_path(root.parent, owner)


def venv_python(root: Path) -> Path:
    return root / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def installation_state(root_dir: Path | None = None) -> dict[str, Any]:
    owner = root_dir or work_root()
    try:
        value = json.loads((owner / "installation.json").read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def managed_python(root_dir: Path | None = None) -> Path | None:
    owner = root_dir or work_root()
    state = installation_state(owner)
    configured_root = state.get("work_root")
    configured_python = state.get("python")
    if not isinstance(configured_root, str) or not isinstance(configured_python, str):
        return None
    candidate = Path(configured_python).expanduser()
    environment = environment_root(candidate)
    expected = venv_python(environment)
    configured_owner = Path(configured_root).expanduser()
    if not candidate.is_absolute() or not configured_owner.is_absolute() or not same_path(configured_owner, owner):
        return None
    if not environment_is_managed(environment, owner) or not same_path(candidate, expected):
        return None
    return candidate if candidate.is_file() else None
