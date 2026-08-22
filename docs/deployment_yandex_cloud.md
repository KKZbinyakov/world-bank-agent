# Yandex Cloud Compute VM deployment

The supported production backend runs the WB Insight Tool API as one Docker
container on one Compute Cloud VM. Managed ClickHouse remains private.

```text
temporary validation                         future ingress
API client                                   API Gateway
    | restricted public TCP 8000                 | private HTTP integration
    v                                            v
                  Compute VM: wb-tool-api-vm
                              |
                              | private VPC TCP 8123
                              v
             Managed ClickHouse: wb-insight-ch-dev-v2
```

The VM design is used because it is the architecture that passed end-to-end
validation, including private ClickHouse connectivity, the complete Tool API,
dataset counts, and denial of DDL. An earlier private Serverless Container path
timed out after its customer-controlled configuration had been audited. That
attempt is historical context only; it is not the recommended backend design.

## Deployment contract

The deployment creates or reuses these named resources:

- one non-preemptible `wb-tool-api-vm` in the application subnet;
- one `wb-tool-api-vm-sg` security group;
- the existing `wb-tool-api-runtime` service account;
- the existing `wb-insight-registry` Container Registry;
- the existing `wb-insight-ch-dev-v2` Managed ClickHouse cluster;
- the existing ClickHouse security group.

The default VM plan is deliberately small: Ubuntu 24.04 LTS x86_64,
`standard-v3`, 2 vCPU, 2 GiB RAM, 20% core fraction, and a 20 GiB
`network-hdd` boot disk. It has one temporary public IPv4 address for restricted
validation and is not preemptible. Review current prices and quota before
creating it; increase CPU or memory only after measuring a need.

Deployment inputs use placeholders. Never put credentials into a command,
template, shell history, repository file, or regular VM metadata value.

```powershell
.\scripts\cloud\deploy_vm.ps1 `
  -ExpectedCloudId '<cloud-id>' `
  -ExpectedFolderId '<folder-id>' `
  -ImageUri 'cr.yandex/<registry-id>/wb-tool-api:<40-character-git-sha>' `
  -ValidationCidr '<temporary-caller-ip>/32' `
  -ClickHouseHost '<private-clickhouse-fqdn>' `
  -LockboxSecretId '<secret-id>' `
  -LockboxVersionId '<secret-version-id>' `
  -LockboxKey '<password-entry-key>' `
  -PlanOnly
```

`-PlanOnly` resolves and audits the live dependencies and prints the exact
billable plan without changing cloud resources. After reviewing it, repeat the
command without `-PlanOnly`. Supply `-AdminCidr '<admin-ip>/32'` only when SSH is
actually required. The deployer validates the configured cloud and folder,
rejects ambiguous or duplicate named resources, polls asynchronous operations,
and writes generated cloud-init and non-secret state under
`%USERPROFILE%\.wb-insight\vm-deployment`, outside Git.

The image argument must be immutable: either a `sha256` digest reference or a
tag containing the complete 40-character Git commit. A floating tag such as
`latest` is rejected. The deployment does not build or push images.

## Network and security groups

The VM and ClickHouse host belong to the same VPC. The VM security group has:

- egress to `0.0.0.0/0`, needed for cloud APIs, Lockbox, Container Registry,
  and package/image retrieval;
- ingress TCP 8000 from one caller-supplied validation CIDR;
- ingress TCP 8000 from the reserved API Gateway range `198.19.0.0/16`;
- optional ingress TCP 22 from one explicitly supplied admin CIDR.

There is no public `0.0.0.0/0` ingress rule. Remove the temporary caller and SSH
rules when validation or administration ends.

The ClickHouse security group allows TCP 8123 only from the application subnet
CIDR. This is the documented narrow fallback when an SG-to-SG reference is not
used. The ClickHouse host has no public IP and the API uses its private FQDN.

## Runtime identity and database permissions

The VM is attached to `wb-tool-api-runtime`. It obtains short-lived IAM tokens
from the Compute metadata endpoint with the `Metadata-Flavor: Google` header;
there is no authorized-key JSON file on disk. The service account needs only:

- permission to pull images from the specific Container Registry;
- permission to read payloads from the specific Lockbox secret.

The application connects to database `wb_insight` as `wb_tool_api_v2` on private
HTTP port 8123. That ClickHouse user is restricted to the application database
with `readonly=2` and `allow_ddl=false`. The first setting permits driver/session
negotiation while the second, together with read-only mode, rejects DDL and
writes.

## Bootstrap and lifecycle

Repository-controlled deployment assets are under `deploy/vm/`:

- `cloud-init.yaml.tpl` installs CA certificates, curl, Docker, and jq, writes
  the runtime files, and enables the systemd unit;
- `bootstrap.sh` gets a metadata IAM token, logs in to `cr.yandex` through
  standard input, pulls the immutable image, reads one exact Lockbox version and
  key in memory, and launches `wb-tool-api`;
- `wb-tool-api.service` re-runs bootstrap safely after boot or failure.

`/etc/wb-tool-api/runtime.conf` is root-owned and contains only non-secret
resource identifiers: image URI, private ClickHouse host, `wb_tool_api_v2`, and
the Lockbox secret/version/key selectors. The password is fetched during every
bootstrap, passed directly to the container environment, and cleared from shell
variables. The script does not echo the IAM token, Lockbox payload, or password.

The container binds host port 8000, uses `--restart=always`, and runs with:

```text
PORT=8000
APP_ENV=prod
LOG_LEVEL=INFO
API_HOST=0.0.0.0
API_DOCS_ENABLED=false
MARTS_CONFIG_PATH=/app/configs/marts.yaml
CLICKHOUSE_PORT=8123
CLICKHOUSE_DATABASE=wb_insight
CLICKHOUSE_SECURE=false
```

`CLICKHOUSE_HOST`, `CLICKHOUSE_USER`, the immutable image URI, and Lockbox
selectors come from the non-secret runtime configuration. The password does not.

Useful VM-local checks are:

```bash
sudo systemctl status wb-tool-api.service --no-pager
sudo docker ps --filter name=wb-tool-api
curl --fail --silent http://127.0.0.1:8000/health/live
curl --fail --silent http://127.0.0.1:8000/health/ready
```

Inspect logs with `journalctl -u wb-tool-api.service` and `docker logs
wb-tool-api`, but do not paste unreviewed logs into tickets or commits.

## Validation

From the one permitted caller CIDR, run the complete unauthenticated validation
suite against the temporary VM public endpoint:

```powershell
$env:WB_TOOL_API_URL = 'http://<temporary-vm-public-ip>:8000'
$env:WB_EXPECTED_RUN_ID = '20260815T124735Z_51798c06'
.\.venv\Scripts\python.exe .\scripts\cloud\smoke_test_vm.py
```

The smoke test requires HTTP 200, a request ID, and core response semantics for
liveness, readiness, current-run metadata, country and indicator search,
timeseries, country snapshot, trend, country comparison, correlation, and data
quality. It also proves that both `gdp_per_capita_current_usd` and canonical
metric key `2:NY.GDP.PCAP.CD` resolve to the same non-empty GDP series and that
evidence refers to the expected run.

The validated dataset contract is:

| Check | Expected value |
| --- | ---: |
| Run ID | `20260815T124735Z_51798c06` |
| Countries | 50 |
| Analytical indicators | 50 |
| Observations | 61,500 |
| Wide rows | 1,250 |
| Metric catalog rows | 50 |
| Year range | 2000–2024 |

The current-run endpoint validates countries, indicators, observations, and the
year range. Validate wide-row and metric-catalog counts directly with a
read-only database query from an administrative path; they are not public API
fields.

As a separate security gate, execute a one-off Python command inside the app
container using its existing runtime connection settings and attempt to create
one uniquely named test table. Run no DDL through the public API. Success means
ClickHouse rejects the statement for `wb_tool_api_v2`. If the table is
unexpectedly created, drop only that exact table with a separately controlled
loader identity, stop deployment, and treat it as a security failure.

## Redeploy, rollback, and recovery

For a new VM, use `deploy_vm.ps1` and an immutable image reference. Re-running
the same command is idempotent: it reuses the single named VM and security group,
validates their network/service-account contract, and does not create a
duplicate. Cloud-init performs first-boot installation.

For an already bootstrapped VM, deploy or roll back without rebuilding:

1. select the desired immutable image URI;
2. update only the non-secret `WB_IMAGE_URI` entry in the root-owned
   `/etc/wb-tool-api/runtime.conf` through the restricted admin path;
3. run `sudo systemctl restart wb-tool-api.service`;
4. require both local health checks and the complete external smoke test;
5. if validation fails, restore the previous immutable URI and restart once.

The bootstrap pulls the target before replacing the running container. Do not
delete the VM, replacement ClickHouse cluster, registry, Lockbox secret, or
service account as part of an application rollback. Keep prior immutable images
until the rollback window closes.

## Security hardening

- Keep ClickHouse public access disabled and preserve TCP 8123 as VPC-only.
- Keep `wb_tool_api_v2` read-only and re-test DDL denial after permission changes.
- Pin the exact Lockbox version and rotate by changing the non-secret selector.
- Never store a password, token, payload, `.env`, credential file, or private key
  in Git, cloud-init, VM metadata, command history, or deployment state.
- Restrict validation and SSH CIDRs, then remove temporary ingress promptly.
- Keep production API docs disabled.
- Patch Ubuntu and Docker deliberately; re-run all gates after maintenance.
- Retain bounded Docker logs and review server-side initialization errors without
  exposing storage details in HTTP responses.

## Future API Gateway milestone

API Gateway is a separate, explicitly approved deployment. When approved,
connect it to the VPC and integrate HTTP with the VM private endpoint on port
8000. Validate the gateway before removing the temporary public validation
path. Do not change the VM-to-ClickHouse private 8123 path, and do not make the
VM anonymously reachable from the public internet.
