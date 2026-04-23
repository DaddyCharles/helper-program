# 04 — Integration: E2E tests + CI

## Objective
A single `docker compose up` runs db + backend + frontend; Playwright runs a happy-path E2E against the live stack; GitHub Actions runs lint + typecheck + unit + E2E on every PR.

## Tech stack
- Playwright 1.x (chromium)
- GitHub Actions (`docker/setup-buildx-action`, service containers not required — use Compose)

## Prerequisites
- 03-frontend complete, both images build

## Tasks (do in order)

1. **Playwright setup** — `frontend/` or a new top-level `e2e/`:
   ```bash
   pnpm add -D -w @playwright/test
   pnpm exec playwright install --with-deps chromium
   ```
   `playwright.config.ts`:
   ```ts
   export default defineConfig({
     testDir: './e2e',
     use: { baseURL: 'http://localhost:5173' },
     webServer: {
       command: 'docker compose up --build',
       url: 'http://localhost:5173',
       reuseExistingServer: !process.env.CI,
       timeout: 120_000,
     },
   });
   ```

2. **First E2E** — `e2e/auth.spec.ts`:
   ```ts
   test('register → login → create item', async ({ page }) => {
     const email = `u${Date.now()}@e2e.local`;
     await page.goto('/register');
     await page.getByLabel('Email').fill(email);
     await page.getByLabel('Password').fill('password123');
     await page.getByRole('button', { name: /register/i }).click();
     await page.waitForURL(/items/);
     await page.getByPlaceholder('Item name').fill('Milk');
     await page.getByRole('button', { name: /add/i }).click();
     await expect(page.getByText('Milk')).toBeVisible();
   });
   ```

3. **CI workflow** — `.github/workflows/ci.yml`:
   ```yaml
   name: ci
   on: [push, pull_request]
   jobs:
     test:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v4
         - uses: actions/setup-node@v4
           with: { node-version: 20, cache: pnpm }
         - uses: pnpm/action-setup@v4
           with: { version: 9 }
         - run: pnpm install --frozen-lockfile
         - run: pnpm -r run lint
         - run: pnpm -r run typecheck
         - run: pnpm -r run test
         - run: pnpm exec playwright install --with-deps chromium
         - run: pnpm exec playwright test
         - if: failure()
           uses: actions/upload-artifact@v4
           with: { name: playwright-report, path: playwright-report/ }
   ```

4. **Backend pytest job** — add a second job running `docker compose up -d db` and `cd backend && pip install -e . && pytest -q`, so backend tests don't depend on the full frontend pipeline.

5. **Test data isolation** — E2E tests generate unique emails per run. Backend exposes nothing destructive in dev mode. Keep DB volumes in Compose but DROP between CI runs via `docker compose down -v`.

## Files to create (explicit)
- `playwright.config.ts`, `e2e/auth.spec.ts`
- `.github/workflows/ci.yml`
- (Update) root `package.json` scripts: `"e2e": "playwright test"`

## Success criteria
```bash
# Local E2E run (will spin up compose)
pnpm exec playwright install --with-deps chromium >/dev/null 2>&1
pnpm exec playwright test --reporter=line
# CI workflow valid YAML
python3 -c "import yaml; yaml.safe_load(open('.github/workflows/ci.yml'))" && echo "ci-yaml: PASS" || echo "ci-yaml: FAIL"
# Playwright report written
test -d playwright-report && echo "report: PASS" || echo "report: FAIL"
```
Playwright must exit 0; both `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(04): playwright E2E + GitHub Actions CI"
```
