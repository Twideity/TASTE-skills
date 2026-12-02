#!/usr/bin/env python3
"""Install recommend-papers for the current user with one command."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True

MINIMUM_PYTHON = (3, 10)
SKILL_NAME = "recommend-papers"
SOURCE_SKILL = Path(__file__).resolve().parent
REQUIREMENTS = SOURCE_SKILL / "requirements.txt"
USER_SKILLS = Path.home() / ".agents" / "skills"
INSTALLED_SKILL = USER_SKILLS / SKILL_NAME

sys.path.insert(0, str(SOURCE_SKILL / "scripts"))
from runtime_layout import (  # noqa: E402
    ENVIRONMENT_BASENAME,
    environment_is_managed,
    environment_root,
    managed_python,
    same_path,
    venv_python,
    work_root,
)


WORK_ROOT = work_root()
INSTALL_STATE = WORK_ROOT / "installation.json"
INSTALL_BACKUPS = WORK_ROOT / "skill-backups"
OPENREVIEW_ENV = WORK_ROOT / "config" / "read.env"


def installed_environment() -> Path | None:
    python = managed_python(WORK_ROOT)
    if python is None:
        configured = read_install_state().get("python")
        if not isinstance(configured, str) or not configured.strip():
            return None
        python = Path(configured).expanduser()
    root = environment_root(python)
    version = python_version([str(python)])
    expected = venv_python(root)
    valid = python.is_absolute() and environment_is_managed(root, WORK_ROOT) and same_path(python, expected)
    return root if valid and version and version >= MINIMUM_PYTHON else None


def claim_environment() -> Path:
    parent = WORK_ROOT
    parent.mkdir(parents=True, exist_ok=True)
    index = 0
    while True:
        name = ENVIRONMENT_BASENAME if index == 0 else f"{ENVIRONMENT_BASENAME}{index}"
        candidate = parent / name
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            index += 1


def run(command: list[str], *, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, text=True, capture_output=capture, check=False)


def python_version(prefix: list[str]) -> tuple[int, int, int] | None:
    try:
        result = run(prefix + ["-c", "import json,sys; print(json.dumps(list(sys.version_info[:3])))"], capture=True)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    try:
        value = json.loads(result.stdout.strip())
        return int(value[0]), int(value[1]), int(value[2])
    except (ValueError, TypeError, IndexError, json.JSONDecodeError):
        return None


def candidate_pythons() -> list[list[str]]:
    candidates: list[list[str]] = [[sys.executable]]
    configured = str(os.environ.get("RECOMMEND_PAPERS_PYTHON") or "").strip()
    if configured:
        candidates.insert(0, [str(Path(configured).expanduser())])
    installed = installed_environment()
    if installed is not None:
        candidates.insert(1 if configured else 0, [str(venv_python(installed))])
    for name in ("python3.13", "python3.12", "python3.11", "python3.10", "python3", "python"):
        resolved = shutil.which(name)
        if resolved:
            candidates.append([resolved])
    launcher = shutil.which("py")
    if launcher:
        candidates.extend([[launcher, flag] for flag in ("-3.13", "-3.12", "-3.11", "-3.10")])
    conda = shutil.which("conda")
    if conda:
        result = run([conda, "info", "--base"], capture=True)
        if result.returncode == 0 and result.stdout.strip():
            base = Path(result.stdout.strip())
            candidates.append([str(base / ("python.exe" if platform.system() == "Windows" else "bin/python"))])
    unique: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    for candidate in candidates:
        key = tuple(candidate)
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def select_base_python() -> list[str]:
    for candidate in candidate_pythons():
        version = python_version(candidate)
        if version and version >= MINIMUM_PYTHON:
            return candidate
    raise RuntimeError("No Python 3.10 or newer was found. Install Python, then rerun: python install.py")


def prepare_environment(base_python: list[str]) -> tuple[Path, bool]:
    root = installed_environment()
    created = root is None
    if created:
        root = claim_environment()
        result = run(base_python + ["-m", "venv", str(root)], capture=True)
        if result.returncode != 0:
            shutil.rmtree(root, ignore_errors=True)
            raise RuntimeError("Failed to create the private virtual environment: " + (result.stderr.strip() or result.stdout.strip()))
    target_python = venv_python(root)
    version = python_version([str(target_python)])
    if not version or version < MINIMUM_PYTHON:
        if created:
            shutil.rmtree(root, ignore_errors=True)
        raise RuntimeError("The private virtual environment does not provide Python 3.10 or newer.")
    result = run([str(target_python), "-m", "pip", "install", "--disable-pip-version-check", "-r", str(REQUIREMENTS)], capture=True)
    if result.returncode != 0:
        if created:
            shutil.rmtree(root, ignore_errors=True)
        raise RuntimeError("Failed to install Python dependencies: " + (result.stderr.strip() or result.stdout.strip()))
    return target_python, created


def same_installation(path: Path) -> bool:
    try:
        return path.exists() and path.resolve() == SOURCE_SKILL.resolve()
    except OSError:
        return False


def unique_sibling(path: Path, label: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    candidate = path.with_name(f"{path.name}.{label}-{stamp}")
    counter = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = path.with_name(f"{path.name}.{label}-{stamp}-{counter}")
        counter += 1
    return candidate


def preserve_existing(path: Path) -> Path:
    INSTALL_BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = INSTALL_BACKUPS / f"{path.name}.backup-{stamp}"
    counter = 1
    while backup.exists() or backup.is_symlink():
        backup = INSTALL_BACKUPS / f"{path.name}.backup-{stamp}-{counter}"
        counter += 1
    shutil.move(str(path), str(backup))
    print(f"Preserved existing skill at {backup}")
    return backup


def read_install_state() -> dict[str, object]:
    try:
        value = json.loads(INSTALL_STATE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def write_install_state(registration: str, python: Path, installed: Path) -> None:
    INSTALL_STATE.parent.mkdir(parents=True, exist_ok=True)
    temporary = INSTALL_STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps({
        "schema_version": 2,
        "registration": registration,
        "source": str(SOURCE_SKILL),
        "installed": str(installed),
        "work_root": str(WORK_ROOT),
        "environment": str(environment_root(python)),
        "python": str(python),
        "openreview_env": str(OPENREVIEW_ENV),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, INSTALL_STATE)


def restore_install_state(previous: bytes | None) -> None:
    if previous is None:
        try:
            INSTALL_STATE.unlink()
        except FileNotFoundError:
            pass
        return
    INSTALL_STATE.parent.mkdir(parents=True, exist_ok=True)
    temporary = INSTALL_STATE.with_suffix(".tmp")
    temporary.write_bytes(previous)
    os.replace(temporary, INSTALL_STATE)


def is_managed_copy() -> bool:
    state = read_install_state()
    return (
        state.get("registration") in {"copy", "existing-copy"}
        and state.get("source") == str(SOURCE_SKILL)
        and state.get("installed") == str(INSTALLED_SKILL)
        and INSTALLED_SKILL.is_dir()
        and not INSTALLED_SKILL.is_symlink()
    )


def prepare_copy() -> Path:
    staging = unique_sibling(INSTALLED_SKILL, "staging")
    shutil.copytree(
        SOURCE_SKILL,
        staging,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.env", "*.env.local"),
    )
    return staging


def activate_copy(staging: Path, existing: Path | None = None) -> tuple[str, Path | None]:
    backup = None
    if existing and (existing.exists() or existing.is_symlink()):
        backup = preserve_existing(existing)
    try:
        staging.rename(INSTALLED_SKILL)
    except OSError:
        if backup and not INSTALLED_SKILL.exists() and not INSTALLED_SKILL.is_symlink():
            shutil.move(str(backup), str(INSTALLED_SKILL))
        raise
    return ("existing-copy" if backup else "copy"), backup


def register_skill() -> tuple[str, Path | None]:
    USER_SKILLS.mkdir(parents=True, exist_ok=True)
    if same_installation(INSTALLED_SKILL):
        if same_path(INSTALLED_SKILL.parent.resolve() / INSTALLED_SKILL.name, SOURCE_SKILL):
            return "in-place", None
        return "existing-link", None
    if is_managed_copy():
        return activate_copy(prepare_copy(), INSTALLED_SKILL)
    backup = None
    if INSTALLED_SKILL.exists() or INSTALLED_SKILL.is_symlink():
        backup = preserve_existing(INSTALLED_SKILL)
    if platform.system() == "Windows":
        result = run(["cmd", "/c", "mklink", "/J", str(INSTALLED_SKILL), str(SOURCE_SKILL)], capture=True)
        if result.returncode == 0:
            return "junction", backup
        try:
            registration, _ = activate_copy(prepare_copy())
            return registration, backup
        except OSError:
            if backup and not INSTALLED_SKILL.exists() and not INSTALLED_SKILL.is_symlink():
                shutil.move(str(backup), str(INSTALLED_SKILL))
            raise
    try:
        INSTALLED_SKILL.symlink_to(SOURCE_SKILL, target_is_directory=True)
        return "symlink", backup
    except OSError:
        if backup and not INSTALLED_SKILL.exists() and not INSTALLED_SKILL.is_symlink():
            shutil.move(str(backup), str(INSTALLED_SKILL))
        raise


def rollback_registration(registration: str, backup: Path | None) -> None:
    if registration in {"in-place", "existing-link"}:
        return
    if INSTALLED_SKILL.exists() or INSTALLED_SKILL.is_symlink():
        if INSTALLED_SKILL.is_symlink() or not INSTALLED_SKILL.is_dir():
            INSTALLED_SKILL.unlink()
        else:
            shutil.rmtree(INSTALLED_SKILL)
    if backup is not None and (backup.exists() or backup.is_symlink()):
        shutil.move(str(backup), str(INSTALLED_SKILL))


def verify(python: Path, skill: Path) -> dict[str, object]:
    service = skill / "scripts" / "paper_service.py"
    result = run([str(python), str(service), "doctor"], capture=True)
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Installation verification returned invalid output: {result.stderr.strip()}") from exc
    if result.returncode != 0 or payload.get("status") != "ok":
        raise RuntimeError("Installation verification failed:\n" + json.dumps(payload, ensure_ascii=False, indent=2))
    return payload


def ensure_read_env(installed: Path) -> tuple[Path, bool]:
    path = OPENREVIEW_ENV
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if not path.is_file():
            raise RuntimeError(f"OpenReview credential path exists but is not a file: {path}")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return path, False
    legacy = next(
        (candidate for candidate in (installed / "read.env", SOURCE_SKILL / "read.env") if candidate.is_file()),
        None,
    )
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if not path.is_file():
            raise RuntimeError(f"OpenReview credential path exists but is not a file: {path}")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return path, False
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(legacy.read_bytes() if legacy is not None else b"OPENREVIEW_USERNAME=\nOPENREVIEW_PASSWORD=\n")
        handle.flush()
        os.fsync(handle.fileno())
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return path, True


def main(*, register: bool = False) -> int:
    installed = INSTALLED_SKILL if register else SOURCE_SKILL
    try:
        if not (SOURCE_SKILL / "SKILL.md").is_file() or not REQUIREMENTS.is_file():
            raise RuntimeError("Restore the complete recommend-papers skill folder, including SKILL.md, scripts and requirements.txt.")
        base_python = select_base_python()
        print("Using Python " + ".".join(map(str, python_version(base_python) or ())) + f": {' '.join(base_python)}")
        try:
            previous_state = INSTALL_STATE.read_bytes()
        except FileNotFoundError:
            previous_state = None
        python, environment_created = prepare_environment(base_python)
        registration = ""
        registration_backup = None
        read_env = OPENREVIEW_ENV
        read_env_created = False
        try:
            read_env, read_env_created = ensure_read_env(installed)
            if register:
                registration, registration_backup = register_skill()
            else:
                registration = "in-place"
            write_install_state(registration, python, installed)
            doctor = verify(python, installed)
            shutil.copy2(REQUIREMENTS, WORK_ROOT / "requirements.txt")
        except (OSError, RuntimeError):
            try:
                if registration:
                    rollback_registration(registration, registration_backup)
                if read_env_created:
                    read_env.unlink(missing_ok=True)
            finally:
                restore_install_state(previous_state)
                if environment_created:
                    shutil.rmtree(environment_root(python), ignore_errors=True)
            raise
        print(json.dumps({
            "status": "ok",
            "skill": str(installed),
            "registration": registration,
            "python": str(python),
            "python_version": doctor.get("python_version"),
            "read_env": str(read_env),
            "read_env_created": read_env_created,
            "next": "Restart Codex if the skill is not visible, then invoke $recommend-papers.",
        }, ensure_ascii=False, indent=2))
        return 0
    except (OSError, RuntimeError) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
