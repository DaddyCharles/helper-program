# 05 — Storage + options page

## Objective
Typed wrapper over `chrome.storage`, a settings schema with defaults, an options page UI to edit them, and a reset action. Sync-vs-local split chosen deliberately.

## Tech stack
- `chrome.storage.local` (not-synced, larger quota) for runtime state
- `chrome.storage.sync` for user preferences (small, cross-device)
- React options page reusing popup components

## Prerequisites
- 04-popup complete

## Tasks (do in order)

1. **Typed storage wrapper** — `src/lib/storage.ts`:
   ```ts
   export interface Prefs { badgeColor: string; incrementStep: number; enabled: boolean }
   export const DEFAULT_PREFS: Prefs = { badgeColor: '#4f46e5', incrementStep: 1, enabled: true };
   const AREA = chrome.storage.sync;
   export async function getPrefs(): Promise<Prefs> {
     const v = await AREA.get(DEFAULT_PREFS);
     return { ...DEFAULT_PREFS, ...v } as Prefs;
   }
   export async function setPrefs(patch: Partial<Prefs>): Promise<void> { await AREA.set(patch); }
   export async function resetPrefs(): Promise<void> { await AREA.clear(); await AREA.set(DEFAULT_PREFS); }
   ```

2. **Options page** — `src/options/index.html`, `main.tsx`, `App.tsx`. Register in manifest:
   ```ts
   options_ui: { page: 'src/options/index.html', open_in_tab: true }
   ```
   `App.tsx` loads prefs on mount, renders a form (`color`, `number`, `checkbox`), saves on blur/change with `setPrefs`, shows a toast on save.

3. **Service worker uses prefs** — read `incrementStep` in the `count-increment` handler; clamp `msg.by` to `prefs.incrementStep` when appropriate. Read `badgeColor` and apply via `chrome.action.setBadgeBackgroundColor`.

4. **Content script respects `enabled`** — if `prefs.enabled === false`, skip bootstrap. Listen for `chrome.storage.onChanged` on the `enabled` key and hide/show the shadow host accordingly.

5. **Migration strategy** — bump `manifest.version`, add a `onInstalled.reason === 'update'` branch that reads existing prefs, merges with new defaults, writes back. Keep a `SCHEMA_VERSION` constant in `storage.ts` for future migrations.

## Files to create (explicit)
- (Update) `src/lib/storage.ts`
- `src/options/index.html`, `main.tsx`, `App.tsx`
- (Update) `manifest.config.ts`, `service-worker.ts`, `content.ts`

## Success criteria
```bash
pnpm typecheck
pnpm build
# Options page registered
node -e "const m=require('./dist/manifest.json'); process.exit(m.options_ui?.page?0:1)" \
  && echo "options-entry: PASS" || echo "options-entry: FAIL"
test -f "dist/$(node -e "const m=require('./dist/manifest.json'); process.stdout.write(m.options_ui.page)")" \
  && echo "options-html: PASS" || echo "options-html: FAIL"
# Storage wrapper exported
grep -q "DEFAULT_PREFS" src/lib/storage.ts && echo "wrapper: PASS" || echo "wrapper: FAIL"
```
All three `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(05): prefs schema + options page"
```
