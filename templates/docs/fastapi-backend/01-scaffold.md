# 01 — Scaffold: {PROJECT_NAME}

## Objective
Create the base FastAPI project layout, dependency manifest, env config, and Docker runtime so every later doc can build on a stable foundation.

## Tech stack
- Python 3.11+
- FastAPI, Uvicorn (ASGI server)
- pydantic-settings (typed env config)
- python-dotenv (local .env loading)
- Docker / docker-compose (runtime)

## Prerequisites
- Python 3.11+ installed (`python3 --version`)
- `pip` and `venv` available
- Docker Desktop running (optional for now — required in 06-deploy.md)

## Tasks (do in order)

1. **Create the folder layout** at the project root:
   ```
   {PROJECT_NAME}/
     app/
       __init__.py
       main.py
       config.py
       routers/__init__.py
       models/__init__.py
       schemas/__init__.py
       db/__init__.py
     tests/__init__.py
     .env.example
     pyproject.toml
     Dockerfile
     docker-compose.yml
     README.md
   ```

2. **Write `pyproject.toml`** with `[project]` metadata (name, version 0.1.0, Python >=3.11) and deps: `fastapi`, `uvicorn[standard]`, `pydantic-settings`, `python-dotenv`, `sqlalchemy`, `alembic`, `psycopg2-binary`, `passlib[bcrypt]`, `python-jose[cryptography]`, `python-multipart`, `httpx`. Dev group: `pytest`, `pytest-asyncio`, `httpx`, `ruff`. **ALWAYS check current versions on PyPI with `pip index versions <pkg>` before pinning — never specify a version higher than what exists.**

3. **Write `app/config.py`** using `pydantic_settings.BaseSettings`:
   - `DATABASE_URL: str`
   - `JWT_SECRET: str`
   - `JWT_ALGORITHM: str = "HS256"`
   - `ACCESS_TOKEN_EXPIRE_MINUTES: int = 60`
   - `ENV: str = "dev"`
   - Use `model_config = SettingsConfigDict(env_file=".env", extra="ignore")`
   - Export `settings = Settings()`

4. **Write `app/main.py`**:
   - Create `app = FastAPI(title="{PROJECT_NAME}", version="0.1.0")`
   - Add `GET /health` returning `{"status": "ok", "version": app.version}`
   - Include routers will happen in later docs — leave a `# TODO(02-database, 03-auth, 04-api)` marker

5. **Write `.env.example`** with `DATABASE_URL=postgresql+psycopg2://user:pass@localhost:5432/{PROJECT_NAME}`, `JWT_SECRET=change-me-to-a-long-random-string`, `ENV=dev`. Copy to `.env` locally.

## Files to create (explicit)
- `pyproject.toml`
- `.env.example`
- `.gitignore` (include `.venv/`, `__pycache__/`, `.env`, `.pytest_cache/`, `*.egg-info/`)
- `app/__init__.py` (empty)
- `app/main.py`
- `app/config.py`
- `app/routers/__init__.py`, `app/models/__init__.py`, `app/schemas/__init__.py`, `app/db/__init__.py` (all empty)
- `tests/__init__.py` (empty)
- `README.md` — minimal; detailed README is regenerated at build completion

## Success criteria (run these exact commands)
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
python -c "from app.config import settings; print('OK' if settings.JWT_SECRET else 'FAIL')"
uvicorn app.main:app --host 127.0.0.1 --port 8000 &
sleep 2
curl -fs http://127.0.0.1:8000/health | grep -q '"status":"ok"' && echo PASS || echo FAIL
pkill -f 'uvicorn app.main:app'
```
All three commands must exit 0 and the last line must print `PASS`.

## Git
When all success criteria pass, commit:
```bash
git add -A && git commit -m "feat(01): scaffold FastAPI project structure"
```
