# Worker egress allow-list + credential injection at a proxy (DESIGN)

Status: **PROPOSED — awaiting owner OK** (issue #256). Nothing in this note is enforced.
The only code that ships with it is `coxd/egress.py` (pure policy: mode parsing,
allow-list matching, the `egress_blocked` event shape) and its test. No proxy, no
firewall rule, no sandbox/compose/Dockerfile change. No slice below is `coxd-ready`
until the owner accepts or amends this note.

## 1. Problem and threat model

Workers run inside the coxd container as an unprivileged uid (`COXD_WORKER_USER`,
`coxd/sandbox.py`). `coxd/envscrub.py` already keeps GitHub/Telegram/deployer secrets
out of their environment, and the PII gate and sacred paths guard what lands. What is
**not** limited today is *where a worker process can connect*. A prompt-injected or
compromised worker (malicious dependency postinstall, poisoned issue text, hostile web
page it fetched) can:

1. exfiltrate the repo, the task brief, or any credential it can reach (the model
   token the SDK session needs is the main one) to an arbitrary host;
2. pull and execute arbitrary code from anywhere;
3. reach internal services on the coxd Docker/LAN networks (SSRF-style).

Goal: default-deny outbound for worker uids, allow only what a task legitimately
needs, and make credentials unusable outside their intended hosts. Non-goals: stopping
a worker from abusing an *allowed* host (e.g. pushing data into a GitHub gist via the
GitHub API), defending against root in the container, and TLS inspection of content.

## 2. Architecture options

| # | Option | Pros | Cons |
|---|--------|------|------|
| A | **Forward proxy in coxd + kernel rule per worker uid (recommended)** | Small. Host-level allow-list with no TLS interception. Kernel rule makes it non-bypassable. Fits the existing "unprivileged uid in one container" model. | Needs `NET_ADMIN` (nft) in the coxd container, or an init step on the host. Host (SNI/CONNECT) granularity only. |
| B | Proxy env vars only (`HTTPS_PROXY`…) | Trivial. | Advisory: any raw socket or a tool that ignores the variables bypasses it. Fine for **observe**, never for enforce. |
| C | Separate network namespace/container per worker with only a proxy route | Strongest isolation, no uid-match rules. | Largest change: worktree mounts, SDK session transport and the Docker socket story all move. Revisit if A proves leaky. |
| D | Docker `internal: true` network + sidecar proxy (like `deployer-internal`) | Uses an existing compose pattern. | Workers share coxd's container today; this is C in disguise. |

**Recommendation: B for the observe phase, A for enforce.** In A:

- `coxd` runs a CONNECT/HTTP forward proxy as a *different* uid from the workers,
  listening on `127.0.0.1:<port>`.
- `sandbox.wrap()` / `cache_env()` set `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY` (and
  `NO_PROXY=127.0.0.1,localhost`) for the worker.
- An nft table matches `meta skuid <worker>` and **accepts only loopback to the proxy
  port; everything else is dropped** (including UDP/53, ICMP, IPv6). The observe phase
  installs the table with `log` + `accept` instead of `drop`, or skips it.
- Workers **cannot resolve DNS themselves** (port 53 is dropped for their uid). The
  proxy resolves the name, which closes DNS tunnelling and stops a worker from
  connecting to an IP literal it resolved elsewhere (IP-literal CONNECTs are denied
  unless the literal is itself listed).
- The proxy connects to the **resolved address and rejects loopback, link-local,
  RFC1918 and the cloud-metadata range** even for an allowed name (anti-SSRF /
  DNS-rebinding), so an allow-listed hostname can never be pointed at an internal
  service.

## 3. Modes and logging

`COXD_EGRESS_MODE` (global) with a per-repo override `egress_mode` in the registry
entry (`coxd/registry.py`), both parsed by `egress.parse_mode`:

| Mode | Behaviour |
|------|-----------|
| `off` | No proxy decisions, nothing logged. |
| `observe` | Everything is allowed. A non-listed destination appends a task event `egress_blocked` with `blocked: false` (a *would-block*). |
| `enforce` | A non-listed destination is refused (HTTP 403 to CONNECT) and logged with `blocked: true`. |

An unrecognised value falls back to **observe** — a typo must neither silently disable
the policy nor suddenly break every task.

Event: `store.append_event(task_id, "egress_blocked", {host, port, mode, blocked})`.
Only host, port, mode and the outcome are recorded — **never a URL, path, query or
header**, since those can carry credentials. The proxy deduplicates per
(task, host, port) so a retry loop cannot flood the events table.

## 4. Credentials injected at the proxy

Today the worker's SDK session holds the model credential. Target state: the worker
sees only placeholders (`ANTHROPIC_API_KEY=cox-placeholder-<id>`, a placeholder
`GH_TOKEN`) and the proxy substitutes the real value **only when the destination host is
the one the credential belongs to** (`api.anthropic.com`; `github.com`/`api.github.com`
for git/gh). A placeholder sent anywhere else is never expanded, so a leaked
placeholder is worthless.

The hard part is HTTPS. The proxy only sees a CONNECT tunnel and cannot edit headers
inside it. Options:

1. **MITM with a per-deployment CA** for the credentialed hosts only. The worker's
   trust store (`SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS`, `REQUESTS_CA_BUNDLE`, git's
   `http.sslCAInfo`) is extended with the CA; every other host is tunnelled untouched.
   *Risk:* the CA private key becomes a high-value secret held by coxd; the CA must be
   name-constrained to the few credentialed hosts. **Owner decision needed.**
2. **Plain-HTTP hop to a coxd-local credentialed gateway**: the worker is pointed at a
   loopback URL (via `ANTHROPIC_BASE_URL`) and the gateway adds the header and
   re-originates TLS. No CA, but only works for clients with a configurable base URL
   (the Anthropic SDK has one; `git`/`gh` do not, though git can use a credential
   helper that talks to coxd).
3. **Status quo for a host** — leave a credential in the worker env for hosts where
   neither of the above is workable, documented per host.

Recommendation: 2 for the model API (smallest change, no CA), a git credential helper
that asks coxd for a short-lived token for GitHub, and defer 1 until a host needs it.
Slice (d) comes **after** observe/enforce — the allow-list alone already removes
exfiltration to arbitrary hosts.

## 5. Default allow-list

Global (`egress.DEFAULT_ALLOW`):

| Purpose | Hosts |
|---------|-------|
| Model API | `api.anthropic.com` |
| GitHub | `github.com`, `api.github.com`, `codeload.github.com`, `objects.githubusercontent.com` |

Registries are per repo, selected by ecosystem (`egress.ECOSYSTEM_HOSTS`), configured
as `egress_ecosystems: [...]` plus free-form `egress_allow: [...]` (exact host or
`*.suffix`; the wildcard matches subdomains, never the apex or a look-alike) in the
repo's registry entry:

| Ecosystem key | Hosts |
|---------------|-------|
| `npm` (npm/pnpm) | `registry.npmjs.org` |
| `yarn` | `registry.yarnpkg.com`, `registry.npmjs.org` |
| `pypi` (pip/uv) | `pypi.org`, `files.pythonhosted.org` |

Ports: the proxy tunnels only 443 (and 80 for plain-HTTP registries that need it); the
host match does not depend on the port.

### Per-repo allow-list (draft — owner to confirm)

Derived from the scout in `coxd/registry.py` (lockfile → package manager) and the repos
named in `docs/DECISIONS.md`. Anything not knowable from the manifests is marked
"observe will tell us".

| Repo | Ecosystems | Extra hosts | Notes |
|------|-----------|-------------|-------|
| MoneyPulse | npm/pnpm, pypi | — | Observe will tell us about telemetry/font CDNs hit by the build. |
| AuraTutor | pnpm, pypi | observe will tell us | Pedagogy features may call hosted model/TTS APIs; expected to be mocked in the gate. |
| DocuPulse | pnpm/npm, pypi | observe will tell us | Onboarding pending (roadmap). |
| HA (home-assistant) | pypi | observe will tell us | Integration tests may need only `pypi.org`/`files.pythonhosted.org`. |
| coxswain itself | pypi | — | `pip install -e .[dev]`. |

Anything missing fails closed in enforce, which is exactly what the observe week is
for. Hosts that only an install step needs (`worktree.provision`) could later move to a
short-lived "provision" allow-list that is wider than the "working" one, because install
scripts are the highest-risk step.

## 6. Rollout

1. **Merge the design + `coxd/egress.py`** (this PR). No behaviour change.
2. **Observe, 7 days.** Proxy + env wiring ship with mode `observe` globally. Every
   non-listed destination is logged as a would-block. Nothing breaks.
3. **Review** the blocked-host list daily (board/digest view, slice f). For each host:
   add it to the repo's allow-list if legitimate, otherwise record why it is not.
4. **Exit criteria for enforce, per repo:** ≥7 consecutive days observed with at least
   N tasks (suggest 10) and **zero un-triaged would-blocks in the last 3 days**; the nft
   smoke test passes; a deliberate probe from a worker to a non-listed host is blocked
   and logged on a canary repo.
5. **Enforce one repo at a time** (canary first: coxswain itself), via registry
   `egress_mode: enforce`. Keep the others in observe.
6. **Rollback:** set `egress_mode: observe` (registry edit, effective on the next task)
   or `COXD_EGRESS_MODE=off`; removing the nft table restores the old behaviour.

### Failure modes

| Failure | observe | enforce |
|---------|---------|---------|
| Proxy down/unreachable | Tasks proceed with no egress logging (fail-open); coxd raises a ping. | Fail **closed**: the worker's only route is the proxy, so connects fail. A health check pings and refuses to start new tasks while the proxy is down. |
| Allow-list config unreadable | Fall back to `DEFAULT_ALLOW`, mode `observe`. | Fall back to `DEFAULT_ALLOW`, keep `enforce`. |
| Event write fails | Never blocks the connection; the proxy logs to stderr. | Same. |

## 7. Follow-up slices (each small enough to label `coxd-ready` once approved)

- **(a)** Proxy daemon, observe mode only, emitting `egress_blocked` events via
  `egress.record`. No worker wiring yet.
- **(b)** Worker env wiring in `sandbox.wrap()`/`cache_env()` (proxy vars, `NO_PROXY`).
- **(c)** nft uid rules + a `deploy/smoke-sandbox.sh` assertion (worker uid cannot
  connect directly or resolve DNS; proxy uid can); compose `cap_add: NET_ADMIN`.
- **(d)** Credential placeholders: model-API gateway first, git credential helper next.
  MITM CA only if the owner chooses it.
- **(e)** Per-repo `egress_mode`/`egress_ecosystems`/`egress_allow` in the registry and
  the enforce flip.
- **(f)** Board/digest view of blocked hosts per repo with an "add to allow-list" action
  (owner-only, like the auto-merge approval).

## 8. Open questions for the owner

1. Is `NET_ADMIN` in the coxd container acceptable for the nft rules, or should the
   rules be applied on the NAS host (outside the container)?
2. Credential injection: gateway + helper (recommended) or the MITM CA?
3. Is the draft per-repo table right; does any repo legitimately need a non-registry
   service (hosted DB, SaaS API) during its gate?
4. Should dependency install (`provision`) get its own wider-but-still-listed phase?
5. Is 7 days / 10 tasks / 3 clean days the right enforce gate?

## 9. What is implemented in this change

`coxd/egress.py`: `parse_mode`, `normalize_host`, `allow_for`, `host_allowed`,
`decide`, `event_data`, `record`. Pure and import-light (the store is imported lazily
in `record`); no listener, no caller in coxd yet. `coxd/test_egress.py` covers: listed
host allowed with no event; non-listed host blocked with exactly one event in enforce;
observe allows but logs a would-block; `off` logs nothing; wildcard and look-alike
matching; case/trailing-dot/port normalisation; per-repo extension without mutating the
defaults; unknown mode → observe; the event payload carries no URL/credential fields.
