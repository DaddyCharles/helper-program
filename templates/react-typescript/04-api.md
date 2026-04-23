# 04 — API client + React Query + error handling

## Objective
Centralised typed HTTP client, React Query for all server state, retry + 401 handling built in.

## Tech stack
- `@tanstack/react-query` v5
- Plain `fetch` wrapped in a typed helper (no axios — keeps bundle smaller)

## Prerequisites
- 03-state complete — `authStore.getState().token` is how we inject auth headers

## Tasks (do in order)

1. **Install**: `pnpm add @tanstack/react-query @tanstack/react-query-devtools`.

2. **`src/lib/api.ts`** — typed fetch wrapper:
   ```ts
   export class ApiError extends Error {
     constructor(public status: number, public code: string, message: string) { super(message); }
   }
   export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
     const token = useAuthStore.getState().token;
     const resp = await fetch(`${import.meta.env.VITE_API_BASE}${path}`, {
       ...init,
       headers: {
         'content-type': 'application/json',
         ...(token ? { Authorization: `Bearer ${token}` } : {}),
         ...(init.headers ?? {}),
       },
     });
     if (resp.status === 401) { useAuthStore.getState().logout(); throw new ApiError(401, 'unauthorized', 'session expired'); }
     if (!resp.ok) { const body = await resp.json().catch(() => ({})); throw new ApiError(resp.status, body.error ?? 'error', body.message ?? resp.statusText); }
     if (resp.status === 204) return undefined as T;
     return resp.json() as Promise<T>;
   }
   ```

3. **`src/main.tsx`** — wrap app in `<QueryClientProvider>` with a shared client (retry: 1 for queries, 0 for mutations; `refetchOnWindowFocus: false` for dev sanity).

4. **Feature module** — `src/features/items/`:
   - `types.ts` — `Item`, `ItemCreate`
   - `api.ts` — `listItems()`, `getItem(id)`, `createItem(input)`, `updateItem(id, input)`, `deleteItem(id)` — all use the `api<T>()` helper
   - `queries.ts` — hooks `useItems()`, `useItem(id)`, `useCreateItem()`, `useUpdateItem()`, `useDeleteItem()` using `useQuery`/`useMutation`. Mutations invalidate `['items']` on success.

5. **`.env.example`** — `VITE_API_BASE=http://localhost:8000`. Copy to `.env.local`.

## Files to create (explicit)
- `src/lib/api.ts`
- `src/features/items/types.ts`, `api.ts`, `queries.ts`, `index.ts`
- (Update) `src/main.tsx` for QueryClientProvider
- `.env.example`, `.env.local`

## Success criteria
```bash
pnpm typecheck
pnpm lint
pnpm build
grep -rn ": any" src/ && echo "any-usage: FAIL" || echo "any-usage: PASS"
# Verify env plumbing
node -e "process.env.VITE_API_BASE='x'; require('fs').existsSync('.env.example') && console.log('env.example: PASS')"
```
All `PASS` lines required; no `any` matches.

## Git
```bash
git add -A && git commit -m "feat(04): typed fetch + react-query items feature"
```
