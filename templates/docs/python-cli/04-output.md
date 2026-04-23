# 04 — Rich output, JSON mode, progress

## Objective
Human output is pretty (Rich tables, colored diffs, progress bars). Machine output is clean JSON on stdout, behind a `--json` global flag. Errors always go to stderr.

## Tech stack
- Rich: `Console`, `Table`, `Progress`, `Syntax`
- Stdlib `json` for machine mode
- Global `--json` + `--quiet` flags via Typer callback

## Prerequisites
- 03-config complete

## Tasks (do in order)

1. **Dual consoles**:
   ```python
   # src/{PROJECT_NAME}/ui.py
   from rich.console import Console
   stdout = Console()
   stderr = Console(stderr=True)
   ```
   All error paths must use `stderr`. Normal output uses `stdout`.

2. **Global flags on root callback**:
   ```python
   @app.callback()
   def root(
       ctx: typer.Context,
       json_mode: bool = typer.Option(False, "--json"),
       quiet: bool = typer.Option(False, "--quiet", "-q"),
   ) -> None:
       ctx.obj = {"config": load_config(), "json": json_mode, "quiet": quiet}
   ```

3. **Output helpers** — `src/{PROJECT_NAME}/ui.py`:
   ```python
   def emit(ctx, payload: object, *, table_fn=None) -> None:
       if ctx.obj.get("json"):
           import json; stdout.print_json(data=payload)
       elif table_fn:
           stdout.print(table_fn(payload))
       else:
           stdout.print(payload)
   ```
   `items list` renders via a `render_items_table(items)` that returns a Rich `Table` with columns `ID`, `Name`, `Priority`, `Tags`.

4. **Progress** — long operations (file processing, network bulk) wrap in:
   ```python
   from rich.progress import Progress
   with Progress(transient=True) as p:
       task = p.add_task("Processing", total=len(items))
       for it in items: do(it); p.advance(task)
   ```
   Skip the progress bar entirely when `--quiet` or `--json` is set.

5. **No Rich markup leaking into JSON** — never pass styled strings (`[red]...[/red]`) into a payload that might become JSON. Keep Rich markup inside the table renderer only.

## Files to create (explicit)
- `src/{PROJECT_NAME}/ui.py`
- (Update) `src/{PROJECT_NAME}/cli.py` (global flags, `ctx.obj`)
- (Update) `src/{PROJECT_NAME}/commands/items.py` (uses `emit`)

## Success criteria
```bash
. .venv/bin/activate
ruff check src
mypy src
# JSON mode emits valid JSON on stdout
{PROJECT_NAME} --json items list | python3 -m json.tool >/dev/null && echo "json: PASS" || echo "json: FAIL"
# Human mode does NOT emit JSON
{PROJECT_NAME} items list 2>/dev/null | grep -qE "^\s*\{" && echo "human: FAIL" || echo "human: PASS"
# Errors go to stderr, not stdout
{PROJECT_NAME} items add "" 2>/dev/null 1>/tmp/out.$$; test ! -s /tmp/out.$$ && echo "stderr: PASS" || echo "stderr: FAIL"
rm -f /tmp/out.$$
```
All three `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(04): rich tables + --json mode + progress"
```
