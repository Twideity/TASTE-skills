from __future__ import annotations

import os
from typing import Any

from dotenv import dotenv_values
from runtime_layout import work_root


DEFAULT_OPENREVIEW_ENV = work_root() / "config" / "read.env"


def openreview_settings() -> dict[str, Any]:
    values = dotenv_values(DEFAULT_OPENREVIEW_ENV) if DEFAULT_OPENREVIEW_ENV.is_file() else {}
    username = str(os.environ.get("OPENREVIEW_USERNAME") or values.get("OPENREVIEW_USERNAME") or "").strip()
    password = str(os.environ.get("OPENREVIEW_PASSWORD") or values.get("OPENREVIEW_PASSWORD") or "").strip()
    return {
        "username": username,
        "password": password,
        "authenticated": bool(username and password),
    }
