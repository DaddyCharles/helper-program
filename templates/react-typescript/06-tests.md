# 06 — Tests: Vitest + React Testing Library

## Objective
Fast, deterministic component + hook tests with Vitest, React Testing Library, jsdom, and `@testing-library/jest-dom`. Coverage threshold enforced on a core slice.

## Tech stack
- Vitest 1.x + `@vitest/coverage-v8`
- `@testing-library/react`, `@testing-library/user-event`, `@testing-library/jest-dom`
- `jsdom` environment
- MSW (Mock Service Worker) for API mocking — node adapter

## Prerequisites
- 05-styles complete
- `src/features/items/` exists with queries

## Tasks (do in order)

1. **Install**:
   ```bash
   pnpm add -D vitest @vitest/coverage-v8 jsdom \
     @testing-library/react @testing-library/user-event @testing-library/jest-dom \
     msw
   ```

2. **`vitest.config.ts`** — environment `jsdom`, `setupFiles: ['./src/test/setup.ts']`, coverage thresholds `{ lines: 70, functions: 70, branches: 60, statements: 70 }` for `src/features/**` and `src/components/ui/**`. Reuse vite aliases.

3. **`src/test/setup.ts`**:
   ```ts
   import '@testing-library/jest-dom/vitest';
   import { afterEach, beforeAll, afterAll } from 'vitest';
   import { cleanup } from '@testing-library/react';
   import { server } from './msw-server';
   beforeAll(() => server.listen({ onUnhandledRequest: 'error' }));
   afterEach(() => { cleanup(); server.resetHandlers(); });
   afterAll(() => server.close());
   ```
   Plus `src/test/msw-server.ts` defining `http.get(\`${VITE_API_BASE}/items\`, …)` handlers.

4. **Write tests**:
   - `src/components/ui/Button.test.tsx` — renders variants, fires `onClick`, `aria-disabled` when `disabled`.
   - `src/features/items/queries.test.tsx` — mount `useItems()` under a fresh `QueryClientProvider`, MSW returns 2 items, assert `data.length === 2`, then `useCreateItem` mutation invalidates and refetches.
   - `src/store/authStore.test.ts` — pure: `setAuth` → token set, `logout` → null.

5. **Scripts** — add `"test": "vitest run"`, `"test:watch": "vitest"`, `"coverage": "vitest run --coverage"`.

## Files to create (explicit)
- `vitest.config.ts`
- `src/test/setup.ts`, `src/test/msw-server.ts`
- `src/components/ui/Button.test.tsx`
- `src/features/items/queries.test.tsx`
- `src/store/authStore.test.ts`
- (Update) `package.json` scripts

## Success criteria
```bash
pnpm typecheck
pnpm lint
pnpm test
pnpm coverage
# Verify coverage ran and produced a summary
test -f coverage/coverage-summary.json && echo "coverage: PASS" || echo "coverage: FAIL"
```
All commands must exit 0 and `coverage: PASS` printed.

## Git
```bash
git add -A && git commit -m "feat(06): vitest + RTL + MSW with coverage gate"
```
