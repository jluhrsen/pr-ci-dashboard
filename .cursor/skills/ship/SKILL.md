---
name: ship
description: Commit and push pr-ci-dashboard changes, publish the container to Quay, and redeploy the local flake-buster container. Use when asked to /ship or ship this dashboard.
disable-model-invocation: true
---

# Ship pr-ci-dashboard

The deployment target is the local Podman container `flake-buster` at
`http://localhost:8181`. For first-time setup, see
[Run the Quay container locally](../../../README.md#run-the-quay-container-locally).

## Commit, build, and publish

1. Review the diff, run the Python and frontend tests from `.github/workflows/ci.yaml`,
   and commit only the changes being shipped. Push to the intended branch.
2. Build with the repository's current `Containerfile`, tag the image
   `quay.io/jluhrsen/pr-ci-dashboard:latest`, and label it
   `org.opencontainers.image.revision` with the full commit SHA.
3. Push to Quay using the existing Podman login. Use `podman push --digestfile`
   to record the published digest and pull that digest for the local redeploy.
   CI can also publish `latest`, so use the digest to select the exact image.
   If the push fails but the build succeeds, use the local image ID and report
   that Quay publication failed.

## Redeploy locally

Check the runtime config and both Podman secrets before replacing the container.
Use the existing `~/.config/fb-chai.env` with `GOOGLE_OAUTH_CLIENT_SECRET` and
`CHAI_MCP_ENDPOINT`. Keep the existing `fb-chai-keys` secret paired with the
`fb-data` volume so the dashboard can still decrypt saved Chai tokens.

Replace only the `flake-buster` container, if it exists. Never remove the volume.
Set `image` to the pulled digest reference or the local build's image ID.

```bash
opts=(--env-file ~/.config/fb-chai.env -p 127.0.0.1:8181:5000 -v fb-data:/data)
opts+=(--secret fb-chai-keys,uid=1001,mode=0400 -e CHAI_TOKEN_KEYS_FILE=/run/secrets/fb-chai-keys)
opts+=(--secret fb-github-app-key,target=/secrets/github-app/private-key.pem,uid=1001,mode=0400)
podman run -d --pull=never --name flake-buster "${opts[@]}" "$image"
```

Keep any existing `DASHBOARD_SERVER_MONITORS` setting. Verify HTTP 200 from
`http://localhost:8181/healthz` and check the running container's image ID
against the selected image. Use `localhost` in the browser to match the Google
OAuth callback. Report the commit, image digest, and health check.
