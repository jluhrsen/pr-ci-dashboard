Run the full deploy pipeline for this project: commit, push, rebuild the image, and replace the
running `flake-buster` container.

Canonical reference, including first-time machine setup and troubleshooting:
[`docs/local-deploy.md`](../../docs/local-deploy.md).

Stop and ask for confirmation before starting. Show a summary of what will be committed and pushed.

Execute these steps in order:

1. `git add` the relevant changed files and `git commit`
2. `git push`
3. `podman build -f Containerfile -t quay.io/jluhrsen/pr-ci-dashboard:latest .`
4. `podman push quay.io/jluhrsen/pr-ci-dashboard:latest`
5. `podman pull quay.io/jluhrsen/pr-ci-dashboard:latest`
6. `podman rm -f flake-buster`
7. `podman run -d --name flake-buster -p 127.0.0.1:8181:5000 --env-file ~/.config/fb.env -v fb-data:/data -v ~/.config/gcloud/application_default_credentials.json:/secrets/gcp/sa.json:ro --secret source=fb-github-app-key,type=mount,target=/secrets/github-app/private-key.pem,uid=1001,gid=0,mode=0400 quay.io/jluhrsen/pr-ci-dashboard:latest`
8. Verify: `podman ps --filter name=flake-buster` and
   `curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8181/healthz` (expect 200)

If step 3 fails because the OpenShift builder base image cannot be pulled, use the incremental
rebuild documented in step 5 of `docs/local-deploy.md` instead of the full build.

If step 4 fails but the build succeeded, skip step 5 and deploy the locally tagged image.
