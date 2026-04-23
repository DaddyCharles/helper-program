# 03 — Content script: DOM access + messaging

## Objective
A content script that runs on pages, safely reads/annotates the DOM, and talks to the service worker via typed messages. No global pollution, no memory leaks on SPA navigation.

## Tech stack
- Content script module (CRXJS wires the bundle)
- `MutationObserver` for SPA-aware re-runs
- Shadow DOM for injected UI isolation

## Prerequisites
- 02-background complete, `ping` roundtrip works

## Tasks (do in order)

1. **Entry with SPA guards** — `src/content/content.ts`:
   ```ts
   import { send } from '@/lib/messaging';
   const MARK = '__{PROJECT_NAME}_marked__';
   declare global { interface Window { [MARK]?: boolean } }
   if (!window[MARK]) {
     window[MARK] = true;
     bootstrap();
   }
   ```
   The guard prevents double-binding when pages re-inject the script.

2. **Shadow-DOM UI** — a small floating badge that shows the global count:
   ```ts
   async function bootstrap() {
     const host = document.createElement('div');
     host.style.cssText = 'position:fixed;bottom:12px;right:12px;z-index:2147483647';
     const root = host.attachShadow({ mode: 'open' });
     root.innerHTML = `<style>.b{all:initial;font:12px/1.2 system-ui;background:#111;color:#fff;padding:6px 10px;border-radius:999px}</style><div class="b">{PROJECT_NAME}: 0</div>`;
     document.documentElement.appendChild(host);
     const bubble = root.querySelector('.b')!;
     const refresh = async () => {
       const r = await send({ kind: 'get-state' });
       if (r.ok && typeof r.count === 'number') bubble.textContent = `{PROJECT_NAME}: ${r.count}`;
     };
     await refresh();
     chrome.storage.onChanged.addListener((changes) => { if (changes.count) refresh(); });
   }
   ```

3. **SPA navigation handling** — listen for `history.pushState` via a `MutationObserver` on `<title>` or use `chrome.webNavigation` from the service worker (optional). At minimum, add a `pagehide` listener that removes the shadow host to avoid leaks on bfcache.

4. **CSP-safe** — NEVER use inline scripts or `eval`; CSP blocks them. All JS goes through the bundled content script. Styles live inside shadow DOM, so page CSS can't affect the badge.

5. **Matches narrowing** — in `manifest.config.ts`, tighten `matches` from `<all_urls>` to the realistic target (e.g. `['https://*/*']`) unless truly universal. Document why in README.

## Files to create (explicit)
- (Update) `src/content/content.ts`
- (Update) `manifest.config.ts` (matches)

## Success criteria
```bash
pnpm typecheck
pnpm build
# Content script bundle exists
node -e "const m=require('./dist/manifest.json'); const f=(m.content_scripts||[])[0]?.js?.[0]; process.exit(f?0:1)" \
  && echo "content-entry: PASS" || echo "content-entry: FAIL"
# No inline eval in bundle
grep -RE "eval\(|new Function\(" dist/ && echo "csp: FAIL" || echo "csp: PASS"
```
Manual: reload extension, open any https page, confirm the `{PROJECT_NAME}: N` badge appears bottom-right; click popup increment, badge updates live.

## Git
```bash
git add -A && git commit -m "feat(03): content script with shadow DOM + SPA guards"
```
