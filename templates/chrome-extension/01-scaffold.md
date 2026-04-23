# 01 — Scaffold: {PROJECT_NAME} (MV3)

## Objective
Bootstrap a Manifest V3 Chrome extension with TypeScript, Vite + CRXJS for HMR, and a production build that loads unpacked without warnings.

## Tech stack
- Chrome Manifest V3
- Vite 5 + `@crxjs/vite-plugin` 2.x
- TypeScript 5 (`strict: true`)
- pnpm

## Prerequisites
- Node 20+, pnpm 9+
- Chrome (Canary or Stable) with Developer Mode enabled at `chrome://extensions`

## Tasks (do in order)

1. **Create project**:
   ```bash
   pnpm create vite@latest . --template react-ts
   pnpm add -D @crxjs/vite-plugin@^2 @types/chrome
   pnpm install
   ```

2. **`manifest.config.ts`** — the CRXJS-flavored manifest (TS, not `manifest.json`):
   ```ts
   import { defineManifest } from '@crxjs/vite-plugin';
   export default defineManifest({
     manifest_version: 3,
     name: '{PROJECT_NAME}',
     version: '0.1.0',
     description: '{PROJECT_NAME} extension',
     action: { default_popup: 'src/popup/index.html', default_title: '{PROJECT_NAME}' },
     background: { service_worker: 'src/background/service-worker.ts', type: 'module' },
     content_scripts: [{ js: ['src/content/content.ts'], matches: ['<all_urls>'], run_at: 'document_idle' }],
     permissions: ['storage', 'activeTab'],
     host_permissions: [],
   });
   ```

3. **`vite.config.ts`** — register CRXJS:
   ```ts
   import { defineConfig } from 'vite';
   import react from '@vitejs/plugin-react';
   import { crx } from '@crxjs/vite-plugin';
   import manifest from './manifest.config';
   export default defineConfig({ plugins: [react(), crx({ manifest })] });
   ```

4. **Folder layout** — under `src/`:
   ```
   src/
     background/service-worker.ts     # empty handler stubs for 02
     content/content.ts               # empty log line for 03
     popup/index.html, popup/main.tsx, popup/App.tsx
     lib/messaging.ts                 # shared types for runtime messages
     lib/storage.ts                   # shared chrome.storage wrapper
   ```
   `service-worker.ts`: `console.log('[{PROJECT_NAME}] sw boot');`
   `content.ts`: `console.log('[{PROJECT_NAME}] content boot');`
   Popup `App.tsx`: `<h1>{PROJECT_NAME}</h1>` placeholder.

5. **Build + load unpacked**:
   ```bash
   pnpm build
   ```
   Verify `dist/manifest.json` exists, points to bundled paths. Document the unpacked load flow in README: `chrome://extensions` → Developer mode → Load unpacked → select `dist/`.

## Files to create (explicit)
- `manifest.config.ts`, `vite.config.ts`, `tsconfig.json` (scaffolded), `package.json`
- `src/background/service-worker.ts`
- `src/content/content.ts`
- `src/popup/index.html`, `main.tsx`, `App.tsx`
- `src/lib/messaging.ts`, `src/lib/storage.ts`
- `.gitignore` (node_modules, dist, .DS_Store)
- `README.md` (load-unpacked instructions)

## Success criteria
```bash
pnpm typecheck
pnpm build
# Manifest built and points to a service worker
test -f dist/manifest.json && echo "manifest: PASS" || echo "manifest: FAIL"
node -e "const m=require('./dist/manifest.json'); process.exit(m.manifest_version===3 && m.background && m.background.service_worker ? 0 : 1)" && echo "mv3: PASS" || echo "mv3: FAIL"
# No warnings about unused permissions
node -e "const m=require('./dist/manifest.json'); process.exit(Array.isArray(m.permissions)?0:1)" && echo "perms: PASS" || echo "perms: FAIL"
```
All three `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(01): MV3 scaffold (vite + crxjs + TS)"
```
