# 03 — Frontend: React + typed API client

## Objective
A React + Vite app under `frontend/` that consumes the backend via a typed client generated from the backend's OpenAPI schema. Auth flow (login, stored token, logout) wired end-to-end.

## Tech stack
- React 18, TypeScript 5, Vite 5
- `@tanstack/react-query` v5
- `openapi-typescript` (generates `packages/shared-types`)
- Zustand for auth

## Prerequisites
- 02-backend complete, `curl /openapi.json` returns a valid schema

## Tasks (do in order)

1. **Scaffold** (inside `frontend/`):
   ```bash
   cd frontend && pnpm create vite@latest . --template react-ts && pnpm install
   pnpm add @tanstack/react-query zustand
   pnpm add -D openapi-typescript
   ```
   Mirror the strict `tsconfig.json` from the React+TS template (`noUncheckedIndexedAccess`, etc.).

2. **Shared types generation** — `packages/shared-types/package.json`:
   ```json
   {
     "name": "shared-types",
     "scripts": {
       "gen": "openapi-typescript http://localhost:8000/openapi.json -o src/api.d.ts",
       "typecheck": "tsc --noEmit"
     }
   }
   ```
   Frontend imports `import type { paths } from 'shared-types/src/api.d'`. Add `shared-types: workspace:*` to `frontend/package.json` dependencies.

3. **Typed fetch wrapper** — `frontend/src/lib/api.ts`:
   ```ts
   import type { paths } from 'shared-types/src/api.d';
   type LoginBody = paths['/api/v1/auth/login']['post']['requestBody']['content']['application/json'];
   type LoginResp = paths['/api/v1/auth/login']['post']['responses']['200']['content']['application/json'];
   // ... similar for items
   ```
   `api<T>(path, init)` injects `Authorization: Bearer {token}` from `useAuthStore.getState().token`, throws `ApiError` on non-2xx, auto-logouts on 401.

4. **Auth UI** — `src/features/auth/`:
   - `LoginPage.tsx` with email/password form, calls `POST /api/v1/auth/login`, stores token via `useAuthStore.setAuth`, navigates to `/items`.
   - `RegisterPage.tsx` similar.
   - `RequireAuth` wrapper component that redirects unauthenticated users to `/login`.

5. **Items page** — `src/features/items/ItemsPage.tsx` uses React Query hooks: `useItems()`, `useCreateItem()`, `useDeleteItem()`. Each hook reads/writes through the typed client. Mutations invalidate `['items']`. Update `frontend/Dockerfile` to real Vite dev server: `FROM node:20-slim`, `COPY`, `RUN pnpm install --frozen-lockfile`, `CMD ["pnpm", "dev", "--host", "0.0.0.0"]`.

## Files to create (explicit)
- `frontend/src/lib/api.ts`, `src/store/authStore.ts`
- `frontend/src/routes/router.tsx` with `/login`, `/register`, `/items`
- `frontend/src/features/auth/LoginPage.tsx`, `RegisterPage.tsx`, `RequireAuth.tsx`
- `frontend/src/features/items/ItemsPage.tsx`, `queries.ts`, `api.ts`
- `packages/shared-types/src/api.d.ts` (generated)
- (Update) `frontend/Dockerfile`

## Success criteria
```bash
# Backend running to generate types against
docker compose up -d db backend
sleep 5
pnpm --filter shared-types run gen
test -s packages/shared-types/src/api.d.ts && echo "types-gen: PASS" || echo "types-gen: FAIL"
pnpm --filter {PROJECT_NAME}-frontend... 2>/dev/null || true
pnpm -r run typecheck
pnpm --filter frontend run build || (cd frontend && pnpm build)
test -d frontend/dist && test -f frontend/dist/index.html && echo "fe-build: PASS" || echo "fe-build: FAIL"
docker compose down
```
Both `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(03): frontend + openapi-typed client + auth flow"
```
