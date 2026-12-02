# Shared dashboard Chai migration implementation plan

Codex implements each stage. Claude Opus 5 High reviews each stage, including the verification results. Resolve review findings and recheck material changes before advancing.

## 1. Save the baseline

- [x] Verify local and remote main resolve to the same commit. Run the Python suite and JavaScript syntax check. Record the existing CI image tag scheme, the first 12 characters of the commit SHA. Use that tag for releases deployed to the namespace.
- [x] After plan review, publish and verify the `pre-chai-migration` tag pointing to that commit.

## 2. Make monitoring controls independent

- [x] Migrate the SQLite `auto_retest` table in `pr_ci_dashboard/utils/db.py` to add nullable `enabled_by`, `enabled_at`, `ai_enabled_by`, and `ai_enabled_at` fields. Preserve legacy booleans and thresholds. Legacy OFF without attribution displays Default, and legacy ON without attribution displays Unknown for either switch. Existing AI-on rows remain enabled and require a teammate to switch AI off and back on with their own credential before unattended Chai calls start.
- [x] Update `/api/auto-retest` in `pr_ci_dashboard/server.py` to accept any nonempty subset of `enabled`, `ai_enabled`, and `failure_threshold`. Return HTTP 400 for an empty patch or invalid types, including explicit nulls. Keep dual-field callers valid. Read and apply the patch under a SQLite write transaction so omitted settings survive concurrent writes. Update attribution only on a transition. Write audit entries in that same transaction via a scoped monitor-settings DB path. Other audit callers keep their existing best-effort behavior. Include the four attribution fields in the GET response alongside the existing settings.
- [x] Update the PR cards and monitor in `pr_ci_dashboard/static/app.js` to send only the fields being edited and reconcile the returned server snapshot. Stop the browser-local migration from overwriting shared records or re-enabling a teammate’s disabled switch. List a PR while either switch is enabled. Show each switch's state and actor. Untouched off displays Default. A recorded disable displays the teammate who disabled it. An enabled legacy control with no actor displays Unknown.
- [x] Test old database migration, independent updates by two teammates, threshold edits, no-op saves, and default and disabled attribution. Test concurrent updates through two API clients and extract the patch and attribution helpers into a module shared by app.js and a behavioral test. Run that test with `node --test` in CI alongside the existing syntax check. AI-only monitoring starts in stage 4, when the pod worker can schedule it independently.

## 3. Route analysis to Chai

- [x] Keep Red Hat identity sign-in and add token settings. Capture the verified Google `sub` and carry it as the stable actor ID for monitor attribution and credential selection. Keep email as a display snapshot. Existing email-only attribution remains historical display data. Use `cryptography` Fernet with an ordered key ring mounted as a Secret. New writes use the first key. Rotation adds a new first key, re-encrypts rows, verifies decryption, then removes the old key. Configure a separate stable `DASHBOARD_SECRET_KEY`. Update the key comment to explain that signed cookies can survive restart while in-memory login sessions still require sign-in. Allow replacement and removal. Credentials persist across logouts and pod restarts for unattended monitoring. Accept one configured HTTPS MCP endpoint. Return connection status without returning token material.
- [x] Implement a Chai client behind the current analysis API using bounded-timeout stdlib HTTP and explicit MCP JSON parsing. Declare the encryption dependency in project and container installs. Validate responses before updating the cache. Provide exact run URLs and a pinned skill revision. Verify the result contract using real Prow data. Compare verdicts and signatures against the existing analysis contract.
- [x] Attribute manual analysis to the requester and automation to the last AI enabler. Pause automatic analysis for missing, expired or rejected credentials under the current owner. Keep the enabled preference and latest human attribution visible, with a reconnect status and audited pause transition. Clear the pause when the owner reconnects or a teammate switches AI off and back on with their own credential. Test credential isolation, rejection, malformed results, and upstream timeouts.

## 4. Run automation in the pod

- [x] Move job selection and automation into one scheduler thread started once after the single Gunicorn worker initializes, with a clean shutdown hook. Extract the guarded retest service from the Flask route so manual and automatic retests share PR state checks, persisted cooldowns, authorization, and audit. Preserve thresholds and permafail overrides. Use the retest enabler for retest audit attribution and the AI enabler for Chai. Use the configured GitHub App for unattended retests. When only AI is enabled, allow analyses without posting retests.
- [x] Persist work claims keyed to the PR head, job and run set. Persist Chai task handles and resume polling after restarts. Recheck flags and ownership before external actions. Persist a per-PR/job retest dispatch record and cooldown across restarts, including when a new run set is visible before the previous cooldown expires. Reconcile uncertain GitHub or Chai submissions before retrying. An ambiguous submission without an upstream result remains blocked for reconciliation rather than being automatically reissued.
- [x] Test two simultaneous clients, current and stale PR heads, credential removal, disabling either switch, a restart during analysis or retest dispatch, and a restart immediately after a retest was posted while new run IDs are visible.

## 5. Verify the OpenShift deployment

- [x] After the unattended path passes stage 4, remove Vertex scopes, ADC storage and legacy analysis code. Remove Claude and ai-helpers from the container and remove Vertex settings from the deployment. Preserve Red Hat identity sign-in and GitHub retest authentication.
- [x] Use the CI-published `quay.io/jluhrsen/pr-ci-dashboard:<sha12>` image in deployment and keep the single-pod SQLite PVC topology. Verify credential key mounting, probes, and OpenShift-compatible container permissions. Make health checks fail if required schema migrations or tables are missing.
- [x] Run the complete Python suite, JS check, and a container smoke test.
- [ ] In the target namespace, check Route sign-in, Chai DNS and TLS, PVC recovery, and the shared two-user workflow.
