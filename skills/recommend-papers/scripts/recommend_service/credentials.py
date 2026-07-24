from __future__ import annotations

import os
import platform
from pathlib import Path
from typing import Any

from dotenv import dotenv_values


def _application_data_root() -> Path:
    if platform.system() == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "TASTE" / "recommend-papers"
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "Application Support" / "TASTE" / "recommend-papers"
    xdg_data = str(os.environ.get("XDG_DATA_HOME") or "").strip()
    base = Path(xdg_data).expanduser() if xdg_data else Path.home() / ".local" / "share"
    return base / "taste" / "recommend-papers"


DEFAULT_OPENREVIEW_ENV = _application_data_root() / "read.env"


def openreview_settings() -> dict[str, Any]:
    configured = str(os.environ.get("RECOMMEND_PAPERS_OPENREVIEW_ENV_FILE") or "").strip()
    path = Path(configured).expanduser().resolve(strict=False) if configured else DEFAULT_OPENREVIEW_ENV
    values = dotenv_values(path) if path.is_file() else {}
    username = str(os.environ.get("OPENREVIEW_USERNAME") or values.get("OPENREVIEW_USERNAME") or "").strip()
    password = str(os.environ.get("OPENREVIEW_PASSWORD") or values.get("OPENREVIEW_PASSWORD") or "").strip()
    return {
        "env_file": path,
        "env_file_exists": path.is_file(),
        "username": username,
        "password": password,
        "authenticated": bool(username and password),
    }
