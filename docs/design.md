# Current architecture

This document describes the implementation in `main`. Dated plans and specs
under `docs/plans`, `docs/specs`, and `docs/superpowers` are historical design
records; they are not the current operating guide.

## Purpose

Flake Buster reduces the manual work involved in monitoring OpenShift pull
requests. It combines GitHub PR search, Prow and payload-job discovery,
targeted retest comments, and optional AI classification of repeated failures.

The application is intentionally small:

- a Flask application served by gunicorn;
- one vanilla JavaScript page;
- Bash helpers for data sources whose existing interfaces are HTML/CLI based;
- SQLite for cached analysis, monitor settings, and audit entries.

## Runtime flow

### Search and card loading

1. The browser fetches `/api/default-query` and POSTs `/api/search`.
2. The backend runs `gh search prs --limit 1000`, transforms the results, and
   returns one Python-sliced page.
3. The browser renders up to 30 cards and requests `/api/pr/<owner>/<repo>/<n>`
   for each card.
4. Each PR request runs the e2e and payload helpers in parallel.
5. The JSON results include failed jobs, running jobs, consecutive counts, and
   Prow URLs. The browser progressively fills each card.

There is currently no shared response cache or request coalescing. See
[issue #6](https://github.com/jluhrsen/pr-ci-dashboard/issues/6).

### E2E discovery

`scripts/e2e-retest.sh --json` obtains GitHub check rollups with `gh pr view`
and the job history table from `prow.ci.openshift.org`. It identifies e2e/QE
contexts, constructs the full Prow job name from the PR base branch, and
extracts consecutive failure URLs from the history HTML.

### Payload discovery

`scripts/payload-retest.sh --json` finds payload dashboard URLs in PR comments,
downloads each dashboard page, and parses periodic jobs by CSS status class.
Entries that still look “running” are checked against their Prow
`finished.json`. Runs are sorted by payload creation timestamp before
consecutive failures are counted.

Both helpers are tightly coupled to upstream HTML and naming conventions.
Failures and parse errors are returned on the relevant card rather than being
shown as an all-green result.

### Retesting

POST `/api/retest` validates the repository, PR, and job names, applies a
per-session rate limit, and builds one PR comment:

- e2e jobs use `/test <job>`;
- payload jobs use `/payload-job <job>`.

The posting token is selected in this order:

1. connected user's GitHub OAuth token;
2. configured GitHub App installation token;
3. ambient `GH_TOKEN` or `gh` login.

If organization policy rejects a connected OAuth token and the App is
available, the request is retried as the bot and attributed to the human in a
non-command line of the comment. Actions are written to `audit_log`.

### Permafail analysis

The manual analysis endpoints submit Chai MCP tasks for two to ten Prow run
URLs. The streaming endpoint sends progress as SSE. The backend validates
structured results before caching signatures by Prow URL. Chai uses a personal
token encrypted in SQLite and bound to the verified Google subject.

### Auto-retest

One scheduler thread in the Gunicorn worker evaluates enabled PRs. It batches
retests by job type, checks the PR head and monitor settings, and reserves
jobs before posting comments. Automatic Chai tasks persist their handles in
SQLite and resume polling after restart. Inconclusive analysis does not
authorize retest. The browser reads shared settings and job status.

## Backend modules

| Module | Responsibility |
| --- | --- |
| `pr_ci_dashboard/server.py` | Flask app, gates, CSRF, OAuth routes, audit, CLI, gunicorn |
| `api/search.py` | GitHub PR search and pagination transform |
| `api/jobs.py` | Parallel e2e/payload discovery |
| `api/retest.py` | Retest comment construction |
| `api/analysis.py` | Analyze/cache/override/status endpoints |
| `utils/chai.py` | HTTPS client and structured result validation |
| `monitor_worker.py` | Server-side monitor and task recovery |
| `utils/db.py` | SQLite schema and queries |
| `utils/session_store.py` | In-memory OAuth sessions and TTL |
| `utils/github_oauth.py` | GitHub device flow |
| `utils/google_oauth.py` | Google authorization code + PKCE flow |
| `utils/github_app.py` | App JWT and cached installation tokens |
| `utils/validation.py` | Subprocess/prompt boundary validation |
| `utils/rate_limit.py` | In-memory per-session sliding windows |
| `utils/job_executor.py` | Bash process execution and JSON parsing |

The legacy parser modules remain packaged but the dashboard now consumes the
helpers' JSON output directly.

## API summary

| Method and path | Purpose |
| --- | --- |
| `GET /healthz` | Process and expected SQLite schema check |
| `GET /api/csrf-token` | Session-bound CSRF token |
| `GET /api/auth/status` | Effective GitHub authentication |
| `POST /api/search` | Search and page PRs |
| `GET /api/pr/<owner>/<repo>/<number>` | Discover failed/running jobs |
| `POST /api/retest` | Post one or more retest commands |
| `POST /api/jobs/analyze` | Non-streaming permafail analysis |
| `POST /api/jobs/analyze-stream` | SSE permafail analysis |
| `GET /api/jobs/status` | Cached results by job URL |
| `POST /api/jobs/override` | Override a cached permafail |
| `POST /api/jobs/delete-cache` | Remove cached results |
| `GET /api/pr/.../permafails` | Cached permafails for one PR |
| `GET /api/auto-retest` | Read shared settings and both switches’ attribution |
| `POST /api/auto-retest` | Patch any provided combination of retest, AI switch, and failure limit. Audit actual transitions only. |
| `GET /api/audit` | Read recent audit entries |
| `/api/github/oauth/*` | GitHub device-flow lifecycle |
| `/api/google/oauth/*` | Google login lifecycle |

All state-changing `/api` methods require the session's CSRF header. Optional
Google and GitHub gates run before endpoint handlers. CSRF prevents cross-site
browser submission; it is not authentication. The current non-loopback local
bind is tracked in
[issue #8](https://github.com/jluhrsen/pr-ci-dashboard/issues/8).

## State and concurrency

SQLite stores the following application data:

- `job_analyses(job_url primary key, ...)`;
- `auto_retest(pr_key primary key, enabled, updated_at, ai_enabled, failure_threshold, enabled_by, enabled_at, ai_enabled_by, ai_enabled_at)`;
- `audit_log(id, timestamp, actor, action, target, result)`.

- `chai_tokens` stores encrypted credentials per Google subject.
- `monitor_analyses` and `monitor_retests` store task handles and dispatch claims.

GitHub tokens, Google sign-in sessions, rate limits, and the App installation
token cache remain in process memory. Gunicorn runs one threaded worker.
SQLite persists on a ReadWriteOnce PVC.

## Trust boundaries

- Repository, PR, job, and analysis inputs are validated before reaching
  subprocesses or prompts.
- Prow analysis URLs are restricted to
  `https://prow.ci.openshift.org/view/gs/`.
- Subprocesses use argument arrays rather than `shell=True`.
- App private keys and OAuth client secrets are runtime inputs.
- OAuth session tokens are memory-only.
- The Fernet key ring is mounted separately from the database.
- Retest and analysis endpoints are rate-limited per session.

Important current limitations:

- local mode binds to all interfaces and can expose ambient credentials (#8);
- rate limits are process/session local, not a distributed abuse control;
- teammates share the same dashboard permissions.

## Deployment shape

The UBI 9 image runs as non-root and keeps SQLite under `/data`. The
OpenShift manifests define one replica with `Recreate` strategy, a PVC,
a ClusterIP Service, an HTTPS Route, and health probes. The Route timeout
allows long manual analyses. See the [deployment guide](multi-user-deployment.md).

## Verification

The repository's CI runs:

```bash
python -m pytest tests/ -v
node --check pr_ci_dashboard/static/app.js
node --test tests/monitor-settings.test.cjs
```

Local shell syntax can be checked with:

```bash
bash -n run.sh pr_ci_dashboard/scripts/*.sh
```

The current suite has strong backend coverage for validation, CSRF, OAuth,
GitHub App tokens, the database, analysis, audit/rate limits, CLI behavior, and
health checks. It does not yet execute browser behavior or the live upstream
HTML parsing paths in CI.
