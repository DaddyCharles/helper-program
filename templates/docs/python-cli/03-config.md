# 03 — Config file + env var overrides

## Objective
A layered config system: defaults < config file (TOML at XDG path) < env vars < CLI flags. Pydantic validates the final object.

## Tech stack
- Pydantic v2 `BaseModel` for schema
- `tomllib` (stdlib, Python 3.11+)
- XDG Base Directory spec for config path

## Prerequisites
- 02-commands complete

## Tasks (do in order)

1. **`src/{PROJECT_NAME}/config.py`** — define schema and loader:
   ```python
   from pydantic import BaseModel, Field
   class AppConfig(BaseModel):
       api_base: str = Field(default="https://api.example.com")
       timeout: float = Field(default=10.0, ge=0.1, le=300)
       default_tags: list[str] = []
   ```
   Function `load_config(cli_overrides: dict[str, object] | None = None) -> AppConfig` that merges in this order: built-in defaults → TOML file (if present) → env vars (`{PROJECT_NAME_UPPER}_API_BASE`, etc.) → CLI overrides.

2. **XDG path resolution**:
   ```python
   import os
   from pathlib import Path
   def config_path() -> Path:
       base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
       return Path(base) / "{PROJECT_NAME}" / "config.toml"
   ```

3. **Wire `config.show|set|unset` commands** (stubbed in 02):
   - `show` — print effective config as TOML via Rich syntax highlighting
   - `set key value` — rewrite TOML preserving other keys (load dict, update, write)
   - `unset key` — remove key if present

4. **Inject config into commands** — add a Typer callback on the root app that loads config once and stashes it on `ctx.obj`. Commands grab it via `ctx.obj["config"]`. Never read env vars or files inside individual commands.

5. **Error handling** — invalid TOML → friendly Rich message + exit 2. Validation error from Pydantic → pretty-print the field path and reason.

## Files to create (explicit)
- `src/{PROJECT_NAME}/config.py`
- (Update) `src/{PROJECT_NAME}/cli.py` — root callback
- (Update) `src/{PROJECT_NAME}/commands/config.py` — implementations

## Success criteria
```bash
. .venv/bin/activate
ruff check src
mypy src
# Env var override respected
XDG_CONFIG_HOME=$(mktemp -d) {PROJECT_NAME_UPPER_ENV}_API_BASE="https://override.example.com" \
  {PROJECT_NAME} config show | grep -q "override.example.com" && echo "env: PASS" || echo "env: FAIL"
# Defaults visible when no file
XDG_CONFIG_HOME=$(mktemp -d) {PROJECT_NAME} config show | grep -q "api_base" && echo "defaults: PASS" || echo "defaults: FAIL"
# Bad TOML surfaces a clean error
D=$(mktemp -d); mkdir -p "$D/{PROJECT_NAME}"; echo 'not valid toml = = =' > "$D/{PROJECT_NAME}/config.toml"
XDG_CONFIG_HOME="$D" {PROJECT_NAME} config show 2>&1 | grep -qiE "invalid|parse|toml" && echo "toml-err: PASS" || echo "toml-err: FAIL"
```
All three `PASS` lines required. (Replace `{PROJECT_NAME_UPPER_ENV}` with the uppercased project name at implementation time.)

## Git
```bash
git add -A && git commit -m "feat(03): layered config (defaults/file/env/flags)"
```
