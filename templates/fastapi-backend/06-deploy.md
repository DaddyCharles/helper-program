# 06 — Deploy: Dockerfile + docker-compose + health checks

## Objective
Produce a production-grade image, a local-dev `docker-compose.yml` that runs Postgres + the app together, and a health-check wiring that orchestrators (Kubernetes, Fly, Render, ECS) can consume.

## Tech stack
- Multi-stage Dockerfile (build → runtime)
- docker-compose for local dev
- Non-root runtime user
- `/health` (liveness) + `/ready` (readiness — checks DB)

## Prerequisites
- 05-tests passing (`make test` green)

## Tasks (do in order)

1. **`Dockerfile`** — multi-stage, pinned base image:
   - Builder stage: `python:3.11-slim` → install `build-essential`, copy `pyproject.toml`, `pip install .` into `/opt/venv`.
   - Runtime stage: `python:3.11-slim` → copy `/opt/venv` from builder, copy `./app`, `./alembic`, `alembic.ini`.
   - `USER appuser` (created with `adduser --disabled-password`), `WORKDIR /app`.
   - `EXPOSE 8000`.
   - `CMD ["sh","-c","alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2"]`.
   - Add `HEALTHCHECK --interval=30s --timeout=3s --start-period=10s CMD python -c "import urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"`.

2. **`docker-compose.yml`**:
   - `db`: `postgres:16-alpine` with volume, env POSTGRES_USER/PASSWORD/DB, healthcheck `pg_isready`.
   - `app`: build `.`, `depends_on: db: { condition: service_healthy }`, env from `.env`, port `8000:8000`.
   - Named volume `pgdata`.

3. **Add `/ready` endpoint** in `app/main.py`: opens a DB session, runs `SELECT 1`. Returns 200 `{ready: true}` on success, 503 on failure. Liveness (`/health`) stays cheap — no DB hit.

4. **`.dockerignore`** — exclude `.venv`, `__pycache__`, `tests/`, `.git/`, `.env`, `test.db`, coverage files.

5. **`README.md`** deploy section — one-line `docker compose up --build`, plus production notes: set real `JWT_SECRET`, use a managed Postgres, run 2+ workers or put behind Gunicorn+UvicornWorker for high concurrency.

## Files to create (explicit)
- `Dockerfile`
- `docker-compose.yml`
- `.dockerignore`
- (Update) `app/main.py` for `/ready`
- (Update) `README.md` deploy section

## Success criteria
```bash
docker compose down -v 2>/dev/null || true
docker compose up -d --build
# Wait up to 60s for healthy
for i in $(seq 1 30); do
  if curl -fs http://127.0.0.1:8000/health > /dev/null && curl -fs http://127.0.0.1:8000/ready > /dev/null; then
    echo "compose healthy: PASS"; break
  fi
  sleep 2
done
docker inspect --format='{{.State.Health.Status}}' $(docker compose ps -q app) | grep -q healthy && echo "docker-health: PASS"
docker compose down
```
Both `PASS` lines must print.

## Git
```bash
git add -A && git commit -m "feat(06): dockerfile + compose + health/ready probes"
```
