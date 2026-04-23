# 02 — Commands and argument parsing

## Objective
Add real subcommands with typed arguments, options, flags, and completion-friendly help. Separate parsing from business logic.

## Tech stack
- Typer (command groups via sub-apps)
- Pydantic for structured argument bundles where useful

## Prerequisites
- 01-scaffold complete, `{PROJECT_NAME} version` works

## Tasks (do in order)

1. **Command modules** — split by concern under `src/{PROJECT_NAME}/commands/`:
   - `items.py` — `list`, `add`, `remove`, `show`
   - `config.py` — `show`, `set`, `unset` (paves the way for 03)
   Each module defines `app = typer.Typer()` and registers commands.

2. **Wire sub-apps in `cli.py`**:
   ```python
   from {PROJECT_NAME}.commands import items as items_cmd, config as config_cmd
   app.add_typer(items_cmd.app, name="items", help="Manage items")
   app.add_typer(config_cmd.app, name="config", help="Manage config")
   ```

3. **Typed arguments** — example `items add`:
   ```python
   @app.command()
   def add(
       name: str = typer.Argument(..., help="Item name"),
       tag: list[str] = typer.Option([], "--tag", "-t", help="Repeatable tag"),
       priority: int = typer.Option(3, min=1, max=5),
       dry_run: bool = typer.Option(False, "--dry-run"),
   ) -> None:
       ...
   ```
   Business logic lives in `src/{PROJECT_NAME}/core/items.py` — the command calls into it; no logic inside the Typer callback.

4. **Exit codes** — import `typer.Exit`. Success → return (implicit 0). User error → `raise typer.BadParameter(...)` (exits 2). Operational failure → `raise typer.Exit(code=1)` with a Rich error printed first.

5. **Shell-completion hint** — add a `{PROJECT_NAME} --install-completion` alias by removing `add_completion=False` ONLY on a flagged build; otherwise document in README: `eval "$({PROJECT_NAME} --show-completion bash)"`.

## Files to create (explicit)
- `src/{PROJECT_NAME}/commands/__init__.py`, `items.py`, `config.py`
- `src/{PROJECT_NAME}/core/__init__.py`, `items.py`
- (Update) `src/{PROJECT_NAME}/cli.py`

## Success criteria
```bash
. .venv/bin/activate
ruff check src
mypy src
{PROJECT_NAME} --help | grep -q "items" && echo "items-group: PASS" || echo "items-group: FAIL"
{PROJECT_NAME} items --help | grep -qE "add|list|remove|show" && echo "items-subs: PASS" || echo "items-subs: FAIL"
{PROJECT_NAME} items add --help | grep -q -- "--dry-run" && echo "flag: PASS" || echo "flag: FAIL"
{PROJECT_NAME} items add foo --priority 99 2>&1 | grep -qiE "invalid|out of range|between" && echo "validation: PASS" || echo "validation: FAIL"
```
All four `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(02): typer sub-apps + typed args + validation"
```
