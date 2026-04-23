# 04 — Popup UI (React)

## Objective
A small React popup that reads state from the service worker, offers user actions (increment, reset), and links to the options page. Keep it fast, accessible, and under 400px wide.

## Tech stack
- React 18 + TypeScript (already scaffolded)
- Popup opens via `action.default_popup`
- No router (popup is a single view)

## Prerequisites
- 03-content complete

## Tasks (do in order)

1. **Popup shell** — `src/popup/index.html`:
   ```html
   <!doctype html>
   <html><head><meta charset="utf-8"><title>{PROJECT_NAME}</title>
   <style>:root{color-scheme:light dark} body{margin:0;min-width:280px;font:14px system-ui}</style>
   </head><body><div id="root"></div><script type="module" src="./main.tsx"></script></body></html>
   ```

2. **`popup/main.tsx`**:
   ```tsx
   import React from 'react';
   import { createRoot } from 'react-dom/client';
   import App from './App';
   createRoot(document.getElementById('root')!).render(<React.StrictMode><App /></React.StrictMode>);
   ```

3. **`popup/App.tsx`** — live-read count via messaging + `chrome.storage.onChanged`:
   ```tsx
   import { useEffect, useState } from 'react';
   import { send } from '@/lib/messaging';
   export default function App() {
     const [count, setCount] = useState<number | null>(null);
     const refresh = async () => {
       const r = await send({ kind: 'get-state' });
       if (r.ok && typeof r.count === 'number') setCount(r.count);
     };
     useEffect(() => { refresh(); const l = (c: Record<string, chrome.storage.StorageChange>) => c.count && refresh();
       chrome.storage.onChanged.addListener(l); return () => chrome.storage.onChanged.removeListener(l); }, []);
     const inc = async () => { await send({ kind: 'count-increment', by: 1 }); };
     return (
       <main style={{ padding: 12, display: 'grid', gap: 8 }}>
         <h1 style={{ margin: 0, fontSize: 16 }}>{PROJECT_NAME}</h1>
         <div>Count: <strong>{count ?? '…'}</strong></div>
         <button onClick={inc}>Increment</button>
       </main>
     );
   }
   ```

4. **Accessibility** — button is a real `<button>` (keyboard + screen-reader), heading hierarchy starts at `<h1>`, focus outline left at browser default. Set `<html lang="en">`.

5. **Error state** — if `send` returns `{ ok: false, error }`, render a red `<p role="alert">`. Service worker cold starts can fail the very first message; retry once transparently before surfacing an error.

## Files to create (explicit)
- `src/popup/index.html`, `src/popup/main.tsx`, `src/popup/App.tsx`

## Success criteria
```bash
pnpm typecheck
pnpm build
# Popup HTML bundled
node -e "const m=require('./dist/manifest.json'); const p=m.action?.default_popup; process.exit(p?0:1)" \
  && echo "popup-entry: PASS" || echo "popup-entry: FAIL"
test -f "dist/$(node -e "const m=require('./dist/manifest.json'); process.stdout.write(m.action.default_popup)")" \
  && echo "popup-html: PASS" || echo "popup-html: FAIL"
# No inline event handlers (MV3 CSP)
grep -RE "on[a-z]+=\"" dist/src/popup/ dist/popup/ 2>/dev/null && echo "inline-handlers: FAIL" || echo "inline-handlers: PASS"
```
All three `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(04): popup UI with live state + a11y"
```
