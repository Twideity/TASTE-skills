# TASTE Skills

`recommend-papers` helps Codex discover papers, read original sources and compare their evidence. Its local Python commands retrieve papers from scholarly services, verify their identity and version, and cache the results. Codex reads the papers by default. The optional external reader uses a separately installed and authenticated Claude CLI.

## Install

The complete skill lives in `skills/recommend-papers/`. It includes its installer, Python requirements and acquisition code. Install with Python 3.10 or newer and internet access for the package downloads. All default commands run locally and contact scholarly sources directly.

If a skill installer has already copied the folder into your skills directory, open that copied folder and run its own installer. For example, on macOS or Linux:

```sh
cd ~/.codex/skills/recommend-papers
python3 install.py
python3 scripts/paper_service.py doctor
```

To install from a checkout instead, run the same installer through the repository entry point:

```sh
git clone https://github.com/Twideity/TASTE-skills.git
cd TASTE-skills
python3 install.py
python3 skills/recommend-papers/scripts/paper_service.py doctor
```

On Windows, use `py -3` in place of `python3`. On Linux distributions that package `venv` separately, install the matching Python venv package first.

Both entry points create or reuse a private `taste` virtual environment and record its interpreter in `installation.json`. The installer inside the skill folder sets up that copy in place, including in a custom skills directory. The repository installer also registers the skill under `~/.agents/skills` and backs up a conflicting installation. Keep the checkout at the same location because the registered skill normally links to it. To update from Git, pull changes there and rerun the repository installer.

Work directories:

- macOS: `~/Library/Application Support/TASTE/recommend-papers`
- Windows: `%LOCALAPPDATA%/TASTE/recommend-papers`
- Linux: `${XDG_DATA_HOME:-$HOME/.local/share}/taste/recommend-papers`

For authenticated OpenReview access, configure `OPENREVIEW_USERNAME` and `OPENREVIEW_PASSWORD` in `<work-root>/config/read.env`. Empty values use anonymous public access. Do not copy credentials into plans, reports or source repositories.

## Use through Codex

Invoke `$recommend-papers` with your research question, date range if relevant, and the comparison or decision you care about. Codex screens broadly before selecting originals and reports in the conversation by default. The [skill entry point](skills/recommend-papers/SKILL.md) links to [discovery and reading commands](skills/recommend-papers/references/research-modes.md) and the [optional managed workflow](skills/recommend-papers/references/service-contract.md).

The installed `scripts/paper_service.py` selects the managed interpreter recorded by the installer. Use `--help` for commands and `doctor` for runtime diagnosis.

## Validation and development

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

Use the managed environment's Python for an existing installation. `pytest` is a development dependency: it runs both unittest classes and pytest functions. Unittest discovery alone does not execute the whole suite. Tests cover observable acquisition, identity, version, query, reader-context and artifact-consistency behavior. Scientific quality additionally requires primary-source checks and task-level evaluation; a higher test count does not establish a better review.

Runtime acquisition writes only under the managed work directory. Source, cache hashes, original PDFs, bounded retries, shared cooldowns and public-submission safeguards are retained. Do not bypass challenges with another client or change a user's provider to recover from an error.

## 中文说明

在对话中用 `$recommend-papers` 说明研究问题。宽范围调研优先减少遗漏，初筛保留有待核查的工作；涉及关键判断时回到原文、附录或作者代码，给出发表时间、团队、证据和适用范围。需要保存进度或输出排序时，可以使用托管工作流。

Released under the [MIT License](LICENSE).
