# 06 — Package + publish to Chrome Web Store

## Objective
Produce a clean, signed `.zip` suitable for Chrome Web Store upload, with a privacy policy, icons at all required sizes, and a repeatable release command.

## Tech stack
- CWS (Chrome Web Store) developer dashboard
- `zip` / `tar` for packaging
- Optional: `chrome-webstore-upload-cli` for automation

## Prerequisites
- 05-storage complete
- Chrome Web Store developer account ($5 one-time fee), verified

## Tasks (do in order)

1. **Icons** — generate at 16, 32, 48, 128 px (PNG, square). Put in `public/icons/` and reference in manifest:
   ```ts
   icons: { '16': 'icons/16.png', '32': 'icons/32.png', '48': 'icons/48.png', '128': 'icons/128.png' },
   action: { ..., default_icon: { '16': 'icons/16.png', '32': 'icons/32.png', '48': 'icons/48.png' } }
   ```

2. **Privacy + store listing assets**:
   - `PRIVACY.md` — what the extension collects (ideally: nothing). Host it as a GitHub raw URL or GitHub Pages and put the URL in the CWS listing.
   - Screenshots (1280×800 or 640×400) for the store — at least one.
   - Promo tile 440×280 (optional but recommended).

3. **Version + build**:
   ```bash
   # bump manifest.version in manifest.config.ts
   pnpm build
   # Package ONLY the built dist — NOT source
   (cd dist && zip -r "../{PROJECT_NAME}-$(node -e "console.log(require('./manifest.json').version)").zip" .)
   ```

4. **Release script** — add to `package.json`:
   ```json
   "scripts": {
     "release": "pnpm build && node scripts/package.mjs"
   }
   ```
   `scripts/package.mjs` reads version from `dist/manifest.json`, writes `releases/{PROJECT_NAME}-<version>.zip`, and fails if `dist/` has uncompiled `.ts`.

5. **Upload** — first release: drag the zip into the CWS dashboard, fill listing (description, category, screenshots, privacy URL), submit for review. Subsequent releases: either reupload zip manually, or wire a GitHub Action using `chrome-webstore-upload-cli` + CWS refresh token (stored as a repo secret, NEVER committed).

## Files to create (explicit)
- `public/icons/16.png`, `32.png`, `48.png`, `128.png`
- `PRIVACY.md`
- `scripts/package.mjs`
- (Update) `manifest.config.ts` (icons + version)
- (Update) `package.json` (`release` script)

## Success criteria
```bash
pnpm typecheck
pnpm build
# All icons exist in dist
for s in 16 32 48 128; do
  test -f "dist/icons/$s.png" || { echo "icon-$s: FAIL"; exit 1; }
done
echo "icons: PASS"
# Privacy file present
test -f PRIVACY.md && echo "privacy: PASS" || echo "privacy: FAIL"
# Packager produces a zip
pnpm release >/dev/null 2>&1
ls releases/{PROJECT_NAME}-*.zip >/dev/null 2>&1 && echo "zip: PASS" || echo "zip: FAIL"
```
All three `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(06): icons, privacy, release packager"
git tag "v$(node -e "console.log(require('./dist/manifest.json').version)")"
```
