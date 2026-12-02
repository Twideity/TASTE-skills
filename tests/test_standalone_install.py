import importlib.util
import sys
from pathlib import Path


def test_registered_skill_directory_survives_install_rollback(tmp_path, monkeypatch):
    skills = tmp_path / "skills"
    installed = skills / "recommend-papers"
    installed.mkdir(parents=True)
    entry = installed / "SKILL.md"
    entry.write_text("installed skill", encoding="utf-8")
    source = Path(__file__).resolve().parents[1] / "skills" / "recommend-papers" / "install.py"
    spec = importlib.util.spec_from_file_location("standalone_installer", source)
    installer = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    spec.loader.exec_module(installer)
    monkeypatch.setattr(installer, "USER_SKILLS", skills)
    monkeypatch.setattr(installer, "INSTALLED_SKILL", installed)
    monkeypatch.setattr(installer, "SOURCE_SKILL", installed)

    registration, backup = installer.register_skill()
    assert (registration, backup) == ("in-place", None)
    installer.rollback_registration(registration, backup)
    assert entry.read_text(encoding="utf-8") == "installed skill"
    assert not installed.is_symlink()
