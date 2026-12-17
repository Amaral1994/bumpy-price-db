# Setup: accounts, credentials and where each one goes

Everything here stays inside a free tier. Verified 10 Dec 2026.

**Never paste a key into a chat, a commit, or an issue.** Keys go in two places only:
a local `.env` (gitignored) and GitHub Secrets.

---

## 1. Supabase (~10 min)

1. Sign in at <https://supabase.com> → **New project**.
2. Organisation on the **Free** plan.
3. Project name `bumpy-price-db`.
4. **Region**: pick the one nearest your users — `eu-central-1` (Frankfurt) or
   `eu-west-2` (London) for a European audience. This cannot be changed later.
5. Generate a strong database password and store it in your password manager. You cannot
   read it back afterwards, only reset it.
6. Wait for provisioning (~2 min).

### Get the connection string — use the POOLER, not the direct connection

> **This is the one step that will otherwise break CI.** On the free plan Supabase's
> direct connection (`db.<ref>.supabase.co`) is **IPv6-only**. GitHub Actions runners are
> IPv4-only, so direct connections fail there, and the IPv4 add-on requires the paid Pro
> plan. The **session-mode pooler** is IPv4 and supports DDL and prepared statements, so
> it is what both migrations and the jobs must use.

**Project Settings → Database → Connection string → tab "Session pooler"**, and copy the
URI. It looks like:

```
postgresql://postgres.<project-ref>:[YOUR-PASSWORD]@aws-0-<region>.pooler.supabase.com:5432/postgres
```

Substitute your password for `[YOUR-PASSWORD]`. Note the username is
`postgres.<project-ref>`, not plain `postgres` — the pooler needs the project ref there.

Avoid the **transaction pooler** (port 6543) for our jobs: it does not support prepared
statements, which psycopg uses by default.

### Get the API keys

**Project Settings → API**:

| Copy | Used by |
|---|---|
| Project URL | both |
| `anon` / publishable key | the read API — RLS limits it to SELECT |
| `service_role` / secret key | GitHub Actions only — it **bypasses RLS entirely** |

The `service_role` key must never reach the mobile app or any client.

---

## 2. Cloudflare R2 (~10 min)

1. Sign in at <https://dash.cloudflare.com> → **R2**.
2. R2 requires a payment card on file even for the free tier. The free allowance is
   10 GB-month, 1M Class A and 10M Class B operations, with **zero egress cost**.
3. **Create bucket** named `bumpy-prices`. Location hint: EU.
4. **Leave public access disabled.** Do not enable the `r2.dev` subdomain and do not
   attach a custom domain yet — `r2.dev` is rate-limited, documented as development-only,
   and gets no Cloudflare caching. The read API reaches objects through a binding instead.
5. **R2 → API → Manage API tokens → Create API token**:
   - Permission **Object Read & Write**
   - Scope it to the `bumpy-prices` bucket only
   - TTL: whatever you are comfortable with; a rotation reminder is wise
6. Copy the **Access Key ID**, **Secret Access Key** (shown once) and your
   **Account ID** (visible in the R2 overview, under **Account Details**).

### Verify it before moving on

Put the four values in your local `.env` (step 4 below creates it), then:

```bash
set -a && . ./.env && set +a
python scripts/check_r2.py
```

It does a real round trip through the same `R2Store` the jobs use -- write, head, read
back, list, delete -- against one small object under `_healthcheck/`, which it removes
again. The read-back is byte-compared against a gzip member, so it also proves the
compressed bytes survive the trip untouched, which is what the read path depends on
(rule 10). `AccessDenied` on the write means the token is missing **Object Read & Write**
or is scoped to a different bucket.

---

## 3. GitHub repository (~5 min)

```bash
gh auth login
gh repo create bumpy-price-db --public --source=. --push
```

**Public is deliberate**: standard GitHub-hosted runners are free on public repositories
and do not consume the $12/month included allowance. The jobs need that.

Because the repo is public, two workflow triggers are permanently off-limits with secrets:
`pull_request_target` and `workflow_run`. A fork's pull request must never see a secret.

### Add the secrets

**Settings → Secrets and variables → Actions → New repository secret**. Names must match
`.env.example` exactly:

| Secret | Value |
|---|---|
| `DATABASE_URL` | the session-pooler URI, password substituted |
| `SUPABASE_URL` | Project URL |
| `SUPABASE_SERVICE_ROLE_KEY` | service_role key |
| `SUPABASE_ANON_KEY` | anon key |
| `R2_ACCOUNT_ID` | Cloudflare account ID |
| `R2_ACCESS_KEY_ID` | R2 token access key id |
| `R2_SECRET_ACCESS_KEY` | R2 token secret |
| `R2_BUCKET` | `bumpy-prices` |

Or from the CLI, which avoids the clipboard round trip:

```bash
gh secret set DATABASE_URL < /dev/stdin
```

---

## 4. Locally

```bash
cp .env.example .env     # fill in the same values; .env is gitignored
```

Then apply the schema and confirm it landed:

```bash
set -a && . ./.env && set +a
python scripts/apply_migrations.py --dry-run
python scripts/apply_migrations.py
```

---

## 5. The pages.dev cache smoke test (~5 min)

This gates all P5 work. The read API's caching design currently rests on a single line of
Cloudflare documentation; this proves it.

```bash
npx wrangler login
cd infra/pages-cache-smoke
npx wrangler pages deploy . --project-name bumpy-cache-smoke
cd ../..
bash scripts/smoke_cache.sh https://bumpy-cache-smoke.pages.dev
```

`PASS` means edge caching works on `pages.dev` and the architecture holds. `FAIL` means
the read API needs a custom domain, and P5 must be replanned before any code is written.

---

## Checklist

- [ ] Supabase project created, region chosen deliberately
- [ ] **Session-pooler** connection string captured (not the direct, IPv6-only one)
- [ ] anon and service_role keys captured
- [ ] R2 bucket `bumpy-prices` created, public access left **off**
- [ ] R2 API token scoped to that bucket; account id, key id and secret captured
- [ ] `python scripts/check_r2.py` passes
- [ ] GitHub repo created **public**
- [ ] All eight secrets added to GitHub Actions
- [ ] Local `.env` filled in
- [ ] `apply_migrations.py` run; `schema_migrations` has one row
- [ ] Cache smoke test run, result recorded in CLAUDE.md
