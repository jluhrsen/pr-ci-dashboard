# Local container deployment (new machine bootstrap and redeploy loop)

> Historical instructions for the pre-Chai dashboard. For a current build
> and local container setup, see [Run the Quay container locally](../README.md#run-the-quay-container-locally).

This guide is the canonical procedure for running the team container build of
the dashboard on a workstation, and for redeploying it after a code change. It
assumes a machine with nothing set up: no credentials, no container, no local
agent configuration.

For running the dashboard directly from a virtual environment instead, see the
"Local quick start" section of the [README](../README.md). That path needs no
secrets and uses your ambient `gh` and Claude credentials.

## What is public and what you must fetch

The published image bakes only public identifiers (see the comments in
[`Containerfile`](../Containerfile)): the GitHub OAuth client ID, the Google
OAuth client ID, the GitHub App ID, the Vertex region, and the pinned model.
No secret of any kind is in the image or in this repository.

Four values are machine-local and must be obtained once per workstation:

| Value | Where it comes from |
| --- | --- |
| GitHub App private key (PEM) | Your team's secret manager. For the OVN-Kubernetes team this is the HashiCorp Vault instance at the CI cluster; log in with OIDC and open the team's self-service collection, then the item holding the `openshift-pr-manager` App private key. Leave the `secretsync/*` keys in that item alone — CI consumes them. |
| Google OAuth client secret | GCP console → APIs & Services → Credentials → the web client whose ID is baked at `Containerfile:99`. |
| Vertex project ID | The GCP project where your account holds Vertex AI IAM and the pinned `ANTHROPIC_MODEL` is enabled. |
| Application Default Credentials | Generated locally by `gcloud`, see step 2. |

The GitHub App key is optional. Without it, the dashboard falls back to the
baked GitHub device-flow login and acts as you rather than as the bot.

## 1. Prerequisites

- Podman (rootless is fine), `git`, and the [GitHub CLI](https://cli.github.com/)
- The `gcloud` CLI, for Application Default Credentials
- `podman login quay.io` — required to push the image
- `podman login registry.ci.openshift.org` with a valid CI token — required
  only for a full `Containerfile` build, which pulls an OpenShift builder base
  image. Step 5 documents a fallback that avoids this.

## 2. Application Default Credentials for Vertex

Analysis runs Claude Code inside the container against Vertex AI. When a user
signs in with Google, the dashboard mints transient per-user credentials. When
nobody is signed in, the container falls back to the ADC file you mount here.

```bash
gcloud auth application-default login
```

```bash
gcloud auth application-default set-quota-project <your-vertex-project>
```

The file lands at `~/.config/gcloud/application_default_credentials.json`. Its
`quota_project_id` must match the `ANTHROPIC_VERTEX_PROJECT_ID` you set in step
4. A mismatch sends one account's credentials at another account's project and
Vertex answers `403`.

## 3. GitHub App private key as a Podman secret

Save the PEM from your secret manager to a local file, then load it into
Podman and remove the plaintext copy:

```bash
podman secret create fb-github-app-key ~/.config/fb-bot-key.pem
```

```bash
shred -u ~/.config/fb-bot-key.pem
```

## 4. Runtime environment file

The image deliberately does not bake these three values:

```bash
printf 'GOOGLE_OAUTH_CLIENT_SECRET=<client-secret>\nANTHROPIC_VERTEX_PROJECT_ID=<your-vertex-project>\nGOOGLE_APPLICATION_CREDENTIALS=/secrets/gcp/sa.json\n' > ~/.config/fb.env
```

```bash
chmod 600 ~/.config/fb.env
```

`GOOGLE_APPLICATION_CREDENTIALS` is the path *inside* the container, which step
6 mounts from your ADC file. Keep `ANTHROPIC_VERTEX_PROJECT_ID` in sync with
the ADC quota project whenever either one changes.

## 5. Build the image

From the repository root, prefer the full build:

```bash
podman build -f Containerfile -t quay.io/jluhrsen/pr-ci-dashboard:latest .
```

If the OpenShift builder base image cannot be pulled, rebuild incrementally on
top of the last published image instead. This reinstalls the application
without rebuilding the base layers:

```bash
podman build -f - -t quay.io/jluhrsen/pr-ci-dashboard:latest . <<'EOF'
FROM quay.io/jluhrsen/pr-ci-dashboard:latest
USER 0
WORKDIR /app
COPY . /app
RUN pip3.11 install --no-cache-dir /app
USER 1001
WORKDIR /home/claude
EOF
```

Skipping the build entirely and pulling the CI-published image also works, as
long as your change is already merged and CI has published it.

## 6. Run the container

```bash
podman run -d --name flake-buster -p 127.0.0.1:8181:5000 --env-file ~/.config/fb.env -v fb-data:/data -v ~/.config/gcloud/application_default_credentials.json:/secrets/gcp/sa.json:ro --secret source=fb-github-app-key,type=mount,target=/secrets/github-app/private-key.pem,uid=1001,gid=0,mode=0400 quay.io/jluhrsen/pr-ci-dashboard:latest
```

Notes that cost real debugging time when missed:

- The container always listens on 5000 internally. Any host port works.
- Browse `http://127.0.0.1:8181`, never `localhost` — rootless Podman
  publishes IPv4 only.
- The Google client's authorized redirect URI must exactly match the host and
  port in the address bar, including the `/api/google/oauth/callback` suffix.
  Ports 5000 and 8181 are currently registered on the team client; a different
  host port needs a new redirect URI in the GCP console first.
- The `fb-data` named volume holds the SQLite database and survives container
  replacement. Podman creates it on first run.

## 7. Verify

```bash
podman ps --filter name=flake-buster
```

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8181/healthz
```

Expect HTTP 200, then open <http://127.0.0.1:8181>.

## 8. Redeploy after a change

This is the pipeline the `/ship` command automates. Run the steps in order.

```bash
git add <files> && git commit && git push
```

```bash
podman build -f Containerfile -t quay.io/jluhrsen/pr-ci-dashboard:latest .
```

```bash
podman push quay.io/jluhrsen/pr-ci-dashboard:latest
```

```bash
podman pull quay.io/jluhrsen/pr-ci-dashboard:latest
```

```bash
podman rm -f flake-buster
```

Then re-run the command from step 6 and verify as in step 7. Skip the `pull`
when the push failed but the local build succeeded; the locally tagged image is
then the newest one.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| Vertex returns `403` on analysis | `ANTHROPIC_VERTEX_PROJECT_ID` in `fb.env` does not match `quota_project_id` in the ADC file, or your account lacks Vertex IAM on that project. |
| Analysis fails with a model or data-sharing error | The pinned `ANTHROPIC_MODEL` is not enabled on your Vertex project. Override it with `-e ANTHROPIC_MODEL=...`. |
| Google sign-in returns `redirect_uri_mismatch` | Browser host and port do not match a registered redirect URI. Use a registered port or add one in the GCP console. |
| Browser cannot connect on `localhost` | Rootless Podman published IPv4 only. Use `127.0.0.1`. |
| Retests post as you instead of the bot | The GitHub App private key is not mounted. Check `podman secret ls` and the `--secret` argument. |
| Build fails pulling the builder base image | Log in to `registry.ci.openshift.org`, or use the incremental build in step 5. |
| Database looks empty after redeploy | The `-v fb-data:/data` argument was omitted, so the container wrote to an ephemeral layer. |
