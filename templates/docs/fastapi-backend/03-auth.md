# 03 — Auth: JWT, register, login, protected route

## Objective
Implement password-hashed user registration, JWT-based login, and a `get_current_user` dependency that any protected route can use.

## Tech stack
- `passlib[bcrypt]` — password hashing
- `python-jose[cryptography]` — JWT encode/decode
- FastAPI `Depends` for the auth dependency

## Prerequisites
- 02-database complete (`User` model migrated)
- `settings.JWT_SECRET` populated from `.env`

## Tasks (do in order)

1. **`app/auth/security.py`** — primitives:
   - `pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")`
   - `hash_password(plain) -> str`, `verify_password(plain, hashed) -> bool`
   - `create_access_token(subject: str, expires_minutes: int | None = None) -> str` using `jwt.encode` with `exp`, `iat`, `sub`
   - `decode_access_token(token: str) -> dict | None` returning `None` on `JWTError`

2. **`app/schemas/auth.py`** — Pydantic models:
   - `RegisterIn { email: EmailStr, password: str (min_length=8) }`
   - `LoginIn { email: EmailStr, password: str }`
   - `TokenOut { access_token: str, token_type: "bearer" }`
   - `UserOut { id: int, email: EmailStr, is_active: bool }` (from_attributes=True)

3. **`app/routers/auth.py`** — `APIRouter(prefix="/auth", tags=["auth"])`:
   - `POST /register` — create user with hashed password; 409 on duplicate email
   - `POST /login` — verify password; on success return `TokenOut`; 401 on failure
   - `GET /me` — protected, returns current user

4. **`app/auth/deps.py`** — `get_current_user(db=Depends(get_db), token=Depends(oauth2_scheme)) -> User`. Raise 401 on missing/invalid/expired token. `oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")`.

5. **Wire into `app/main.py`**: `app.include_router(auth_router)`.

## Files to create (explicit)
- `app/auth/__init__.py`
- `app/auth/security.py`
- `app/auth/deps.py`
- `app/schemas/auth.py`
- `app/routers/auth.py`

## Success criteria
```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 &
sleep 2
EMAIL="test-$RANDOM@example.com"
curl -fs -X POST http://127.0.0.1:8000/auth/register -H 'content-type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"correct-horse-battery\"}" | grep -q '"id"' && echo "register: PASS"
TOKEN=$(curl -fs -X POST http://127.0.0.1:8000/auth/login -H 'content-type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"correct-horse-battery\"}" | python -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -fs http://127.0.0.1:8000/auth/me -H "Authorization: Bearer $TOKEN" | grep -q "\"$EMAIL\"" && echo "me: PASS"
curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/auth/me | grep -q '^401$' && echo "unauth: PASS"
pkill -f 'uvicorn app.main:app'
```
All three `PASS` lines must print.

## Git
```bash
git add -A && git commit -m "feat(03): JWT auth (register/login/me)"
```
