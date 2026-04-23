# 04 — API: resource CRUD, Pydantic schemas, error handling

## Objective
Implement a first real resource (`items`) end-to-end: model → schemas → router → migration → error handling. Any future resource follows this template.

## Tech stack
- FastAPI routers + `Depends`
- Pydantic v2 schemas
- SQLAlchemy 2.0 session pattern from 02

## Prerequisites
- 03-auth complete — we'll protect write endpoints with `Depends(get_current_user)`

## Tasks (do in order)

1. **`app/models/item.py`** — `Item` model:
   - `id: Mapped[int]` PK
   - `owner_id: Mapped[int]` FK(`users.id`, `ondelete="CASCADE"`)
   - `title: Mapped[str]` (length 255, indexed)
   - `description: Mapped[str | None]` (Text)
   - `created_at: Mapped[datetime]` server_default=now()
   - Generate migration: `alembic revision --autogenerate -m "add items"` → `alembic upgrade head`

2. **`app/schemas/item.py`** — `ItemCreate` (title required, description optional), `ItemUpdate` (both optional), `ItemOut` (from_attributes=True).

3. **`app/routers/items.py`** — `APIRouter(prefix="/items", tags=["items"])`:
   - `GET /` — list current user's items (paginated via `skip`/`limit` query params, cap 100)
   - `GET /{item_id}` — 404 if not found, 403 if not owner
   - `POST /` — create (body `ItemCreate`), 201
   - `PATCH /{item_id}` — partial update
   - `DELETE /{item_id}` — 204

4. **`app/errors.py`** — central exception handlers in `main.py`:
   - Add `@app.exception_handler(IntegrityError)` returning 409 with a structured error body
   - Add `@app.exception_handler(RequestValidationError)` returning 422 with `{error: "validation_failed", details: [...]}`
   - All HTTPExceptions return `{error: <code>, message: <str>, status: <int>}`

5. **Wire into `main.py`**: `app.include_router(items_router)`. Add a trivial `GET /` landing that lists available routes.

## Files to create (explicit)
- `app/models/item.py`
- `app/schemas/item.py`
- `app/routers/items.py`
- `app/errors.py`
- Alembic migration under `alembic/versions/`

## Success criteria
```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 &
sleep 2
EMAIL="api-$RANDOM@example.com"
curl -fs -X POST http://127.0.0.1:8000/auth/register -H 'content-type: application/json' -d "{\"email\":\"$EMAIL\",\"password\":\"itemspass123\"}" > /dev/null
TOKEN=$(curl -fs -X POST http://127.0.0.1:8000/auth/login -H 'content-type: application/json' -d "{\"email\":\"$EMAIL\",\"password\":\"itemspass123\"}" | python -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8000/items -H "content-type: application/json" -d '{"title":"demo"}' | grep -q '^401$' && echo "auth-guard: PASS"
ID=$(curl -fs -X POST http://127.0.0.1:8000/items -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' -d '{"title":"demo"}' | python -c 'import sys,json;print(json.load(sys.stdin)["id"])')
curl -fs http://127.0.0.1:8000/items -H "Authorization: Bearer $TOKEN" | grep -q "\"id\":$ID" && echo "list: PASS"
curl -fs -X PATCH "http://127.0.0.1:8000/items/$ID" -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' -d '{"title":"upd"}' | grep -q '"title":"upd"' && echo "patch: PASS"
curl -s -o /dev/null -w '%{http_code}' -X DELETE "http://127.0.0.1:8000/items/$ID" -H "Authorization: Bearer $TOKEN" | grep -q '^204$' && echo "delete: PASS"
pkill -f 'uvicorn app.main:app'
```
All four `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(04): items CRUD + error handlers"
```
