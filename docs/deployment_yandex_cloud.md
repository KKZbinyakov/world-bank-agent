# Yandex Cloud Compute VM deployment

The production backend runs one WB Insight Tool API Docker container on one
Compute Cloud VM. The accepted database transport is verified HTTPS to the
public endpoint of the existing Managed ClickHouse host.

```text
Client
  | HTTPS + opaque Bearer credential
  v
Yandex API Gateway
  | Cloud Function authorizer (fail closed)
  | private VPC HTTP integration
  v
Compute VM Tool API:8000
  | public egress, TLS/SNI TCP 8443
  v
Managed ClickHouse public host
```

The application still uses the ClickHouse FQDN. Inside the container, Docker
maps that FQDN to a deployment-supplied public ClickHouse IP with `--add-host`.
This avoids VPC split DNS resolving the name to a private address whose
plaintext 8123 path is unusable, while preserving the real FQDN for TLS SNI and
certificate verification.

The Compute VM design is the backend that passed the full Tool API, data-count,
and DDL-denial certification. Earlier private Serverless Container and private
VM-to-ClickHouse 8123 paths are historical implementation context, not the
recommended deployment. The production client entry point is an authenticated
API Gateway attached to the same VPC; direct public VM access on port 8000 is
removed after gateway certification.

## Deployment contract

The deployment creates or reuses:

- exactly one non-preemptible `wb-tool-api-vm`;
- exactly one `wb-tool-api-vm-sg`;
- an existing runtime service account, Container Registry, Lockbox secret,
  replacement Managed ClickHouse cluster, and ClickHouse security group.

The default VM plan is Ubuntu 24.04 LTS x86_64 on `standard-v3`, with 2 vCPU,
2 GiB RAM, 20% core fraction, and a 20 GiB `network-hdd` boot disk. It has one
public IPv4 address for outbound ClickHouse TLS and temporarily restricted API
validation. It is not preemptible. Review current prices and quota before
creation; increase the preset only after measuring a need.

All environment-specific values are parameters. Never put credentials into a
command, template, repository file, or non-secret deployment state.

```powershell
.\scripts\cloud\deploy_vm.ps1 `
  -ExpectedCloudId '<cloud-id>' `
  -ExpectedFolderId '<folder-id>' `
  -ImageUri 'cr.yandex/<registry-id>/wb-tool-api:<40-character-git-sha>' `
  -ImageDigest 'sha256:<64-lowercase-hex-characters>' `
  -ValidationCidr '<temporary-caller-ip>/32' `
  -ClickHouseHost '<clickhouse-fqdn>' `
  -ClickHousePublicIp '<clickhouse-public-ip>' `
  -LockboxSecretId '<secret-id>' `
  -LockboxVersionId '<secret-version-id>' `
  -LockboxKey '<password-entry-key>' `
  -PlanOnly
```

`-PlanOnly` audits dependencies, validates the configured cloud/folder, and
prints the exact billable plan without cloud mutation. After review, repeat
without `-PlanOnly`. Supply `-AdminCidr '<admin-ip>/32'` only when SSH is
explicitly required. The deployer refuses ambiguous named resources or a
duplicate VM and polls each asynchronous operation instead of repeating it.

The image URI must contain either a complete 40-character Git SHA tag or a
sha256 digest reference. `-ImageDigest` independently pins the registry digest.
Bootstrap verifies the pulled repository digest and starts the container by
digest, so a moved tag cannot alter the launched image.

Generated user-data and non-secret state are written below
`%USERPROFILE%\.wb-insight\vm-deployment`, outside Git.

## Network and security groups

The VM security group contains:

- egress to `0.0.0.0/0` for cloud APIs, package/image retrieval, and the
  ClickHouse public TLS endpoint;
- ingress TCP 8000 from one caller-supplied `/32` validation CIDR;
- ingress TCP 8000 from the reserved future API Gateway range
  `198.19.0.0/16`;
- optional ingress TCP 22 from one explicitly supplied admin `/32`.

The ClickHouse security group contains one managed ingress rule on TCP 8443
from the VM's resolved public address `/32`. The deployer derives that source
after the VM exists and never substitutes a laptop or VPN address. It does not
create any world-open ingress rule. Older 8123 rules are outside this deployer's
certified transport contract and are neither required nor removed by it.

Managed ClickHouse public access must already be enabled for the single target
host. The deployer verifies this state and refuses a supplied public IP that
disagrees with a control-plane address when the latter is available.

## TLS and split-DNS handling

Bootstrap downloads the official Yandex Root CA and Intermediate CA over HTTPS,
checks that both are PEM certificates, and installs a root-owned bundle at
`/var/lib/wb-tool-api/YandexCA-bundle.crt`. The bundle is mounted read-only in
the container and exposed through both `SSL_CERT_FILE` and
`REQUESTS_CA_BUNDLE`.

Before changing the running container, bootstrap requires:

1. TCP connectivity to the configured public ClickHouse IP on 8443;
2. `https://<clickhouse-fqdn>:8443/ping` with the Yandex CA bundle;
3. an explicit curl DNS override to the supplied public IP.

Docker then receives `--add-host <clickhouse-fqdn>:<clickhouse-public-ip>`, but
`CLICKHOUSE_HOST` remains the FQDN. `CLICKHOUSE_PORT=8443` and
`CLICKHOUSE_SECURE=true`; certificate validation is never disabled.

## Runtime identity and database permissions

The VM obtains short-lived IAM tokens from the Compute metadata endpoint using
`Metadata-Flavor: Google`. The token is passed to `docker login` through
standard input and is used in memory to retrieve one exact Lockbox
secret/version/key. No service-account key file is created.

The application connects to database `wb_insight` as `wb_tool_api_v2`. That
identity is limited to the application database with:

```text
readonly=2
allow_ddl=false
```

The password is passed only to the Docker container environment and sensitive
shell variables are cleared. Tokens, Lockbox payloads, and passwords are never
written to user-data, runtime configuration, deployment state, or normal logs.

## Bootstrap, systemd, and Docker lifecycle

Repository-controlled assets are under `deploy/vm/`:

- `cloud-init.yaml.tpl` is a cloud-boothook. It installs missing Ubuntu
  dependencies on first boot, writes the current bootstrap, systemd
  unit, and root-only non-secret runtime configuration on every boot, reloads
  systemd, and restarts the existing service deterministically;
- `bootstrap.sh` verifies TLS, retrieves short-lived credentials, pulls and
  verifies the immutable image, and launches `wb-tool-api`;
- `wb-tool-api.service` runs startup followed by the existing `validate-data`
  and `validate-ddl` actions, then emits `bootstrap complete` only when every
  gate succeeds.

The Docker container uses `--restart=always`, bounded JSON logs, and host port
8000. Production settings include:

```text
PORT=8000
APP_ENV=prod
LOG_LEVEL=INFO
API_HOST=0.0.0.0
API_DOCS_ENABLED=false
MARTS_CONFIG_PATH=/app/configs/marts.yaml
CLICKHOUSE_PORT=8443
CLICKHOUSE_DATABASE=wb_insight
CLICKHOUSE_SECURE=true
SSL_CERT_FILE=/etc/ssl/certs/YandexCA-bundle.crt
REQUESTS_CA_BUNDLE=/etc/ssl/certs/YandexCA-bundle.crt
```

The image URI/digest, ClickHouse FQDN/public IP, runtime username, and Lockbox
selectors come from the generated non-secret `runtime.conf`. No live values are
embedded in repository templates.

## Certification and validation

Safe local service checks are:

```bash
sudo systemctl status wb-tool-api.service --no-pager
curl --fail --silent http://127.0.0.1:8000/health/live
curl --fail --silent http://127.0.0.1:8000/health/ready
sudo /usr/local/sbin/wb-tool-api-bootstrap validate-data
sudo /usr/local/sbin/wb-tool-api-bootstrap validate-ddl
```

The systemd console output must contain these sanitized markers in order:

```text
Yandex CA bundle ready
PUBLIC_CLICKHOUSE_TCP_8443=ok
PUBLIC_CLICKHOUSE_TLS=ok
immutable image digest verified
health/live=200
health/ready=200
DATA_COUNTS {...}
DDL_REJECTED reason=readonly
bootstrap complete
```

Serial output may prefix `DATA_COUNTS` with a kernel timestamp or systemd text.
Validate a sanitized captured marker file with:

```powershell
.\.venv\Scripts\python.exe .\scripts\cloud\certification_output.py `
  '<sanitized-serial-markers.txt>'
```

The certified dataset contract is:

| Check | Expected value |
| --- | ---: |
| Run ID | `20260815T124735Z_51798c06` |
| Countries | 50 |
| Analytical indicators | 50 |
| Observations | 61,500 |
| Wide rows | 1,250 |
| Metric catalog rows | 50 |
| Year range | 2000–2024 |

`validate-ddl` sends a uniquely named CREATE TABLE probe through the same
verified transport and runtime credentials. Certification succeeds only when
ClickHouse emits `DDL_REJECTED reason=readonly`; transport and unexpected
database responses remain inconclusive failures. No DDL is exposed through the
Tool API.

When an explicitly restricted temporary public API path is permitted, run the
complete endpoint suite:

```powershell
$env:WB_TOOL_API_URL = 'http://<temporary-vm-public-ip>:8000'
$env:WB_EXPECTED_RUN_ID = '20260815T124735Z_51798c06'
.\.venv\Scripts\python.exe .\scripts\cloud\smoke_test_vm.py
```

It checks liveness, readiness, current-run metadata, every Tool API endpoint,
alias and canonical metric resolution, non-empty timeseries, request IDs, and
evidence run IDs. Do not widen a security group solely to run this optional
external check.

## Authenticated API Gateway

Repository-controlled Gateway assets are under `deploy/api-gateway/` and
`scripts/cloud/`:

- `openapi.yaml` defines only the eleven supported Tool API routes. Every route
  inherits the HTTP Bearer security scheme; there is no anonymous catch-all or
  `/docs` route.
- `authorizer/handler.py` is a small fail-closed Cloud Function handler. It
  reads the expected opaque credential from direct Lockbox secret injection,
  parses the documented API Gateway authorizer event, and compares credentials
  using `hmac.compare_digest` without logging either value.
- `deploy_api_gateway.ps1` creates or uniquely reuses one Gateway, one
  authorizer function and version, one dedicated service account, and one
  dedicated authentication secret and version.
- `smoke_test_api_gateway.py` validates missing, invalid, and valid Bearer
  behavior plus the complete Tool API contract.

The deployment service account receives only `functions.functionInvoker` on
the authorizer function and `lockbox.payloadViewer` on the authentication
secret. The deployment identity receives `iam.serviceAccounts.user` only on
that dedicated service account so it can attach the identity. No folder-wide
editor or administrator role is required by the runtime architecture.

The generated credential contains 32 random bytes, is passed to Lockbox through
standard input, and is never printed, written to state, or placed in a command
argument. The exact secret version/key is injected into
`WB_API_BEARER_TOKEN` when the function version is created. The function has
128 MiB RAM, a three-second timeout, no provisioned instances, and no runtime
Lockbox API call per request.

Plan the deployment first using environment-specific values:

```powershell
.\scripts\cloud\deploy_api_gateway.ps1 `
  -ExpectedCloudId '<cloud-id>' `
  -ExpectedFolderId '<folder-id>' `
  -ExpectedSubjectId '<deployment-user-id>' `
  -BackendBaseUrl 'http://<vm-private-ip>:8000' `
  -PlanOnly
```

After reviewing the plan, remove `-PlanOnly` and add
`-ValidateAndCloseDirectAccess`. The deployer performs four direct function
authorizer probes, waits for authenticated Gateway health, runs the complete
Gateway smoke suite, removes only TCP 8000 client `/32` rules, and runs the
complete smoke suite again. It preserves TCP 22 administration rules, egress,
and `198.19.0.0/16 -> TCP 8000`.

The OpenAPI specification uses deployment variables for the private backend
URL, function ID, and invocation service-account ID. HTTP integrations preserve
the original method, request body, query parameters, content type, and request
headers while explicitly stripping the client `Authorization` header before
forwarding to the VM. Gateway request logging is disabled so Bearer credentials
cannot enter Gateway logs.

Attaching the Gateway to the VPC creates Yandex-managed service subnets from
`198.19.0.0/16`. The network must already contain subnets in every availability
zone. The VM security group permits that reserved range on TCP 8000 and does
not expose the backend to `0.0.0.0/0`.

The successful smoke output must contain HTTP 200 for:

- `GET /health/live`, `/health/ready`, and `/v1/meta/current-run`;
- every POST tool route for country/indicator search, timeseries, snapshot,
  trend, comparison, correlation, and data quality.

It also requires the certified run ID, alias and canonical GDP metric
resolution, non-empty timeseries, request IDs, and preserved evidence run IDs.
Requests with missing or invalid credentials must return HTTP 401 or 403.

Non-secret deployment state is stored outside Git below
`%USERPROFILE%\.wb-insight\api-gateway`. It contains resource and operation IDs,
the Gateway domain, and the secret version/key selector, but never the Bearer
value.

### Gateway rollback

If authorizer or Gateway validation fails before SG cleanup, leave the VM SG
unchanged and correct or roll back only the Gateway specification/function
version. The certified VM backend remains available through its currently
restricted maintenance rule.

If a post-cleanup Gateway regression occurs, first restore the last verified
Gateway specification or authorizer version. Re-adding a temporary client
`/32 -> TCP 8000` rule is an explicitly approved emergency action only; never
open `0.0.0.0/0`, remove the permanent `198.19.0.0/16` rule, or make Gateway
routes anonymous.

## Rollout, rollback, and recovery

For a new VM, `deploy_vm.ps1` supplies the generated boothook during creation.
For an existing VM, use the same plan plus the explicit
`-UpdateExistingVmUserData` switch. The deployer:

1. reads the exact current user-data without printing it;
2. saves and SHA256-verifies a rollback copy outside Git;
3. updates only the `user-data` metadata key with `add-metadata` and
   `--metadata-from-file`;
4. reads it back and verifies both the exact SHA and every non-user-data
   metadata value;
5. automatically restores the saved value if metadata verification fails.

Add `-RestartExistingVm` only after reviewing the generated plan. It is valid
only together with `-UpdateExistingVmUserData` and performs one controlled
restart after metadata verification. Retain the previous image and user-data
backup until the certification window closes.

If transport, health, data, or DDL certification fails, restore the exact saved
user-data with the same individual metadata-key command, verify its SHA, restart
once, and require all rollback-baseline gates. Do not recreate the VM or mutate
ClickHouse, networking, Lockbox, or the service account to roll back an image.

## Security hardening

- Keep the ClickHouse 8443 source limited to the VM public address `/32`.
- Keep TLS verification, the FQDN, and the Yandex CA bundle enabled.
- Keep `wb_tool_api_v2` at `readonly=2` and `allow_ddl=false`.
- Pin both the immutable image URI and its expected registry digest.
- Pin the exact Lockbox version and rotate through its non-secret selector.
- Never store passwords, tokens, payloads, `.env` files, credentials, or keys
  in Git, user-data, command history, or deployment state.
- Remove temporary API/SSH caller rules when their maintenance window ends.
- Keep production API docs disabled.
- Review serial and journal output before sharing it; retain only sanitized
  certification markers.

## Next milestone: Yandex AI Studio

The repository design for the separate Agent Function milestone is documented
in `docs/ai_agent.md`. It uses the Responses API, an explicit local
function-calling loop, the existing authenticated Gateway, and a deterministic
evidence verifier. The future function must not receive direct VM or
ClickHouse access. Its only reused secret is the existing Tool API Bearer
credential, injected from Lockbox at runtime. No AI Studio or Agent Function
resource is created by this deployment.
