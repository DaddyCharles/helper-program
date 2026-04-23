# 02 — Database: SQLAlchemy models, Alembic migrations, pooling

## Objective
Wire a PostgreSQL-backed data layer using SQLAlchemy 2.0 (typed ORM), Alembic for migrations, and a tuned connection pool.

## Tech stack
- SQLAlchemy 2.0+ (typed declarative, `Mapped[...]`)
- Alembic (migrations)
- psycopg2-binary (Postgres driver)

## Prerequisites
- 01-scaffold complete (`app/config.py` exports `settings.DATABASE_URL`)
- A local Postgres reachable at the URL in `.env`, OR the `docker-compose.yml` service from 06-deploy (start just the `db` service for now: `docker compose up -d db`)

## Tasks (do in order)

1. **`app/db/session.py`** — create engine with pooling:
   ```python
   from sqlalchemy import create_engine
   from sqlalchemy.orm import sessionmaker, DeclarativeBase
   from app.config import settings

   engine = create_engine(
       settings.DATABASE_URL, pool_size=10, max_overflow=20,
       pool_pre_ping=True, pool_recycle=1800,
   )
   SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

   class Base(DeclarativeBase):
       pass

   def get_db():
       db = SessionLocal()
       try: yield db
       finally: db.close()
   ```

2. **`app/models/user.py`** — declarative `User` model (used again in 03-auth):
   - `id: Mapped[int] = mapped_column(primary_key=True)`
   - `email: Mapped[str] = mapped_column(String(255), unique=True, index=True)`
   - `password_hash: Mapped[str] = mapped_column(String(255))`
   - `is_active: Mapped[bool] = mapped_column(default=True)`
   - `created_at: Mapped[datetime] = mapped_column(server_default=func.now())`

3. **Initialize Alembic**: `alembic init -t async alembic` (or `alembic init alembic` if sticking with sync). In `alembic/env.py`: import `Base` + all models, set `target_metadata = Base.metadata`, and read `sqlalchemy.url` from `settings.DATABASE_URL`. Create the initial migration: `alembic revision --autogenerate -m "init users"` then `alembic upgrade head`.

4. **`app/db/__init__.py`** re-exports `Base`, `SessionLocal`, `engine`, `get_db`.

5. **Smoke endpoint** — add `GET /db/ping` to `app/main.py` that opens a session, runs `SELECT 1`, returns `{"db":"ok"}`.

## Files to create (explicit)
- `app/db/session.py`
- `app/models/user.py`
- `app/db/__init__.py`
- `alembic.ini`, `alembic/env.py`, `alembic/versions/*_init_users.py` (auto-generated)

## Success criteria
```bash
docker compose up -d db && sleep 3   # or ensure local Postgres is up
alembic upgrade head
python -c "
from sqlalchemy import text
from app.db import engine
with engine.connect() as c:
    print('users_exists:', c.execute(text(\"SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_name='users')\")).scalar())
"
uvicorn app.main:app --host 127.0.0.1 --port 8000 &
sleep 2
curl -fs http://127.0.0.1:8000/db/ping | grep -q '"db":"ok"' && echo PASS || echo FAIL
pkill -f 'uvicorn app.main:app'
```
`alembic upgrade head` must exit 0, `users_exists: True`, and the final line `PASS`.

## Git
```bash
git add -A && git commit -m "feat(02): sqlalchemy models + alembic + pooled engine"
```
