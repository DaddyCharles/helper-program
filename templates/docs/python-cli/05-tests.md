# 05 — Tests with pytest + CliRunner

## Objective
Every command has an invocation test (Typer's `CliRunner`), plus unit tests for core business logic and config loading. Coverage gate at 80% for `src/{PROJECT_NAME}/`.

## Tech stack
- pytest 8+
- `typer.testing.CliRunner` (built in)
- `pytest-cov` for coverage
- `tmp_path` fixture for filesystem isolation

## Prerequisites
- 04-output complete

## Tasks (do in order)

1. **Install dev deps**:
   ```bash
   pip install pytest pytest-cov
   ```
   Extend `pyproject.toml`:
   ```toml
   [tool.pytest.ini_options]
   addopts = "-ra --strict-markers --strict-config"
   testpaths = ["tests"]
   [tool.coverage.report]
   fail_under = 80
   show_missing = true
   ```

2. **`tests/conftest.py`**:
   ```python
   import pytest
   from typer.testing import CliRunner
   from {PROJECT_NAME}.cli import app

   @pytest.fixture
   def runner() -> CliRunner: return CliRunner(mix_stderr=False)

   @pytest.fixture
   def cli_app(): return app
   ```

3. **Command tests** — `tests/test_cli.py`:
   ```python
   def test_version(runner, cli_app):
       r = runner.invoke(cli_app, ["version"])
       assert r.exit_code == 0
       assert "v0.1.0" in r.stdout

   def test_items_add_validates_priority(runner, cli_app):
       r = runner.invoke(cli_app, ["items", "add", "x", "--priority", "99"])
       assert r.exit_code != 0
       assert "priority" in (r.stderr + r.stdout).lower()

   def test_json_mode_outputs_valid_json(runner, cli_app):
       import json
       r = runner.invoke(cli_app, ["--json", "items", "list"])
       assert r.exit_code == 0
       json.loads(r.stdout)  # raises on invalid
   ```

4. **Config isolation tests** — `tests/test_config.py`, uses `tmp_path` as `XDG_CONFIG_HOME`, writes a minimal TOML, asserts `load_config()` picks it up. Also assert env vars override file, and CLI overrides trump env.

5. **CI-friendly run** — a single command that prints a summary:
   ```bash
   pytest --cov={PROJECT_NAME} --cov-report=term-missing
   ```

## Files to create (explicit)
- `tests/conftest.py`
- `tests/test_cli.py`, `tests/test_config.py`, `tests/test_core_items.py`
- (Update) `pyproject.toml` (pytest + coverage config)

## Success criteria
```bash
. .venv/bin/activate
ruff check src tests
mypy src
pytest -q
pytest --cov={PROJECT_NAME} --cov-report=term --cov-fail-under=80 >/tmp/cov.$$ 2>&1
grep -qE "TOTAL.*[89][0-9]%|TOTAL.*100%" /tmp/cov.$$ && echo "coverage: PASS" || echo "coverage: FAIL"
rm -f /tmp/cov.$$
```
`ruff`, `mypy`, and `pytest` must exit 0; `coverage: PASS` required.

## Git
```bash
git add -A && git commit -m "feat(05): pytest + clirunner + 80% coverage gate"
```
