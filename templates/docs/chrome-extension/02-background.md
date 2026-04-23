# 02 — Background service worker (MV3)

## Objective
A resilient MV3 service worker: runtime message handlers, install/update hooks, alarm-driven periodic work — with the MV3-appropriate patterns (no long-lived globals, idempotent bootstrap).

## Tech stack
- `chrome.runtime`, `chrome.alarms`, `chrome.action`
- Typed runtime messages via shared discriminated unions

## Prerequisites
- 01-scaffold complete, unpacked load works, console shows `sw boot`

## Tasks (do in order)

1. **Typed messages** — `src/lib/messaging.ts`:
   ```ts
   export type Msg =
     | { kind: 'ping' }
     | { kind: 'count-increment'; by: number }
     | { kind: 'get-state' };
   export type MsgResult =
     | { ok: true; pong?: true; count?: number }
     | { ok: false; error: string };
   export function send<T extends Msg>(m: T): Promise<MsgResult> {
     return chrome.runtime.sendMessage(m);
   }
   ```

2. **Install/update lifecycle** — in `service-worker.ts`:
   ```ts
   chrome.runtime.onInstalled.addListener(async ({ reason }) => {
     if (reason === 'install') await chrome.storage.local.set({ count: 0 });
     await chrome.alarms.create('tick', { periodInMinutes: 1 });
   });
   ```

3. **Message router** — register `chrome.runtime.onMessage` returning `true` for async responses:
   ```ts
   chrome.runtime.onMessage.addListener((msg: Msg, _sender, sendResponse) => {
     (async () => {
       try {
         if (msg.kind === 'ping') sendResponse({ ok: true, pong: true });
         else if (msg.kind === 'get-state') {
           const { count = 0 } = await chrome.storage.local.get('count');
           sendResponse({ ok: true, count });
         } else if (msg.kind === 'count-increment') {
           const { count = 0 } = await chrome.storage.local.get('count');
           const next = count + msg.by;
           await chrome.storage.local.set({ count: next });
           sendResponse({ ok: true, count: next });
         }
       } catch (e) { sendResponse({ ok: false, error: String(e) }); }
     })();
     return true;
   });
   ```

4. **Alarm handler** — bump a timestamp on each tick so you can prove the worker isn't dead. Keep work under a few hundred ms — service workers get killed after ~30s of idle.

5. **Action badge** — on storage change for `count`, update `chrome.action.setBadgeText({ text: String(count) })`. Wire via `chrome.storage.onChanged.addListener`.

## Files to create (explicit)
- (Update) `src/background/service-worker.ts`
- (Update) `src/lib/messaging.ts`

## Success criteria
```bash
pnpm typecheck
pnpm build
# Service worker is a module + entry exists in dist
test -f "dist/$(node -e "const m=require('./dist/manifest.json'); process.stdout.write(m.background.service_worker)")" \
  && echo "sw-bundle: PASS" || echo "sw-bundle: FAIL"
# Permissions still minimal (storage + alarms only — not <all_urls> etc)
node -e "const m=require('./dist/manifest.json'); const p=m.permissions||[]; process.exit(p.includes('storage')?0:1)" \
  && echo "perms: PASS" || echo "perms: FAIL"
```
Manual verification: reload unpacked extension, open DevTools on the service worker from `chrome://extensions`, run in console:
```js
chrome.runtime.sendMessage({ kind: 'ping' }, console.log)  // expect { ok: true, pong: true }
```

## Git
```bash
git add -A && git commit -m "feat(02): typed runtime messages + alarms + badge"
```
