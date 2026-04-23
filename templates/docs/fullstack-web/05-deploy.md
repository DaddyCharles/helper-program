# 05 — Deploy: Fly.io (or Render) + managed Postgres

## Objective
Public deployment of both backend and frontend with a managed Postgres, HTTPS everywhere, environment secrets stored server-side, and a one-command deploy.

## Tech stack
- Fly.io (recommended for this template — both services + Postgres in one place), or Render as drop-in alternative
- Fly's built-in Let's Encrypt certs
- GitHub Actions for push-to-deploy (optional but recommended)

## Prerequisites
- 04-integration complete, CI is green
- `flyctl` installed (`curl -L https://fly.io/install.sh | sh`)
- Fly account + billing card on file

## Tasks (do in order)

1. **Provision Postgres**:
   ```bash
   fly postgres create --name {PROJECT_NAME}-db --region lhr --vm-size shared-cpu-1x --volume-size 1
   ```
   Capture the connection string it prints. NEVER commit it.

2. **Backend `fly.toml`** — in `backend/fly.toml`:
   ```toml
   app = "{PROJECT_NAME}-api"
   primary_region = "lhr"
   [build]
     dockerfile = "Dockerfile"
   [http_service]
     internal_port = 8000
     force_https = true
     auto_stop_machines = true
     auto_start_machines = true
     min_machines_running = 0
   [[vm]]
     size = "shared-cpu-1x"
     memory = "512mb"
   ```
   Launch + attach DB + set secrets:
   ```bash
   cd backend && fly launch --copy-config --no-deploy --name {PROJECT_NAME}-api
   fly postgres attach {PROJECT_NAME}-db --app {PROJECT_NAME}-api
   fly secrets set JWT_SECRET="$(openssl rand -hex 32)" --app {PROJECT_NAME}-api
   fly deploy --app {PROJECT_NAME}-api
   ```

3. **Run migrations** — add a release command in `fly.toml`:
   ```toml
   [deploy]
     release_command = "alembic upgrade head"
   ```
   Redeploy once this is in place so every deploy migrates forward.

4. **Frontend deploy** — Fly can host the built static site behind its proxy; simpler is to serve via a tiny nginx image:
   ```dockerfile
   # frontend/Dockerfile.prod
   FROM node:20-slim AS build
   WORKDIR /app
   COPY . .
   ARG VITE_API_BASE
   ENV VITE_API_BASE=${VITE_API_BASE}
   RUN corepack enable && pnpm install --frozen-lockfile && pnpm build
   FROM nginx:1.27-alpine
   COPY --from=build /app/dist /usr/share/nginx/html
   COPY nginx.conf /etc/nginx/conf.d/default.conf
   ```
   `frontend/fly.toml` uses `Dockerfile.prod`, sets `VITE_API_BASE=https://{PROJECT_NAME}-api.fly.dev` at build time. Launch + deploy separately.

5. **GH Actions deploy on main** — `.github/workflows/deploy.yml`:
   ```yaml
   on: { push: { branches: [main] } }
   jobs:
     deploy:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v4
         - uses: superfly/flyctl-actions/setup-flyctl@master
         - run: flyctl deploy --app {PROJECT_NAME}-api --remote-only
           working-directory: backend
           env: { FLY_API_TOKEN: ${{ secrets.FLY_API_TOKEN }} }
         - run: flyctl deploy --app {PROJECT_NAME}-web --remote-only --build-arg VITE_API_BASE=https://{PROJECT_NAME}-api.fly.dev
           working-directory: frontend
           env: { FLY_API_TOKEN: ${{ secrets.FLY_API_TOKEN }} }
   ```
   Generate token with `fly auth token`, store as `FLY_API_TOKEN` repo secret.

## Files to create (explicit)
- `backend/fly.toml`
- `frontend/fly.toml`, `frontend/Dockerfile.prod`, `frontend/nginx.conf`
- `.github/workflows/deploy.yml`
- `DEPLOY.md` (playbook: secrets rotation, rollback via `fly releases rollback`)

## Success criteria
```bash
# Fly config files parse
fly config validate --config backend/fly.toml && echo "be-fly: PASS" || echo "be-fly: FAIL"
fly config validate --config frontend/fly.toml && echo "fe-fly: PASS" || echo "fe-fly: FAIL"
# Deploy workflow is valid YAML
python3 -c "import yaml; yaml.safe_load(open('.github/workflows/deploy.yml'))" && echo "workflow: PASS" || echo "workflow: FAIL"
# After fly deploy, hit the live API
curl -fs "https://{PROJECT_NAME}-api.fly.dev/openapi.json" | head -c 50 | grep -q openapi && echo "live-api: PASS" || echo "live-api: FAIL"
# And the frontend
curl -fsI "https://{PROJECT_NAME}-web.fly.dev/" | grep -qE "HTTP/(2|1\.1) 200" && echo "live-web: PASS" || echo "live-web: FAIL"
```
All five `PASS` lines required. (The live checks assume you've run `fly deploy` at least once for each app.)

## Git
```bash
git add -A && git commit -m "feat(05): fly.io deploy for backend + frontend + CI deploy"
```
