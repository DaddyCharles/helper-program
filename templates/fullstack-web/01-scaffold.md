# 01 — Monorepo scaffold: {PROJECT_NAME}

## Objective
A single repo with `backend/` (FastAPI) and `frontend/` (React+TS), a shared `types/` package consumed by both, and `docker-compose.yml` that brings up Postgres + backend + frontend with one command.

## Tech stack
- pnpm workspaces (for the TS side)
- Python `uv` or `pip` with a venv inside `backend/`
- Docker Compose v2
- Postgres 16

## Prerequisites
- Node 20+, pnpm 9+
- Python 3.11+
- Docker Desktop running

## Tasks (do in order)

1. **Top-level layout**:
   ```
   {PROJECT_NAME}/
     backend/
     frontend/
     packages/shared-types/     # TS types generated from backend OpenAPI
     docker-compose.yml
     .env.example
     pnpm-workspace.yaml
     package.json               # workspace root with turbo-ish scripts
     README.md
   ```
   `pnpm-workspace.yaml`:
   ```yaml
   packages: ['frontend', 'packages/*']
   ```

2. **`docker-compose.yml`** — three services with healthchecks:
   ```yaml
   services:
     db:
       image: postgres:16
       environment: { POSTGRES_PASSWORD: devpass, POSTGRES_DB: {PROJECT_NAME} }
       ports: ['5432:5432']
       healthcheck: { test: ['CMD-SHELL', 'pg_isready -U postgres'], interval: 2s, retries: 10 }
       volumes: ['pgdata:/var/lib/postgresql/data']
     backend:
       build: ./backend
       environment:
         DATABASE_URL: postgresql+psycopg://postgres:devpass@db:5432/{PROJECT_NAME}
         JWT_SECRET: devsecret
       depends_on: { db: { condition: service_healthy } }
       ports: ['8000:8000']
     frontend:
       build: ./frontend
       environment: { VITE_API_BASE: http://localhost:8000 }
       ports: ['5173:5173']
   volumes: { pgdata: {} }
   ```

3. **Root `package.json` scripts** — the developer's command palette:
   ```json
   {
     "scripts": {
       "dev": "docker compose up --build",
       "dev:down": "docker compose down",
       "gen:types": "pnpm --filter shared-types run gen",
       "lint": "pnpm -r run lint",
       "typecheck": "pnpm -r run typecheck",
       "test": "pnpm -r run test"
     }
   }
   ```

4. **`.env.example`**:
   ```
   POSTGRES_PASSWORD=devpass
   JWT_SECRET=devsecret
   VITE_API_BASE=http://localhost:8000
   ```
   `.env.local` is in `.gitignore`. Document that `docker compose --env-file .env.local up` picks it up.

5. **Placeholder builds** — each subproject has a stub Dockerfile that prints "ready" so `docker compose up` succeeds end-to-end before 02/03 flesh them out. Backend Dockerfile: `FROM python:3.11-slim; CMD ["python", "-c", "print('backend placeholder'); import time; time.sleep(1e9)"]`. Frontend Dockerfile similar with node.

## Files to create (explicit)
- `pnpm-workspace.yaml`, `package.json`, `.env.example`, `.gitignore`, `README.md`
- `docker-compose.yml`
- `backend/Dockerfile`, `backend/.dockerignore`
- `frontend/Dockerfile`, `frontend/.dockerignore`
- `packages/shared-types/package.json`, `tsconfig.json`, `src/index.ts` (empty export)

## Success criteria
```bash
# Compose file parses + resolves
docker compose config >/dev/null && echo "compose: PASS" || echo "compose: FAIL"
pnpm install
pnpm -r run typecheck || true   # ok if nothing to typecheck yet
# Volumes and services named as expected
docker compose config --services | sort | paste -sd, - | grep -q "backend,db,frontend" && echo "services: PASS" || echo "services: FAIL"
# .env.example committed, .env.local NOT committed
test -f .env.example && echo "env.example: PASS" || echo "env.example: FAIL"
grep -q "^\.env\.local$" .gitignore && echo "gitignore: PASS" || echo "gitignore: FAIL"
```
All four `PASS` lines required.

## Git
```bash
git init -b main
git add -A && git commit -m "feat(01): monorepo scaffold + docker compose"
```
