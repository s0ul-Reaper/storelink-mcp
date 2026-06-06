# Deploying StoreLink MCP to Korral

This document is for Korral IT. It describes how Duvo will ship and operate
the StoreLink MCP server inside Korral's environment. Read it cold; the
day-1 confirmations list at the end is a starting point for any follow-up.

## Korral's constraints (the design responds to these)

1. **StoreLink is not reachable from the public internet.**
2. **No customer data may leave Korral's GCP tenancy.**
3. **Frequent updates after go-live.**

Every choice below traces back to one of these.

## Where it runs

Inside Korral's GCP tenancy on GKE, in a dedicated namespace (`duvo-agent`).
The Duvo agent runtime runs in the same namespace, so the agent ↔ MCP hop
stays in-cluster.

Egress from the namespace is locked down with a **NetworkPolicy**: the only
address it may reach is StoreLink's internal endpoint. There is no public
egress — this is the enforcement point for constraint #2, and it cannot
be bypassed even by a buggy build.

Transport: stdio as a sidecar in the agent pod (simplest), or the MCP
streamable-HTTP transport as its own Service if the agent runtime is a
separate Deployment. The default Docker image entrypoint is stdio.

If model inference runs outside the tenancy, that boundary is Korral's
decision and reviewed separately. The MCP server and all StoreLink data
stay inside the tenancy regardless.

## How it gets there

- Duvo's CI builds the container image and pushes it to **Korral's
  Artifact Registry** in Korral's GCP project. The image never lives
  anywhere Korral cannot see it.
- Deploys go through GitOps (Argo CD or Config Sync against a manifest
  repo), or `kubectl apply` of a pinned digest for the pilot.
- Images are **pinned by digest, never by tag**. Rollbacks are exact
  and unambiguous.

A minimal Deployment fragment:

```yaml
spec:
  containers:
    - name: storelink-mcp
      image: <ar-host>/<project>/storelink-mcp@sha256:<digest>
      env:
        - { name: STORELINK_BACKEND,    value: "http" }
        - { name: STORELINK_BASE_URL,   value: "http://storelink.internal" }
        - { name: STORELINK_SECRET_DIR, value: "/etc/storelink/keys" }
      volumeMounts:
        - { name: storelink-keys, mountPath: /etc/storelink/keys, readOnly: true }
  volumes:
    - name: storelink-keys
      csi:
        driver: secrets-store.csi.k8s.io
        readOnly: true
        volumeAttributes:
          secretProviderClass: storelink-keys
```

## How secrets are handled

- Per-store StoreLink keys live in **GCP Secret Manager** in Korral's
  project.
- They reach the pod as a mounted volume — one file per store at
  `/etc/storelink/keys/<store_id>` — via the **Secret Manager CSI driver**
  (or External Secrets). This is the same layout the server's default
  file-based key provider expects, so dev and prod behave identically.
- Korral IT rotates keys weekly in Secret Manager. The CSI driver
  propagates the new value into the mounted file. The server caches keys
  with a short TTL (300 s default) and force-reloads on a `401`, so the
  **rotation lands live with no restart**.
- Keys are **never baked into the image** (`.dockerignore` excludes the
  secrets directory) and **never logged** (debug events record store IDs
  and StoreLink paths, never key values).
- **Workload Identity** binds the pod's Kubernetes service account to a
  GCP service account with **read-only** access to exactly the StoreLink
  secrets. Least privilege.

## Who owns what

| Responsibility | Duvo | Korral IT |
|---|:-:|:-:|
| Application code + container image | ✓ | |
| CI pipeline (build, test, push) | ✓ | |
| Manifests in our `manifests/` repo | ✓ | |
| On-call for the MCP server + agent | ✓ | |
| GKE cluster + namespace | | ✓ |
| VPC + NetworkPolicy | | ✓ |
| Secret Manager + the weekly rotation | | ✓ |
| Artifact Registry namespace | | ✓ |
| GitOps mechanism that applies manifests | | ✓ |

The handshake is the **manifest + a pinned digest**. Duvo proposes a
version; Korral's GitOps (or a Korral-approved deploy service account)
applies it. Duvo never needs standing cluster-admin in Korral's project.

## Shipping a fix at 11pm

1. **Diagnose.** The FDE finds the issue via the structured debug stream
   in Korral's Cloud Logging — grep the correlation ID from the failing
   action; every upstream call and outcome is on the same ID.
2. **Patch + build.** Push the fix. CI runs the e2e harness and pushes a
   new image digest to Korral's Artifact Registry.
3. **Roll out.** Bump the digest in the manifest repo (GitOps applies),
   or `kubectl set image` with the new digest for the pilot. Rolling
   update, readiness-gated, no downtime.
4. **Roll back, if needed.** Revert to the previous digest. Because we
   pin digests and never mutate tags, "the last good version" is always
   a known, exact artifact — recoverable in under a minute.

For the pilot, please consider a pre-approved deploy service account that
lets Duvo's on-call apply a digest bump after-hours **without** a human
approver, scoped strictly to image-digest changes. This is the difference
between a 15-minute fix and a 4-hour fix.

## Day-1 confirmations from Korral IT

Please confirm or provide each of the following before go-live:

1. **StoreLink endpoint.** Exact internal base URL + DNS, and that the
   `duvo-agent` namespace's NetworkPolicy is configured to reach it and
   only it.
2. **Secret Manager layout.** Secret naming per store, owner of the
   weekly rotation, and that the CSI sync interval is shorter than our
   server's key cache TTL (300 s default) so rotations land promptly.
3. **Inference boundary.** Where the agent's model inference runs. If
   outside the tenancy, what data crosses the boundary, and confirmation
   that StoreLink data does not. If that's unacceptable, we'll need an
   in-tenancy inference plan.
4. **Artifact Registry + deploy access.** Which AR repository to push to;
   the GitOps mechanism or deploy service account to use; and the
   after-hours emergency path described above.
5. **Log retention + PII.** Retention period for the audit log, and the
   destination (mounted PV vs Cloud Logging sink). Confirmation that our
   log fields (store IDs, SKUs, quantities — no personal data) meet
   Korral's policy.
6. **Pilot store scope.** Which store IDs are in scope, so we provision
   exactly those keys and configure `STORELINK_STORES` accordingly.
7. **StoreLink idempotency.** Confirmation that the replenishment
   endpoint honours the `Idempotency-Key` header, or the dedup window we
   should target instead.

## Container artifacts

Two images are built at the repository root:

```bash
docker build -t storelink-mcp -f Dockerfile .            # the MCP server
docker build -t storelink-mcp-webui -f Dockerfile.webui .  # the read-only web UI
```

The server image is based on `python:3.12-slim`, installs dependencies from the
committed `uv.lock`, and its entrypoint is the `storelink-mcp` console script
(stdio transport). It reads per-store keys from `/etc/storelink/keys/<id>` and,
by default, writes `events.db` and `audit.log` under `/data` — mount a volume
(or PV) there for on-disk retention alongside Cloud Logging.

A `docker-compose.yml` brings both images up locally against the stub backend.
The server runs over the streamable-HTTP transport (`STORELINK_TRANSPORT=
streamable-http`) so a client can connect to `http://localhost:8080/mcp` and its
real traffic is captured into the shared events store; the web UI reads it live:

```bash
docker compose up -d --build      # MCP: localhost:8080/mcp  ·  web UI: localhost:8787
```

**Production hardening (recommended before GA):** run the pod with a non-root
`securityContext` (`runAsNonRoot: true`, a fixed `runAsUser`/`fsGroup` so the
CSI key mount stays readable) and `readOnlyRootFilesystem: true` with only the
data volume writable. See "Open items" below.

## Deploying to Korral's GCP tenancy

A concrete first-deploy runbook. Replace `REGION`, `PROJECT`, and the digest
placeholders with Korral's values. All steps run against Korral's project; the
image never leaves the tenancy.

**1. Build and push to Korral's Artifact Registry.** From Duvo CI (authenticated
to Korral's project):

```bash
gcloud auth configure-docker REGION-docker.pkg.dev
docker build -t REGION-docker.pkg.dev/PROJECT/duvo/storelink-mcp:$GIT_SHA -f Dockerfile .
docker push   REGION-docker.pkg.dev/PROJECT/duvo/storelink-mcp:$GIT_SHA
# Capture the immutable digest — deploys pin this, never the tag:
DIGEST=$(gcloud artifacts docker images describe \
  REGION-docker.pkg.dev/PROJECT/duvo/storelink-mcp:$GIT_SHA --format='value(image_summary.digest)')
```

**2. Namespace + egress lock-down.** Create `duvo-agent` and a NetworkPolicy that
allows egress only to StoreLink's internal address (constraint #2's enforcement
point):

```bash
kubectl create namespace duvo-agent
kubectl apply -n duvo-agent -f manifests/networkpolicy-storelink-only.yaml
```

**3. Secrets via Secret Manager + CSI + Workload Identity.** Korral IT holds the
per-store keys in Secret Manager. Bind the pod's KSA to a GCP SA with read-only
access to only those secrets, and expose them as files:

```bash
gcloud iam service-accounts add-iam-policy-binding \
  storelink-reader@PROJECT.iam.gserviceaccount.com \
  --role roles/iam.workloadIdentityUser \
  --member "serviceAccount:PROJECT.svc.id.goog[duvo-agent/storelink-mcp]"
kubectl apply -n duvo-agent -f manifests/secretproviderclass-storelink-keys.yaml
```

The `SecretProviderClass` mounts each store's secret to
`/etc/storelink/keys/<id>` — the exact layout the file-based key provider expects.

**4. Deploy, pinned by digest.**

```bash
kubectl -n duvo-agent set image deployment/storelink-mcp \
  storelink-mcp=REGION-docker.pkg.dev/PROJECT/duvo/storelink-mcp@$DIGEST
# or, under GitOps: commit the digest to the manifest repo and let Argo/Config Sync apply it.
```

Set on the Deployment: `STORELINK_BACKEND=http`,
`STORELINK_BASE_URL=<StoreLink internal URL>`, `STORELINK_STORES=<pilot ids>`,
and `STORELINK_SECRET_DIR=/etc/storelink/keys`.

**5. Verify.** Confirm the pod is `Ready`, then trace one action end-to-end in
Cloud Logging by its correlation id:

```bash
kubectl -n duvo-agent logs deploy/storelink-mcp | head
gcloud logging read 'resource.type=k8s_container AND jsonPayload.cid="<cid>"' --limit 50
```

**6. Update / rollback.** Ship a fix by bumping the digest (step 4). Roll back by
setting the image back to the previous digest — exact and instant, because tags
are never mutated.

## Open items before GA

The pilot artifacts are intentionally lean. Before general availability we'd
close out:

- **Events retention.** `STORELINK_RETENTION_DAYS` and `retention.py` define the
  policy, but pruning is not yet wired to a schedule. Add a Kubernetes CronJob
  that runs the prune nightly so the local `events.db` lens stays bounded. (The
  durable record is Cloud Logging; the SQLite store is the local lens only.)
- **Non-root + read-only rootfs.** Ship the pod with a non-root `securityContext`
  and a read-only root filesystem (see "Production hardening" above).
- **Transport hardening.** If the agent runtime is a separate Deployment, run the
  MCP HTTP transport behind a namespace-internal Service with mTLS.
- **Web UI access.** The UI is read-only but unauthenticated; put it behind
  Korral SSO / IAP before exposing it beyond the namespace.