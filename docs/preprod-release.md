# Flake Buster preprod runbook

GitHub Actions builds the image after a successful test run on `main`. It
publishes a commit tag to Quay, then moves `preprod-release` if the build still
matches the tip of `main`. The Quay robot needs Write access to the image
repository. Its username and token are stored as `QUAY_USERNAME` and
`QUAY_PASSWORD` in GitHub Actions.

Every ten minutes, OpenShift starts a Tekton promotion. Tekton resolves the
release tag, copies a new digest to Images.PaaS, and verifies it before updating
the Deployment by digest. It skips the push and rollout when the digest already
matches. The scheduler waits for each TaskRun to finish and retains the last
three successful and failed Jobs with their TaskRuns.

## Install the runtime

The runtime and pipeline namespaces must already exist. Prepare the runtime
ConfigMap, app Secrets, and OAuth callback as described in the
[OpenShift deployment guide](multi-user-deployment.md#configure-access).
Allow runtime egress to the configured GitHub, Google OAuth, Chai, and job
discovery endpoints. Allow the pipeline namespace to reach `quay.io`,
`cdn01.quay.io`, and Images.PaaS over HTTPS. The pipeline uses the tenant's
provisioned `images-paas-push-config` Secret. The runtime needs pull access to
the Images.PaaS repository.

Copy the example into the ignored local overlay and set the Route host,
application code, and image digest there. The background monitor is on by
default. It processes PRs selected for monitoring even when no one has the
dashboard open.

```sh
cp -r deploy/preprod.example deploy/preprod
oc -n flake-buster--runtime-int get deployment pr-ci-dashboard -o jsonpath='{.spec.template.spec.containers[0].image}'
oc apply --dry-run=server -k deploy/preprod
```

For an existing install, pin the currently deployed digest before applying.
Keep the existing PVC, configured host, and Chai keys. For a fresh install,
pin a digest already verified in Images.PaaS. Apply the prepared overlay
with one command.

```sh
oc apply -k deploy/preprod
```

## Install or restore automatic promotion

Apply the promotion Task and its cross-namespace service account and Role
before enabling the scheduler. The promoter can read and patch only the
Flake Buster Deployment in the runtime namespace.

```sh
oc apply -f k8s/release/promote.yaml -f k8s/release/promoter-rbac.yaml
oc apply -f k8s/release/schedule.yaml
oc -n flake-buster--pipeline get cronjob,job,taskrun
```

Check the new run's `resolve`, `copy`, and `verify-rollout` step logs.
Compare the digest in the GitHub Actions summary with the image in the
Deployment and verify the Route's `/healthz`.

The [first published release](https://github.com/jluhrsen/pr-ci-dashboard/actions/runs/47406890593)
built commit `4f482ed` as digest
`sha256:d4c9b899e1428279264a97c648415606511bce8867426fd901aeabbba0b01e9e`.
The first live TaskRun copied that digest to Images.PaaS and verified rollout
health. The first scheduled run matched that digest and completed without
restarting the pod.

## Recover a failed rollout

Pause scheduling and check whether a promotion is already running. Suspending
the CronJob leaves an existing Job active.

```sh
oc -n flake-buster--pipeline patch cronjob flake-buster-release-schedule -p '{"spec":{"suspend":true}}'
oc -n flake-buster--pipeline get jobs,taskruns
```

If the copy failed, inspect the TaskRun logs. If the rollout failed after the
Deployment changed, wait for any active promotion to end, then set `IMAGE`
to the last healthy Images.PaaS digest and restore it.

```sh
oc -n flake-buster--runtime-int set image deploy/pr-ci-dashboard dashboard="$IMAGE"
oc -n flake-buster--runtime-int rollout status deploy/pr-ci-dashboard
```

Resume scheduling once the release tag points to a digest you intend to deploy.
