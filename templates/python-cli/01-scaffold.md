# 01 — Scaffold: {PROJECT_NAME}

## Objective
A clean Python 3.11+ package layout with `pyproject.toml`, an installable console script entry point, and Ruff + mypy configured strictly.

## Tech stack
- Python 3.11+
- `hatchling` build backend (via `pyproject.toml`)
- Ruff (lint + format) and mypy (strict)
- `uv` if available, otherwise `pip` with a venv

## Prerequisites
- Python 3.11+ (`python3 --version`)
- `uv` optional (`pipx install uv` or `pip install uv`)

## Tasks (do in order)

1. **Venv + layout**:
   ```bash
   python3 -m venv .venv && . .venv/bin/activate
   mkdir -p src/{PROJECT_NAME}/ tests/
   touch src/{PROJECT_NAME}/__init__.py src/{PROJECT_NAME}/__main__.py
   ```

2. **`pyproject.toml`** (hatchling). Fields: `name`, `version = "0.1.0"`, `requires-python = ">=3.11"`, `dependencies = ["typer>=0.12", "rich>=13", "pydantic>=2"]`. `[project.scripts]` maps `{PROJECT_NAME} = "{PROJECT_NAME}.cli:app"`. `[tool.hatch.build.targets.wheel] packages = ["src/{PROJECT_NAME}"]`. Configure Ruff (`line-length = 100`, select `E,F,I,B,UP,RUF`) and mypy (`strict = true`, `python_version = "3.11"`).

3. **`src/{PROJECT_NAME}/cli.py`** — minimal Typer entry:
   ```python
   import typer
   from rich.console import Console
   app = typer.Typer(no_args_is_help=True, add_completion=False)
   console = Console()

   @app.command()
   def version() -> None:
       """Print version."""
       from {PROJECT_NAME} import __version__
       console.print(f"[bold]{PROJECT_NAME}[/] v{__version__}")
   ```
   Set `__version__ = "0.1.0"` in `__init__.py`. `__main__.py`: `from .cli import app; app()`.

4. **Install editable**:
   ```bash
   pip install -e ".[dev]"    # or: uv pip install -e .
   pip install ruff mypy pytest
   ```

5. **Smoke-test the entry point**:
   ```bash
   {PROJECT_NAME} version
   python -m {PROJECT_NAME} version
   ```

## Files to create (explicit)
- `pyproject.toml`
- `src/{PROJECT_NAME}/__init__.py`, `__main__.py`, `cli.py`
- `tests/__init__.py`
- `.gitignore` (`.venv`, `dist`, `build`, `*.egg-info`, `__pycache__`)
- `README.md`

## Success criteria
```bash
. .venv/bin/activate
pip install -e . >/dev/null
ruff check src tests
mypy src
{PROJECT_NAME} version | grep -q "v0.1.0" && echo "entrypoint: PASS" || echo "entrypoint: FAIL"
python -m {PROJECT_NAME} version | grep -q "v0.1.0" && echo "module: PASS" || echo "module: FAIL"
```
Both `PASS` lines required; `ruff` and `mypy` must exit 0.

## Git
```bash
git add -A && git commit -m "feat(01): scaffold typer cli with strict ruff/mypy"
```
