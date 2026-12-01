# Flake Buster — PR CI Dashboard

Flake Buster is a Flask dashboard for finding open OpenShift pull requests,
showing failed and running Prow jobs, and posting targeted retest comments.
Chai Bot analyzes repeated failures for permafail patterns.

![Flake Buster dashboard](screenshot.png)

## What it does

- Searches pull requests with GitHub's search syntax.
- Discovers failed and running e2e and payload jobs.
- Shows consecutive failures with links to their Prow runs.
- Posts `/test <job>` and `/payload-job <job>` comments.
- Polls manually retested jobs until they start running.
- Optionally auto-retests until a per-PR consecutive-failure limit, then stops
  or runs AI permafail analysis, depending on a per-PR switch.
- Caches analysis results, auto-retest settings, and an audit trail in SQLite.
- Supports local `gh` credentials, per-user GitHub/Google OAuth, and a GitHub
  App bot fallback.

The default search is:

```text
is:pr is:open archived:false author:openshift-pr-manager[bot]
```

## Local quick start

Requirements:

- Python 3.11 or newer
- Bash, `curl`, `jq`, and GNU `awk`
- [GitHub CLI](https://cli.github.com/) authenticated with `gh auth login`

Install and run:

```bash
git clone https://github.com/jluhrsen/pr-ci-dashboard.git
cd pr-ci-dashboard
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
pr-ci-dashboard
```

Open <http://localhost:5000>.

> Security: the current server listens on `0.0.0.0`, even for local runs, and
> the default local mode uses your ambient `gh` credentials without an
> application login. Use a host firewall and do not run it on an untrusted
> network. [Issue #8](https://github.com/jluhrsen/pr-ci-dashboard/issues/8)
> tracks changing the default to loopback.

Useful options:

```bash
pr-ci-dashboard --search "repo:openshift/ovn-kubernetes"
pr-ci-dashboard --search-override "is:pr is:open label:lgtm"
pr-ci-dashboard --db-path /path/to/dashboard.db
pr-ci-dashboard --port 8080
pr-ci-dashboard --debug
```

`--search` and legacy positional terms append to the default query.
`--search-override` replaces it. `--debug` enables the Werkzeug development
server and must not be used for a shared deployment. `python server.py`
remains as a compatibility entry point.

### Temporary quick run

Review [`run.sh`](run.sh), then run:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/jluhrsen/pr-ci-dashboard/main/run.sh)
```

The script checks prerequisites, downloads the current `main` branch into
`/tmp`, creates a temporary virtual environment, and removes that checkout on
exit. Analysis cache and auto-retest settings are still persisted in
`~/.local/share/pr-ci-dashboard/dashboard.db`.

Process substitution keeps the terminal connected to the script so its
optional plugin prompt works. A `curl | bash` pipeline does not.

## Permafail analysis

Connect a personal token in **Chai settings** after signing in with Google.
Manual analysis uses the requester’s token. Automatic analysis uses the token
of the teammate who enabled it. The dashboard uses the configured Chai persona
and sends the selected Prow run URLs for analysis.

## Shared monitoring

The PR card and sidebar show separate switches for automatic retests and AI
permafail analysis. Each switch records who changed it. An untouched switch
shows **Off · Default**. Any signed-in teammate can change either switch.

The server worker checks monitored PRs. It batches retests by job type and
stops at the configured failure limit unless a conclusive analysis or override
allows another retest. SQLite preserves cooldowns and tracked automatic Chai
tasks across restarts. AI analysis can stay enabled with retests off.

## Container and OpenShift

CI publishes `quay.io/jluhrsen/pr-ci-dashboard` with a 12-character commit tag
on pushes to `main` when Quay credentials are configured. The image uses Red Hat
UBI 9 and ships Python, GitHub CLI, and job discovery scripts.

See the [deployment guide](docs/multi-user-deployment.md) for the Route, required
Secrets, and the single-pod SQLite deployment. Local runs support manual retests
using ambient GitHub authentication. Server automation uses the GitHub App.

## Database and configuration

The default database is:

```text
~/.local/share/pr-ci-dashboard/dashboard.db
```

Override it with `--db-path` or `PR_CI_DASHBOARD_DB`. The schema contains:

- `job_analyses` — cached permafail results and overrides;
- `auto_retest` — PR monitors with their AI switch and failure limit;
- `audit_log` — retest and analysis actions.
- `chai_tokens` — encrypted credentials keyed by Google subject.
- `monitor_retests` and `monitor_analyses` — dispatch claims and task handles.

Common environment variables:

| Variable | Purpose |
| --- | --- |
| `DASHBOARD_PORT` | Server port; default `5000` |
| `DASHBOARD_DEBUG` | Enable Werkzeug debug mode |
| `DASHBOARD_SECRET_KEY` | Stable Flask cookie-signing key |
| `DASHBOARD_SECURE_COOKIES` | Mark session cookies Secure behind HTTPS |
| `DASHBOARD_REQUIRE_LOGIN` | Require configured Google login for APIs |
| `DASHBOARD_REQUIRE_GITHUB` | Require configured GitHub login unless App bot mode is active |
| `DASHBOARD_SESSION_TTL_SECONDS` | Idle lifetime for in-memory OAuth sessions |
| `GITHUB_OAUTH_CLIENT_ID` | GitHub OAuth App device-flow client ID |
| `GITHUB_APP_ID` | GitHub App ID |
| `GITHUB_APP_PRIVATE_KEY_FILE` | Mounted App private-key path |
| `GITHUB_APP_ORG` | App installation organization; default `openshift` |
| `GOOGLE_OAUTH_CLIENT_ID` | Google web OAuth client ID |
| `GOOGLE_OAUTH_CLIENT_SECRET` | Google web OAuth client secret |
| `GOOGLE_OAUTH_HOSTED_DOMAIN` | Required Google Workspace domain |
| `GOOGLE_OAUTH_REDIRECT_URI` | Registered HTTPS callback on the OpenShift Route |
| `CHAI_MCP_ENDPOINT` | HTTPS endpoint of the Chai persona |
| `CHAI_TOKEN_KEYS_FILE` | Mounted Fernet key ring |
| `DASHBOARD_SERVER_MONITORS` | Enable automatic monitoring in Gunicorn |

## Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
pytest -q
node --check pr_ci_dashboard/static/app.js
node --test tests/monitor-settings.test.cjs
bash -n run.sh pr_ci_dashboard/scripts/*.sh
```

Python tests cover the API and worker. Node tests cover monitor payloads and labels.

## Project layout

```text
pr_ci_dashboard/
  api/          analysis, job, search, and retest services
  scripts/      packaged Bash job-discovery/retest helpers
  static/       vanilla JavaScript, CSS, and images
  templates/    Flask HTML template
  utils/        auth, database, analyzer, validation, and execution helpers
k8s/            single-replica Kubernetes resources
tests/          pytest suite
```

More documentation:

- [Current architecture](docs/design.md)
- [Multi-user deployment and security model](docs/multi-user-deployment.md)
- [Documentation index and historical notes](docs/README.md)

## License

Apache-2.0. See [LICENSE](LICENSE).
