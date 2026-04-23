# 03 — State management (Zustand)

## Objective
Pick ONE state strategy — Zustand — and implement an auth store and a UI store that demonstrate the pattern. Never use `any`, never mutate state outside the store.

## Tech stack
- Zustand 4+ (selector-based subscribe)
- `zustand/middleware`: `persist` (localStorage) + `devtools`
- React Context only for things that are truly context-shaped (current theme) — NOT for data

## Prerequisites
- 02-components complete

## Tasks (do in order)

1. **Install**: `pnpm add zustand`.

2. **`src/store/authStore.ts`** — shape:
   ```ts
   interface AuthState {
     token: string | null;
     user: { id: number; email: string } | null;
     setAuth: (token: string, user: AuthState['user']) => void;
     logout: () => void;
   }
   ```
   Use `create<AuthState>()(devtools(persist(...), { name: 'auth' }))`. Persist key: `{PROJECT_NAME}-auth`.

3. **`src/store/uiStore.ts`** — theme toggle + sidebar open state:
   ```ts
   interface UIState {
     theme: 'light' | 'dark';
     sidebarOpen: boolean;
     toggleTheme: () => void;
     setSidebarOpen: (v: boolean) => void;
   }
   ```

4. **Use selectors, not whole-store subscriptions** — show the correct pattern in at least one component:
   ```ts
   const token = useAuthStore((s) => s.token);
   const logout = useAuthStore((s) => s.logout);
   ```
   Add an `<AuthWidget />` in the layout header: shows `<Button>Login</Button>` when logged out, or `<span>{user.email}</span>` + `<Button onClick={logout}>Logout</Button>` when logged in.

5. **Type-check strictness** — ZERO `any`. Run `grep -rn ": any" src/` and fix every hit (use `unknown`, proper types, or `never`).

## Files to create (explicit)
- `src/store/authStore.ts`
- `src/store/uiStore.ts`
- `src/components/AuthWidget.tsx`
- (Update) `src/components/Layout.tsx` to render `<AuthWidget />`

## Success criteria
```bash
pnpm typecheck
pnpm lint
grep -rn ": any" src/ && echo "any-usage: FAIL" || echo "any-usage: PASS"
pnpm build
```
All three must exit 0; grep must print NO matches (so the `FAIL` branch never fires).

## Git
```bash
git add -A && git commit -m "feat(03): zustand auth + ui stores, no-any enforcement"
```
