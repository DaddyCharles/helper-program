# 05 — Tests: pytest + fixtures + API test suite

## Objective
Build a pytest suite that can cold-boot the app against an isolated SQLite or Postgres test DB, create test users, and exercise every endpoint from 03+04.

## Tech stack
- pytest, pytest-asyncio
- httpx AsyncClient (spin the app in-process, no uvicorn needed)
- SQLAlchemy with a dedicated test engine

## Prerequisites
- 04-api complete

## Tasks (do in order)

1. **`tests/conftest.py`** — session-scoped fixtures:
   - Override `settings.DATABASE_URL` to an isolated test DB (SQLite file `./test.db` if you want zero-setup; otherwise a `TEST_DATABASE_URL` env var).
   - Fixture `engine` — create all tables on startup, drop on teardown.
   - Fixture `db_session` — SAVEPOINT-scoped session that rolls back after each test.
   - Fixture `client` — `httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")`.
   - Fixture `auth_headers` — registers a unique user + logs in + returns `{"Authorization": f"Bearer {token}"}`.

2. **`tests/test_health.py`** — trivial smoke: `GET /health` returns `{"status":"ok"}`.

3. **`tests/test_auth.py`** — cover:
   - register success → 201 with user body
   - register duplicate → 409
   - register weak password → 422
   - login ok → token non-empty
   - login bad password → 401
   - `GET /auth/me` with valid token → matching email
   - `GET /auth/me` with no token → 401

4. **`tests/test_items.py`** — cover GET list (empty), create, get by id, patch, delete, ownership isolation (user A can't read user B's items → 403 or 404 depending on your policy — pick one and test it).

5. **`pytest.ini`** (or `[tool.pytest.ini_options]` in pyproject) — `asyncio_mode=auto`, `testpaths=["tests"]`. Add a `Makefile` target `make test` → `pytest -x -q`.

## Files to create (explicit)
- `tests/conftest.py`
- `tests/test_health.py`
- `tests/test_auth.py`
- `tests/test_items.py`
- `pytest.ini` (or pyproject block)
- `Makefile` (optional but recommended)

## Success criteria
```bash
pytest -x -q 2>&1 | tee /tmp/{PROJECT_NAME}-pytest.log
grep -E '^[0-9]+ passed' /tmp/{PROJECT_NAME}-pytest.log && echo "PASS" || echo "FAIL"
```
Exit code 0 and at least one line matching `N passed`.

## Git
```bash
git add -A && git commit -m "test(05): pytest fixtures + auth + items coverage"
```
