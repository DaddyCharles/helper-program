# 02 — Backend: FastAPI + SQLAlchemy + JWT

## Objective
Real FastAPI app with Pydantic settings, SQLAlchemy 2.0 + Postgres via psycopg3, JWT auth, and an `/items` CRUD exposed under `/api/v1`.

## Tech stack
- FastAPI 0.115+, Uvicorn
- SQLAlchemy 2.0 (async) + psycopg3
- Pydantic v2 + `pydantic-settings`
- Alembic for migrations
- `passlib[bcrypt]`, `python-jose[cryptography]`

## Prerequisites
- 01-scaffold complete, `docker compose up db` is healthy

## Tasks (do in order)

1. **`backend/pyproject.toml`** — deps pinned:
   ```toml
   [project]
   dependencies = [
     "fastapi>=0.115", "uvicorn[standard]>=0.30",
     "sqlalchemy[asyncio]>=2.0", "psycopg[binary]>=3.2", "alembic>=1.13",
     "pydantic>=2", "pydantic-settings>=2",
     "passlib[bcrypt]>=1.7", "python-jose[cryptography]>=3.3"
   ]
   ```

2. **Layered layout** — `backend/app/`:
   ```
   app/
     main.py              # FastAPI() factory, CORS, routers
     core/config.py       # Settings(BaseSettings)
     core/security.py     # hash_password, verify_password, create_access_token, decode_token
     db/session.py        # async engine + session_maker
     db/base.py           # DeclarativeBase
     models/user.py, item.py
     schemas/user.py, item.py, auth.py
     api/v1/routes/{auth,items}.py
     api/deps.py          # get_db, get_current_user
   ```

3. **Settings + CORS** — `config.py`:
   ```python
   class Settings(BaseSettings):
       database_url: str
       jwt_secret: str
       jwt_algorithm: str = "HS256"
       access_token_minutes: int = 60
       cors_origins: list[str] = ["http://localhost:5173"]
       model_config = SettingsConfigDict(env_file=".env")
   ```
   `main.py` adds `CORSMiddleware` using `settings.cors_origins`.

4. **Auth endpoints** — `/api/v1/auth`:
   - `POST /register` — email + password → create user (hash), return `{ user }`
   - `POST /login` — verify, return `{ access_token }`
   - `get_current_user` dependency decodes Bearer token, loads user or raises `HTTPException(401)`.

5. **Items CRUD + migrations**:
   - `POST /items`, `GET /items`, `GET /items/{id}`, `PATCH /items/{id}`, `DELETE /items/{id}` — all require auth and scope by `owner_id = current_user.id`.
   - `alembic init migrations`, configure `env.py` async. First revision: create `users`, `items`.
   - Replace `backend/Dockerfile` placeholder with a real one: `FROM python:3.11-slim`, copy, `pip install -e .`, `CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]`.

## Files to create (explicit)
- `backend/pyproject.toml`, `backend/Dockerfile`
- Everything under `backend/app/` listed above
- `backend/migrations/env.py`, `backend/migrations/versions/0001_init.py`
- `backend/tests/test_auth.py` (smoke: register → login → whoami)

## Success criteria
```bash
# Build the backend image
docker compose build backend
docker compose up -d db
# Wait for DB to be healthy
for i in 1 2 3 4 5 6 7 8 9 10; do
  docker compose ps db | grep -q healthy && break; sleep 1
done
docker compose up -d backend
sleep 5
# OpenAPI exposes auth + items
curl -fs http://localhost:8000/openapi.json | python3 -c "import sys,json; d=json.load(sys.stdin); p=d['paths']; assert '/api/v1/auth/login' in p and any(k.startswith('/api/v1/items') for k in p); print('openapi: PASS')"
# Full flow
TOKEN=$(curl -fs -X POST http://localhost:8000/api/v1/auth/register -H 'content-type: application/json' -d '{"email":"t@t.t","password":"pw123456"}' >/dev/null; curl -fs -X POST http://localhost:8000/api/v1/auth/login -H 'content-type: application/json' -d '{"email":"t@t.t","password":"pw123456"}' | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")
curl -fs -X POST http://localhost:8000/api/v1/items -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' -d '{"name":"a"}' | grep -q '"name":"a"' && echo "crud: PASS" || echo "crud: FAIL"
docker compose down
```
Both `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(02): fastapi + sqlalchemy + JWT auth + items CRUD"
```
