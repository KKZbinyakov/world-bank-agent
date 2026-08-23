"""Static safety and reproducibility contracts for the Compute VM deployment."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ROOT / "deploy" / "vm" / "bootstrap.sh"
CLOUD_INIT = ROOT / "deploy" / "vm" / "cloud-init.yaml.tpl"
SYSTEMD_SERVICE = ROOT / "deploy" / "vm" / "wb-tool-api.service"
DEPLOY_SCRIPT = ROOT / "scripts" / "cloud" / "deploy_vm.ps1"
INVENTORY_SCRIPT = ROOT / "scripts" / "cloud" / "inventory.ps1"
SMOKE_TEST = ROOT / "scripts" / "cloud" / "smoke_test_vm.py"
CERTIFICATION_OUTPUT = ROOT / "scripts" / "cloud" / "certification_output.py"
DEPLOYMENT_DOC = ROOT / "docs" / "deployment_yandex_cloud.md"

DEPLOYMENT_ASSETS = (
    BOOTSTRAP,
    CLOUD_INIT,
    SYSTEMD_SERVICE,
    DEPLOY_SCRIPT,
    INVENTORY_SCRIPT,
    SMOKE_TEST,
    CERTIFICATION_OUTPUT,
    DEPLOYMENT_DOC,
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_deployment_assets_do_not_contain_secret_or_environment_literals() -> None:
    combined = "\n".join(_read(path) for path in DEPLOYMENT_ASSETS)
    prohibited_patterns = {
        "private key": r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
        "literal bearer token": r"Authorization:\s*Bearer\s+(?![$<{])[A-Za-z0-9_.-]{12,}",
        "literal ClickHouse password": (
            r"CLICKHOUSE_PASSWORD\s*=\s*(?![\"']?[$<{_])[\"']?[A-Za-z0-9_.-]{8,}"
        ),
        "live Yandex resource ID": r"\b(?:aje|bba|c9q|crp|e6q|e9b|enp)[a-z0-9]{12,}\b",
    }
    for label, pattern in prohibited_patterns.items():
        assert re.search(pattern, combined, flags=re.IGNORECASE) is None, label


def test_cloud_init_installs_runtime_and_starts_systemd_service() -> None:
    cloud_init = _read(CLOUD_INIT)
    assert cloud_init.startswith("#cloud-boothook")
    for package in ("ca-certificates", "curl", "docker.io", "jq"):
        assert package in cloud_init
    assert "__BOOTSTRAP_BASE64__" in cloud_init
    assert "__SERVICE_BASE64__" in cloud_init
    assert "__RUNTIME_CONFIG_BASE64__" in cloud_init
    assert "systemctl daemon-reload" in cloud_init
    assert "systemctl restart wb-tool-api.service" in cloud_init


def test_ingress_rules_never_use_world_open_cidr() -> None:
    deploy_script = _read(DEPLOY_SCRIPT)
    lines = deploy_script.splitlines()
    ingress_indexes = [index for index, line in enumerate(lines) if "-Direction ingress" in line]
    assert ingress_indexes
    for index in ingress_indexes:
        rule_tail = "\n".join(lines[index : index + 10])
        assert "0.0.0.0/0" not in rule_tail

    assert 'if ($Cidr -eq "0.0.0.0/0")' in deploy_script
    assert "-Cidr $ValidationCidr" in deploy_script
    assert "-Cidr $AdminCidr" in deploy_script
    assert "198.19.0.0/16" in deploy_script
    assert deploy_script.count("Assert-NoWorldOpenIngress -SecurityGroup") >= 2


def test_application_and_clickhouse_ports_are_fixed_by_contract() -> None:
    bootstrap = _read(BOOTSTRAP)
    deploy_script = _read(DEPLOY_SCRIPT)
    assert "--publish 8000:8000" in bootstrap
    assert "--env PORT=8000" in bootstrap
    assert '--env CLICKHOUSE_PORT="$CLICKHOUSE_PORT"' in bootstrap
    assert '[[ "$CLICKHOUSE_PORT" == "8443" ]]' in bootstrap
    assert "-FromPort 8000" in deploy_script
    assert "-FromPort 8443" in deploy_script
    assert "-Cidr $vmPublicCidr" in deploy_script


def test_runtime_uses_hardened_clickhouse_identity_only() -> None:
    combined = "\n".join(_read(path) for path in DEPLOYMENT_ASSETS)
    assert "wb_tool_api_v2" in combined
    assert re.search(r"\bwb_tool_api\b", combined) is None
    assert "readonly=2" in _read(DEPLOYMENT_DOC)
    assert "allow_ddl=false" in _read(DEPLOYMENT_DOC)


def test_production_api_docs_are_disabled() -> None:
    bootstrap = _read(BOOTSTRAP)
    assert "--env APP_ENV=prod" in bootstrap
    assert "--env API_DOCS_ENABLED=false" in bootstrap


def test_deployer_requires_an_immutable_registry_image() -> None:
    deploy_script = _read(DEPLOY_SCRIPT)
    assert "[string]$ImageUri" in deploy_script
    assert "@sha256:[0-9a-f]{64}" in deploy_script
    assert ":[0-9a-f]{40}" in deploy_script
    assert "WB_IMAGE_URI=$ImageUri" in deploy_script
    assert "[string]$ImageDigest" in deploy_script
    assert "WB_IMAGE_DIGEST=$ImageDigest" in deploy_script
    assert "^sha256:[0-9a-f]{64}$" in deploy_script
    assert 'docker pull "$WB_IMAGE_URI"' in _read(BOOTSTRAP)
    assert 'grep -Fqx "${image_repository}@${WB_IMAGE_DIGEST}"' in _read(BOOTSTRAP)


def test_bootstrap_retrieves_credentials_at_runtime() -> None:
    bootstrap = _read(BOOTSTRAP)
    assert "169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token" in bootstrap
    assert "Metadata-Flavor: Google" in bootstrap
    assert "--password-stdin" in bootstrap
    assert "payload.lockbox.api.cloud.yandex.net" in bootstrap
    assert "WB_LOCKBOX_SECRET_ID" in bootstrap
    assert "WB_LOCKBOX_VERSION_ID" in bootstrap
    assert "select(.key == $key)" in bootstrap
    assert "--env CLICKHOUSE_PASSWORD" in bootstrap
    assert "unset CLICKHOUSE_PASSWORD clickhouse_password" in bootstrap


def test_systemd_uses_non_secret_config_and_safe_restart() -> None:
    service = _read(SYSTEMD_SERVICE)
    assert "User=root" in service
    assert "EnvironmentFile=/etc/wb-tool-api/runtime.conf" in service
    assert "Restart=on-failure" in service
    assert "After=network-online.target docker.service" in service
    assert "ExecStartPost=/usr/local/sbin/wb-tool-api-bootstrap validate-data" in service
    assert "ExecStartPost=/usr/local/sbin/wb-tool-api-bootstrap validate-ddl" in service
    assert "ExecStartPost=/usr/local/sbin/wb-tool-api-bootstrap complete" in service
    assert "CLICKHOUSE_PASSWORD" not in service


def test_inventory_never_requests_lockbox_payloads() -> None:
    inventory = _read(INVENTORY_SCRIPT).lower()
    assert "lockbox" not in inventory
    assert "payload" not in inventory


def test_split_dns_transport_is_parameterized_and_tls_verified() -> None:
    bootstrap = _read(BOOTSTRAP)
    deploy_script = _read(DEPLOY_SCRIPT)
    assert "[string]$ClickHousePublicIp" in deploy_script
    assert "CLICKHOUSE_PUBLIC_IP=$ClickHousePublicIp" in deploy_script
    assert '--add-host "${CLICKHOUSE_HOST}:${CLICKHOUSE_PUBLIC_IP}"' in bootstrap
    assert '--resolve "${CLICKHOUSE_HOST}:${CLICKHOUSE_PORT}:${CLICKHOUSE_PUBLIC_IP}"' in bootstrap
    assert '--cacert "$CA_BUNDLE_HOST"' in bootstrap
    assert "CLICKHOUSE_SECURE=true" in deploy_script
    assert "verify=false" not in bootstrap.lower()


def test_deployment_assets_do_not_hardcode_environment_public_ips() -> None:
    combined = "\n".join(_read(path) for path in DEPLOYMENT_ASSETS)
    allowed_contract_addresses = {"0.0.0.0", "127.0.0.1", "169.254.169.254", "198.19.0.0"}
    literal_addresses = set(re.findall(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", combined))
    assert literal_addresses <= allowed_contract_addresses


def test_existing_vm_user_data_update_is_rollback_safe() -> None:
    deploy_script = _read(DEPLOY_SCRIPT)
    assert "[switch]$UpdateExistingVmUserData" in deploy_script
    assert '"user-data=$userDataBackupPath"' in deploy_script
    assert '"user-data=$cloudInitPath"' in deploy_script
    assert "Get-NonUserDataMetadataFingerprint" in deploy_script
    assert "automatic rollback could not be verified" in deploy_script
