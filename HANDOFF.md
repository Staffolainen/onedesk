# Handoff — 2026-08-05

Picking up tomorrow. Prod is live and healthy on today's work; the CI/CD pipeline is
committed but **not armed**. Nothing is half-finished in the code — the open items are
all configuration and a known-broken smoke test.

## Where things stand

**Production is running today's code.** Image `onedesk:43740ca`
(digest `sha256:91938573444b1022630c8bdb76a7f8175d1192ad990c6fa5a631d59b3d959726`),
built from the local tree and deployed manually at ~17:30 UTC. Verified working.

**Tests:** 70 passing (`python3 -m pytest -q`). No venv in the repo — system
`python3` (3.11 via /Library/Frameworks) has the deps installed.

## Git state

| | |
|---|---|
| Current branch | `ci/cd-pipeline`, pushed to origin |
| `origin/main` | `4c7c6d1` — **does not have today's work** |
| Ahead of main | `5e89fdc` (feat: CI/CD + EU-services VAT), `43740ca` (chore: dockerignore) |

Prod is running code that is not on `main`. Merging is item 2 below.

## What shipped in `5e89fdc`

Two bodies of work, one commit (your call at the time):

- **`bookkeeping.py`** — new module owning supplier-invoice voucher rows, so the live
  Fortnox client and the dry-run preview build from one source and can't drift.
- **Omvänd skattskyldighet, tjänster från annat EU-land** — third VAT treatment:
  cost to 4535/4536, self-assessed VAT to 2614/2624 and 2645. Cost accounts carry the
  VAT report codes that fill boxes 21/30/31/48. Service/repair splits out at 12%.
  New columns `vat_treatment` + `service_amount_excl_vat`, migration backfills existing
  rows as domestic. Review form's checkbox became a three-way dropdown; the legacy
  checkbox post is still accepted.
- **CI/CD workflows** — `ci.yml` (PR: tests + build), `deploy.yml` (push to main:
  test → build once in ACR → staging → manual approval → promote same image to prod).

## Open items

### 1. Rotate two secrets (do this first)

Two `az` commands printed secrets into yesterday's terminal scrollback:

- the `onedeskstorage` Azure Files **access key** (`az webapp config storage-account list`)
- the Easy Auth **AAD client secret** (`az webapp auth show`)

Nothing was written to a file. Rotate if that scrollback or transcript went anywhere.

### 2. Merge `ci/cd-pipeline` → `main`

Clean fast-forward. **But** pushing to `main` triggers `deploy.yml` for the first time —
read item 3 and 4 before doing this, or the first run fails noisily (harmless: it dies at
Azure login before touching prod).

### 3. `deploy.yml` prod smoke test is broken as written

`.github/workflows/deploy.yml:121-127` curls `/healthz` unauthenticated. Easy Auth (AAD)
is enabled on `onedesk-app` and returns **401 at the platform**, before the request ever
reaches Flask — so the `PUBLIC_ENDPOINTS` exemption for `healthz` in `app.py:235` cannot
help. That job will always fail.

Fix options: add an Easy Auth excluded path for `/healthz`, or make the probe
token-authenticated. Staging is unaffected (local Docker, no Easy Auth).

### 4. Pipeline prerequisites — none exist yet

Verified against the repo: `gh secret list` empty, environments `total_count: 0`,
runners `total_count: 0`.

- [ ] `AZURE_CREDENTIALS` repo secret — service principal with AcrPush + Website
      Contributor (README has the `az ad sp create-for-rbac` invocation)
- [ ] `homelab` self-hosted runner on the Docker host — `deploy-staging` targets
      `runs-on: [self-hosted, homelab]` and will **queue indefinitely** without it
      rather than failing fast
- [ ] `.env.staging` on that host next to `docker-compose-staging.yml`
- [ ] GitHub Environments `staging` + `production`, with **yourself as required
      reviewer on `production`**

⚠️ **The environment one is a safety issue, not paperwork.** GitHub auto-creates an
environment referenced by a workflow if it doesn't exist — with *no protection rules*.
So the "manual approval" gate at `deploy.yml:99-101` would silently not exist. It has to
be configured **before** the first push to `main`; creating it afterward does not
retroactively protect a run that already passed through.

## Deploy / rollback reference (manual path, works today)

```bash
# build + deploy (prod points at :latest)
az acr build --registry onedeskregistry \
  --image onedesk:<git-sha> --image onedesk:latest \
  --build-arg BUILD_TIME="$(date -u +%FT%TZ)" .
az webapp restart --name onedesk-app --resource-group onedesk-rg

# rollback — previous image is tagged pre-43740ca
az webapp config container set --name onedesk-app --resource-group onedesk-rg \
  --docker-custom-image-name onedeskregistry.azurecr.io/onedesk:pre-43740ca
az webapp restart --name onedesk-app --resource-group onedesk-rg
```

Convention in ACR: tag each build with the git SHA, and `pre-<sha>` marks the image that
was running before it.

## Infrastructure notes worth remembering

- **`/app/instance` is mounted** to Azure Files share `onedesk-data` — the SQLite DB and
  supplier invoice PDFs (`instance/uploads/supplier`) survive restarts.
- **`/app/static/uploads` is NOT mounted.** `WEBSITES_ENABLE_APP_SERVICE_STORAGE=false`
  and there's no storage mount for it, so expense receipts and generated outgoing-invoice
  PDFs are **lost on every container restart**. Pre-existing, unrelated to this deploy —
  but if it matters, it wants a second Azure Files mount.
- Migrations run at container start via `entrypoint.sh` → `init_db()`, which executes each
  `ALTER TABLE` in its own try/except. Idempotent, safe to re-run.

## Explicitly deferred

Extracting the **expense** voucher rows into `bookkeeping.py` — `fortnox.py:335-366` still
builds them inline. You declined this; the module docstring was reworded to say it covers
supplier invoices only, so nothing is misleading. Pick it up if the expense side ever
grows a second VAT treatment.
