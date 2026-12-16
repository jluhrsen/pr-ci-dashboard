# Flake Buster — PR CI Dashboard

Flake Buster is a Flask dashboard for finding open OpenShift pull requests,
showing failed and running Prow jobs, and posting targeted retest comments.
Chai Bot analyzes repeated failures for permafail patterns.

[Screenshot of the earlier local dashboard](screenshot.png)

## What it does

- Searches pull requests with GitHub's search syntax.
- Discovers failed and running e2e and payload jobs.
- Shows consecutive failures with links to their Prow runs.
- Posts `/test <job>` and `/payload-job <job>` comments.
- Polls manually retested jobs until they start running.
- Supports server-side auto-retests and independent AI analysis settings for each PR.
- Caches analysis results, auto-retest settings, and an audit trail in SQLite.
- Supports local `gh` credentials, per-user GitHub/Google OAuth, and a GitHub
  App bot fallback.

The default search is:

```text
is:pr is:open archived:false author:openshift-pr-manager[bot]
```

## Run the Quay container locally

Use Podman and the [published Quay image](https://quay.io/repository/jluhrsen/pr-ci-dashboard?tab=tags).
Choose the 12-character tag for the main-branch commit you want to test.

```bash
image=quay.io/jluhrsen/pr-ci-dashboard:REPLACE_WITH_SHA12
podman pull "$image"
```

The GitHub Actions publish job needs the `QUAY_USERNAME` and `QUAY_PASSWORD`
repository secrets. If either is missing, CI can pass while the image stays
unpublished and `latest` stays on an earlier build. A maintainer can restore
write credentials and rerun the current main-branch CI workflow to publish it.

You can also build the checked-out version on your workstation.

```bash
image=localhost/pr-ci-dashboard:local
podman build -t "$image" .
```

### Configure sign-in and Chai

Use a private Podman env file containing `GOOGLE_OAUTH_CLIENT_SECRET` and
`CHAI_MCP_ENDPOINT`, the HTTPS URL of the Chai persona. The image includes
the team Google client ID. Set `GOOGLE_OAUTH_CLIENT_ID` too if you use a
different client. Register `http://localhost:5000/api/google/oauth/callback`
with that OAuth client. If you choose a different host or port, register
the corresponding callback and open that exact address in your browser.

```bash
install -d -m 700 ~/.config/flake-buster
config=~/.config/flake-buster/dashboard.env
touch "$config" && chmod 600 "$config"
```

Edit that file with the two values, one `NAME=value` per line. Create the
Fernet encryption key once with OpenSSL and keep the secret for future runs
that use the same database.

```bash
openssl rand -base64 32 | tr '+/' '-_' | podman secret create fb-chai-keys -
opts=(--env-file "$config" -p 127.0.0.1:5000:5000 -v fb-chai-data:/data)
opts+=(--secret fb-chai-keys,uid=1001,mode=0400 -e CHAI_TOKEN_KEYS_FILE=/run/secrets/fb-chai-keys)
podman run -d --name flake-buster-chai "${opts[@]}" "$image"
```

Open <http://localhost:5000>, sign in with your Red Hat Google account, and
connect GitHub. Paste your personal token in **Chai settings**. The container
needs network access to the configured Chai endpoint. Confirm startup at
<http://localhost:5000/healthz> and use **Analyze** on a failed job to try Chai.

This setup uses a fresh volume so you can test alongside an existing
dashboard. For unattended monitoring, also set `DASHBOARD_SERVER_MONITORS=1`
and mount the [GitHub App key](docs/multi-user-deployment.md#configure-access).

## Run from source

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

Open <http://localhost:5000>. With your existing GitHub CLI login, you can
search for PRs, inspect Prow failures, and manually retest. A manual retest
posts a real GitHub comment. Chai and automatic monitoring require the
configuration below.

For an isolated local test, give the dashboard a fresh SQLite database.

```bash
pr-ci-dashboard --db-path "$(mktemp -d)/dashboard.db"
```

After opening the page, search for `repo:openshift/ovn-kubernetes is:pr 3681`
to inspect job data without requesting a retest.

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

## Permafail analysis

Connect a personal token in **Chai settings** after signing in with Google.
Manual analysis uses the requester’s token. Automatic analysis uses the token
of the teammate who enabled it. The dashboard uses the configured Chai persona
and sends the selected Prow run URLs for analysis.

The [local container setup](#configure-sign-in-and-chai) lists the values
for sign-in and Chai. For a source run, export those variables, set
`GOOGLE_OAUTH_HOSTED_DOMAIN=redhat.com`, and point `CHAI_TOKEN_KEYS_FILE`
at a private file with the Fernet key.

## Shared monitoring

The PR card and sidebar show separate switches for automatic retests and AI
permafail analysis. Each switch records who changed it. An untouched switch
shows **Off · Default**. Any signed-in teammate can change either switch.

With `DASHBOARD_SERVER_MONITORS=1` and a configured GitHub App, the Gunicorn
worker checks monitored PRs. It batches retests by job type and
stops at the configured failure limit unless a conclusive analysis or override
allows another retest. SQLite preserves cooldowns and tracked automatic Chai
tasks across restarts. AI analysis can stay enabled with retests off.

## OpenShift deployment

The container image uses Red Hat UBI 9 and ships Python, GitHub CLI, and job
discovery scripts. See the [deployment guide](docs/multi-user-deployment.md)
for the Route, required Secrets, and the single-pod SQLite deployment.
The [preprod runbook](docs/preprod-release.md) covers the internal Route,
runtime overlay, and automatic image promotion.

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
bash -n run.sh
for script in pr_ci_dashboard/scripts/*.sh; do bash -n "$script" || break; done
```

Python tests cover the API and worker. Node tests cover monitor payloads and labels.

## Project layout

```text
pr_ci_dashboard/
  api/          analysis, job, search, and retest services
  scripts/      packaged Bash job-discovery/retest helpers
  static/       vanilla JavaScript, CSS, and images
  templates/    Flask HTML template
  utils/        auth, database, Chai, validation, and execution helpers
k8s/            single-replica Kubernetes resources
tests/          pytest suite
```

More documentation:

- [Current architecture](docs/design.md)
- [Multi-user deployment and security model](docs/multi-user-deployment.md)
- [Documentation index and historical notes](docs/README.md)

## License

Apache-2.0. See [LICENSE](LICENSE).
