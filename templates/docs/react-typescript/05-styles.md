# 05 — Styles: Tailwind, theme tokens, responsive

## Objective
Tailwind CSS fully wired, design tokens in `:root`, dark-mode via `class` strategy driven by `uiStore.theme`, and a responsive breakpoint audit of the Layout.

## Tech stack
- Tailwind CSS 3.4+ (`darkMode: 'class'`)
- PostCSS + autoprefixer
- CSS custom properties for brand tokens

## Prerequisites
- 04-api complete
- `uiStore.theme` already exists

## Tasks (do in order)

1. **Install**:
   ```bash
   pnpm add -D tailwindcss postcss autoprefixer
   pnpm exec tailwindcss init -p
   ```

2. **`tailwind.config.ts`** — set `content: ['./index.html', './src/**/*.{ts,tsx}']`, `darkMode: 'class'`, extend `colors` to reference CSS vars:
   ```ts
   theme: {
     extend: {
       colors: {
         bg: 'rgb(var(--bg) / <alpha-value>)',
         fg: 'rgb(var(--fg) / <alpha-value>)',
         accent: 'rgb(var(--accent) / <alpha-value>)',
         muted: 'rgb(var(--muted) / <alpha-value>)',
       },
     },
   }
   ```

3. **`src/styles/globals.css`** — declare tokens (light as default, dark overrides under `.dark`), then Tailwind directives:
   ```css
   :root { --bg: 255 255 255; --fg: 17 24 39; --accent: 79 70 229; --muted: 107 114 128; }
   .dark { --bg: 17 24 39; --fg: 243 244 246; --accent: 129 140 248; --muted: 156 163 175; }
   @tailwind base; @tailwind components; @tailwind utilities;
   html, body { @apply bg-bg text-fg min-h-screen; }
   ```
   Import from `src/main.tsx`: `import './styles/globals.css'`.

4. **Theme sync** — in `Layout.tsx` (or a top-level `<ThemeSync />` component), `useEffect` that toggles `document.documentElement.classList` based on `useUIStore((s) => s.theme)`. Add a theme-toggle `<Button>` in the header wired to `toggleTheme`.

5. **Responsive audit** — header collapses to a hamburger on `<md` (use `sm:hidden` + `md:flex` patterns). Buttons and Inputs get consistent padding via utility combos, NOT inline styles. No hard-coded hex colors anywhere in `src/` — only token classes.

## Files to create (explicit)
- `tailwind.config.ts`, `postcss.config.js` (from init — then edited)
- `src/styles/globals.css`
- (Update) `src/main.tsx`, `src/components/Layout.tsx`, `src/components/ui/Button.tsx` (ensure variants use tokens)

## Success criteria
```bash
pnpm typecheck
pnpm lint
pnpm build
# No inline hex colors in components
grep -rnE "#[0-9a-fA-F]{3,6}" src/ | grep -v styles/ && echo "hex-colors: FAIL" || echo "hex-colors: PASS"
# Tailwind directives resolved (no @tailwind in built CSS)
test -d dist && ! grep -rn "@tailwind" dist/ && echo "tailwind: PASS" || echo "tailwind: FAIL"
```
Both `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(05): tailwind + tokens + dark mode"
```
