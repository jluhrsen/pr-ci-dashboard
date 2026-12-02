# Deploy Flake Buster on OpenShift

The manifests use one pod, one Gunicorn worker, and a ReadWriteOnce PVC.
The pod owns automation and keeps SQLite under `/data`. The Route terminates
TLS, redirects HTTP, and gives long-running manual analyses time to finish.
OpenShift assigns the pod user and volume group under the namespace SCC.

## Configure access

- Use a Google OAuth web client with the exact HTTPS Route URL followed by
  `/api/google/oauth/callback` as an authorized redirect URI. Provide its
  client secret as `GOOGLE_OAUTH_CLIENT_SECRET` in the `google-oauth` Secret.
  The image includes the team client ID and restricts Google sign-in to
  `redhat.com`. The app requests only `openid email`.
- Mount the GitHub App installation private key as `private-key.pem` in the
  `github-app` Secret. The installation must read the monitored repos and post
  retest comments. Manual requests may use a teammate’s connected GitHub
  account. Unattended requests use the App.
- In the `dashboard-chai` Secret, provide a stable Flask signing key
  `cookie-key` and a separate Fernet key ring `token-keys`. Use a single
  Fernet key initially. Keep the Secret and PVC independently protected
  and backed up. The signing key does not persist Google login sessions.
- Create a `dashboard-config` ConfigMap with `GOOGLE_OAUTH_REDIRECT_URI`
  and `CHAI_MCP_ENDPOINT`. The latter is the HTTPS MCP endpoint for the
  approved Chai persona. Check connectivity and trusted TLS from the target
  namespace.

## Deploy a CI-published image

Apply the storage, service and Route from the target namespace.

```sh
oc apply -f k8s/pvc.yaml -f k8s/service.yaml -f k8s/route.yaml
oc get route pr-ci-dashboard
```

Set `IMAGE` to the Quay image using the published 12-character commit tag.
Check that the tag exists before rolling out. A successful CI run can skip
publishing when the Quay credentials are absent. For a local test, follow
the README’s [Quay and Podman instructions](../README.md#run-the-quay-container-locally).
Apply the Deployment with that version substituted for the placeholder.

```sh
IMAGE=quay.io/jluhrsen/pr-ci-dashboard:REPLACE_WITH_SHA12
oc set image --local -f k8s/deployment.yaml dashboard="$IMAGE" -o yaml | oc apply -f -
oc rollout status deployment/pr-ci-dashboard
```

Verify Route sign-in, Chai connectivity, GitHub App permissions, and PVC
recovery using two team accounts and a test PR. Use the same PVC and key
ring for upgrades. A restart requires signing in again and preserves
monitor settings, saved Chai tokens, and automatic task handles.

## Monitor recovery

- Save, replace, or remove a personal token in **Chai settings**. A rejected
  token pauses the owner’s automatic analysis and displays **Needs reconnect**.
  A teammate can take ownership by toggling AI off and on.
- **Check PR comments** indicates an uncertain automatic retest. Verify the
  comment before manually retesting after the cooldown. A new observed run
  reconciles the earlier dispatch.
- **Check Chai task status** indicates Chai may have accepted a request before
  the pod saved its task handle. Check Chai before submitting again. **Retry
  analysis manually** indicates a failed or expired task. A successful manual
  analysis for the same run set lets the monitor resume.

For key rotation, stop dashboard writes, add the new Fernet key first in the
comma-separated ring, and run `ChaiTokens(db_path, key_ring).rotate()` using the
deployment database and key ring. Verify decryption with the new key before
retiring prior keys. The inline `CHAI_TOKEN_KEYS` setting is for local
development.

For local development, the server can run without the Chai endpoint and GitHub
App. Chai analysis requires sign-in and token settings. Pod monitoring requires
Gunicorn and `DASHBOARD_SERVER_MONITORS=1`.
