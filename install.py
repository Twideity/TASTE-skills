#!/usr/bin/env python3
"""Run the installer shipped with the recommend-papers skill."""

import runpy
from pathlib import Path


if __name__ == "__main__":
    installer = Path(__file__).resolve().parent / "skills" / "recommend-papers" / "install.py"
    main = runpy.run_path(str(installer))["main"]
    raise SystemExit(main(register=True))
