# 01 — Scaffold: {PROJECT_NAME}

## Objective
Stand up a strict-mode React 18 + TypeScript SPA on Vite with a clean folder structure and Ruff-like linting, ready for routing, state, API, and tests to layer on top.

## Tech stack
- Vite 5 + React 18 + TypeScript 5 (`strict: true`)
- pnpm (or npm — pick one and be consistent)
- ESLint + Prettier (config via `eslint.config.js` flat config)

## Prerequisites
- Node 20+ (`node --version`)
- pnpm 9+ (`corepack enable && corepack prepare pnpm@latest --activate`)

## Tasks (do in order)

1. **Scaffold** with Vite:
   ```bash
   pnpm create vite@latest . --template react-ts
   pnpm install
   ```
   If the dir isn't empty, run in a temp dir and copy files over — NEVER pass `--force` into a user's work.

2. **Strengthen `tsconfig.json`**: ensure `"strict": true`, `"noUnusedLocals": true`, `"noUnusedParameters": true`, `"noFallthroughCasesInSwitch": true`, `"noUncheckedIndexedAccess": true`. Add path alias `"@/*": ["./src/*"]` and mirror in `vite.config.ts` via `resolve.alias`.

3. **Folder structure** — create:
   ```
   src/
     App.tsx
     main.tsx
     routes/          # route components (02-components)
     components/      # reusable UI (02-components)
     features/        # feature-scoped modules
     lib/             # api clients, utils
     store/           # Zustand stores (03-state)
     styles/          # globals.css, tokens
     types/           # shared types
   ```
   Keep `main.tsx` and `App.tsx`; replace App body with a minimal `<h1>{PROJECT_NAME}</h1>` placeholder.

4. **Lint + format** — install and configure:
   ```bash
   pnpm add -D eslint @typescript-eslint/parser @typescript-eslint/eslint-plugin \
     eslint-plugin-react eslint-plugin-react-hooks prettier eslint-config-prettier
   ```
   Write `eslint.config.js` (flat config) with TS + React hooks rules + Prettier compatibility. Write `.prettierrc` (`{"semi": true, "singleQuote": true, "trailingComma": "all"}`). Add scripts: `"lint": "eslint ."`, `"format": "prettier --write ."`.

5. **Verify check** — `pnpm tsc --noEmit` must succeed. Add a top-level `scripts.typecheck`.

## Files to create (explicit)
- `package.json` (scaffolded, then edited for scripts/deps)
- `tsconfig.json`, `tsconfig.node.json`, `vite.config.ts`
- `src/main.tsx`, `src/App.tsx`
- `src/routes/`, `src/components/`, `src/features/`, `src/lib/`, `src/store/`, `src/styles/`, `src/types/` (placeholder `.gitkeep` files)
- `eslint.config.js`, `.prettierrc`, `.prettierignore`
- `.gitignore` (node_modules, dist, .env, .env.local)
- `README.md`

## Success criteria
```bash
pnpm install
pnpm typecheck
pnpm lint
pnpm build
# Serve the build briefly to prove it's valid
pnpm exec vite preview --host 127.0.0.1 --port 4173 &
sleep 3
curl -fs http://127.0.0.1:4173/ | grep -iq '<div id="root"></div>' && echo PASS || echo FAIL
pkill -f 'vite preview'
```
`typecheck`, `lint`, and `build` must all exit 0, plus `PASS` on the final line.

## Git
```bash
git add -A && git commit -m "feat(01): vite + react-ts scaffold with strict tsconfig"
```
