# 02 — Core components, routing, layout

## Objective
Ship a working router with a shared layout (header + main + optional sidebar), a handful of reusable UI primitives, and at least two routes.

## Tech stack
- react-router-dom v6
- Functional components + hooks only (NO class components)
- No `any` — type every prop and every event handler

## Prerequisites
- 01-scaffold complete, `pnpm typecheck` clean

## Tasks (do in order)

1. **Install routing**: `pnpm add react-router-dom`.

2. **`src/routes/router.tsx`** — declare router with `createBrowserRouter`:
   - `/` → `<Home />`
   - `/about` → `<About />`
   - `*` → `<NotFound />`
   All three nested under a root `<Layout />` route.

3. **`src/components/Layout.tsx`** — header (app name + nav links via `<NavLink>`), `<main>` with `<Outlet />`, footer. Type props as `Record<string, never>` or omit props; export default.

4. **UI primitives** — create typed, accessible versions:
   - `src/components/ui/Button.tsx` — variants `primary` | `ghost` | `danger`; `size` `sm` | `md` | `lg`. Forwards ref, merges `className`. Full `ButtonHTMLAttributes<HTMLButtonElement>` typing.
   - `src/components/ui/Card.tsx` — composition (`Card`, `CardHeader`, `CardBody`, `CardFooter`).
   - `src/components/ui/Input.tsx` — forwardRef, typed `InputHTMLAttributes<HTMLInputElement>`, `label` + `error` props.

5. **Wire into `App.tsx`** — `<RouterProvider router={router} />`. Replace the placeholder `<h1>`.

## Files to create (explicit)
- `src/routes/router.tsx`
- `src/routes/Home.tsx`, `src/routes/About.tsx`, `src/routes/NotFound.tsx`
- `src/components/Layout.tsx`
- `src/components/ui/Button.tsx`, `Card.tsx`, `Input.tsx`
- `src/components/ui/index.ts` (barrel export)
- (Update) `src/App.tsx`

## Success criteria
```bash
pnpm typecheck
pnpm lint
pnpm build
pnpm exec vite preview --host 127.0.0.1 --port 4173 &
sleep 3
# Home route must render the header nav links
curl -fs http://127.0.0.1:4173/ | grep -q "<div id=\"root\"></div>" && echo "index: PASS"
# Assets must be requestable (dist built)
test -d dist && test -f dist/index.html && echo "build: PASS" || echo "build: FAIL"
pkill -f 'vite preview'
```
Both `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(02): react-router + layout + UI primitives"
```
