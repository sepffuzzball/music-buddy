# MusicBuddy deployment

Kustomize base for running MusicBuddy on Kubernetes, plus examples for Gateway
API, External Secrets, SOPS and Flux image automation (K8S-01 to K8S-06,
PGN-01 to PGN-06).

The base contains no Secret and no credentials. It references a Secret named
`musicbuddy-secrets`; create it with one of the examples or your own secret
delivery tool.

## Layout

```text
deploy/
  kustomization.yaml
  config.yaml          ConfigMap musicbuddy-config
  storage.yaml         PVCs musicbuddy-library and musicbuddy-staging
  web.yaml             Deployment musicbuddy-web (init container migrate + web)
  worker.yaml          Deployment musicbuddy-worker (init container migrate + worker)
  service.yaml         ClusterIP Service musicbuddy, port 80 -> 8080
  ingress.yaml         Ingress for musicbuddy.example.invalid
  examples/
    httproute.yaml     Gateway API HTTPRoute variant of ingress.yaml
    external-secret.yaml
    sops.yaml
    flux.yaml          ImageRepository, ImagePolicy, ImageUpdateAutomation
    servicemonitor.yaml  Prometheus Operator ServiceMonitor for /metrics
    prometheus-rules.yaml  PrometheusRule alerts for MusicBuddy
```

## Image and commands

All containers use `ghcr.io/sepffuzzball/musicbuddy:0.1.0`, matching the image
published by the release workflow. The image entrypoint is `musicbuddy`; the
base sets only `args`:

| Container | args |
| --- | --- |
| init container `migrate` | `migrate` |
| web | `web` |
| worker | `worker` |

Migrations run automatically in the `migrate` init container before the web and
worker processes start (REL-03). The web container exposes port 8080 and probes
`/healthz` (liveness) and `/readyz` (readiness); the Service maps port 80 to
the named `http` port (8080).

The image line carries the Flux policy marker:

```yaml
image: ghcr.io/sepffuzzball/musicbuddy:0.1.0 # {"$imagepolicy": "flux-system:musicbuddy"}
```

## Configuration

Non-secret values live in ConfigMap `musicbuddy-config`:

| Key | Base value | Notes |
| --- | --- | --- |
| `PUBLIC_BASE_URL` | `https://musicbuddy.example.invalid` | Replace with the Pangolin public hostname (PGN-06); also used for TIDAL redirects and iCal links. |
| `PLEX_ADMIN_IDS` | `""` | Comma-separated Plex account IDs. |
| `PLEX_MEMBER_IDS` | `""` | Comma-separated Plex account IDs. |
| `DEMO_MODE` | `"false"` | Uses fakes and makes no live external calls when true. |
| `LIBRARY_PATH` | `/library` | Matches the library volume mount. |
| `STAGING_PATH` | `/staging` | Matches the shared staging volume mount in web and worker. |
| `TRUSTED_PROXY_IPS` | `""` | Comma-separated Pangolin connector IPs/CIDRs trusted for forwarded and identity headers (PGN-05). Empty trusts none. |

The Secret `musicbuddy-secrets` must provide:

| Key | Notes |
| --- | --- |
| `DATABASE_URL` | `postgresql://...` for the provided PostgreSQL database and owning role (K8S-05). |
| `APP_KEY` | Fernet key used to encrypt provider tokens at rest (SEC-01). |
| `BOOTSTRAP_USERNAME` | Local admin created on first start (USR-03). |
| `BOOTSTRAP_PASSWORD` | Password for the bootstrap admin. |

Both values are injected with `envFrom` into the init container and the app
container. Never commit real secrets; the base has no Secret resource.

### Secret examples

- `examples/external-secret.yaml` creates `musicbuddy-secrets` via External
  Secrets Operator using a `ClusterSecretStore` named `cluster-secret-store`.
  Adjust namespace, store and remote keys.
- `examples/sops.yaml` is a SOPS-encrypted Secret with encrypted placeholders.
  Replace the age recipient and values, run `sops -e -i deploy/examples/sops.yaml`,
  then apply it instead of the ExternalSecret. Use either example, not both.

Create the namespace first if you use the examples:

```sh
kubectl create namespace musicbuddy
kubectl apply -n musicbuddy -k deploy
kubectl apply -f deploy/examples/external-secret.yaml   # or sops.yaml
```

## Monitoring

`GET /metrics` exposes build and process metrics plus database-backed
Prometheus families: queue depth (`musicbuddy_jobs`), job durations and
failures, completed downloads and today's tracks/bytes, provider 429 streaks
and block state, link state (`musicbuddy_link_up`), relay outbox, pending
notifications and open review items. Metrics are computed at scrape time with a
15 second per-process cache; a database error sets
`musicbuddy_metrics_scrape_error` to `1` instead of failing the scrape. If
`METRICS_TOKEN` is set in the app configuration, Prometheus must send
`Authorization: Bearer <token>`.

Examples for Prometheus Operator:

- `examples/servicemonitor.yaml` scrapes the web Service `musicbuddy` on port
  `http` at `/metrics` every 30 seconds.
- `examples/prometheus-rules.yaml` defines alerts for `MusicBuddyDown`,
  `TidalBlocked`, `Tidal429Streak`, `JobsFailing`, `QueueStuck` and `LinkDown`,
  plus `MetricsScrapeError`. Adjust the `job="musicbuddy"` selector if your
  ServiceMonitor release relabels jobs.

Apply them alongside the base (adjust namespace and labels first):

```sh
kubectl apply -f deploy/examples/servicemonitor.yaml
kubectl apply -f deploy/examples/prometheus-rules.yaml
```

## Storage, ownership and security

- `musicbuddy-library` is a `ReadWriteMany` PVC mounted at `/library` by web and
  worker and shared read-write with Plex (K8S-02, ARCH-03). It must use an RWX
  storage class (NFS or similar); replace `storageClassName` and size in an
  overlay for your cluster.
- `musicbuddy-staging` is a `ReadWriteMany` PVC mounted read-write at
  `/staging` by both web and worker. History import uploads are written by the
  web pod and processed by the worker pod, and downloads in progress are
  assembled there; it needs an RWX storage class (NFS or similar). Replace its
  storage class and size as needed.
- Both pods run non-root, with a read-only root filesystem, all capabilities
  dropped, `allowPrivilegeEscalation: false`, `seccompProfile: RuntimeDefault`
  and a writable `/tmp` `emptyDir` (SEC-04, K8S-04).
- The default pod security context is UID/GID `1000` with `fsGroup: 1000`.
  **Replace `runAsUser`, `runAsGroup` and `fsGroup` (and the container
  `runAsUser`/`runAsGroup`) in `web.yaml` and `worker.yaml` with the owner
  UID/GID of the shared library** so MusicBuddy can write files that Plex can
  read and Plex can read files MusicBuddy writes (IMG-02). `fsGroupChangePolicy:
  OnRootMismatch` avoids a recursive chown of a large library.
- Worker uses one replica and the `Recreate` strategy so only one scheduler
  leader runs. Web uses `RollingUpdate` and may run 1 to 2 replicas; the base
  starts with 1, scale it in an overlay if needed (K8S-03).
- Requests: web 256 MiB memory, worker 1 GiB memory for ffmpeg. Adjust limits
  in an overlay if needed.

## Networking and Pangolin

The base Ingress uses the reserved host `musicbuddy.example.invalid` and
`ingressClassName: nginx`; replace both for your cluster. Pangolin terminates
TLS (PGN-01). For Gateway API clusters, use `examples/httproute.yaml` instead
of `ingress.yaml` and set its `parentRefs` to your Gateway.

Pangolin publishes the web Service. Plex and Music Assistant should also reach
the Service on the LAN through an internal ingress or LoadBalancer (PGN-02);
the base Service is ClusterIP, so add that exposure in an overlay.

Run Pangolin 1.21.0 or later (PGN-04) and configure Pangolin rules in priority
order:

| Path | Caller | Pangolin rule |
| --- | --- | --- |
| `/hooks/plex/<secret>` | Plex Media Server | Internal Service URL to the web Service; add a bypass rule only if Plex is off-site. |
| `/1/submit-listens`, `/1/validate-token` | Music Assistant and other ListenBrainz clients | Internal Service URL to the web Service. |
| `/calendar.ics` | Phone calendar apps | Bypass auth; the per-user token is in the URL. |
| `/auth/tidal/callback`, Plex sign-in | Person's browser | No bypass; the browser is already signed in to Pangolin. |
| Everything else | Browser | Pangolin auth, then MusicBuddy's own sign-in. |

Every bypassed path checks its own secret or token (PGN-03). Set
`TRUSTED_PROXY_IPS` to the Pangolin connector addresses so forwarded and
identity headers are trusted only from them (PGN-05). Set `PUBLIC_BASE_URL` to
the public hostname (PGN-06).

## Flux fleet setup

Flux image automation uses the `image.toolkit.fluxcd.io/v1` API and requires
Flux 2.7 or later. It belongs in the fleet repository, not here. Copy or adapt
`examples/flux.yaml`:

1. `ImageRepository musicbuddy` scans `ghcr.io/sepffuzzball/musicbuddy` every
   5 minutes. Make the GHCR package public or add an image pull secret (CI-06).
2. `ImagePolicy musicbuddy` filters to full `X.Y.Z` tags only with
   `filterTags.pattern: '^[0-9]+\.[0-9]+\.[0-9]+$'` (so `X.Y` and `latest` are
   never selected), then selects the newest semver matching `>=0.1.0`.
3. `ImageUpdateAutomation musicbuddy-automation` checks out the fleet repo and
   rewrites the tag on the lines marked with
   `# {"$imagepolicy": "flux-system:musicbuddy"}`. It commits and pushes to the
   configured branch using the constant message
   `chore: update MusicBuddy image`. Set `git.checkout.ref`, `git.push.branch`
   and `update.path` (for example `./clusters/production`) to the location of
   the MusicBuddy Kustomization in your fleet repo.

A merge to `main` produces the next tag and image; Flux detects it and commits
the new tag to the fleet repo. The marker is present on the web, worker and
migration init container image lines, so all update together.

## Offline verification

No cluster access is required to render the base:

```sh
kubectl kustomize deploy
```

Rendered manifests can be linted or schema-checked in CI with `kubeconform` or
`kubectl apply --dry-run=client` against a local file. The examples are
standalone and are not included in the base.
