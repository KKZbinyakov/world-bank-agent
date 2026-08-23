#!/usr/bin/env bash
set -Eeuo pipefail

umask 077

readonly CONTAINER_NAME="wb-tool-api"
readonly METADATA_TOKEN_URL="http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
readonly LOCKBOX_PAYLOAD_URL="https://payload.lockbox.api.cloud.yandex.net/lockbox/v1/secrets"
readonly YANDEX_ROOT_CA_URL="https://storage.yandexcloud.net/cloud-certs/RootCA.pem"
readonly YANDEX_INTERMEDIATE_CA_URL="https://storage.yandexcloud.net/cloud-certs/IntermediateCA.pem"
readonly CA_BUNDLE_HOST="/var/lib/wb-tool-api/YandexCA-bundle.crt"
readonly CA_BUNDLE_CONTAINER="/etc/ssl/certs/YandexCA-bundle.crt"
readonly RUNTIME_CONFIG="${WB_RUNTIME_CONFIG:-/etc/wb-tool-api/runtime.conf}"

iam_token=""
token_response=""
lockbox_payload=""
clickhouse_password=""
docker_config_dir=""
ca_root_tmp=""
ca_intermediate_tmp=""
ca_bundle_tmp=""
image_repository=""

log() {
  printf 'WB-TOOL-API: %s\n' "$1"
}

cleanup() {
  unset IAM_TOKEN CLICKHOUSE_PASSWORD
  unset iam_token token_response lockbox_payload clickhouse_password
  for temporary_file in "${ca_root_tmp:-}" "${ca_intermediate_tmp:-}" "${ca_bundle_tmp:-}"; do
    if [[ -n "$temporary_file" && "$temporary_file" == /tmp/tmp.* ]]; then
      rm -f -- "$temporary_file"
    fi
  done
  unset ca_root_tmp ca_intermediate_tmp ca_bundle_tmp
  if [[ -n "${docker_config_dir:-}" && "$docker_config_dir" == /run/wb-tool-api-docker.* ]]; then
    rm -f -- "$docker_config_dir/config.json"
    rmdir -- "$docker_config_dir" 2>/dev/null || true
  fi
  unset DOCKER_CONFIG docker_config_dir
}

trap cleanup EXIT

require_command() {
  command -v "$1" >/dev/null 2>&1 || {
    log "required command is unavailable: $1"
    return 1
  }
}

require_config() {
  local name="$1"
  [[ -n "${!name:-}" ]] || {
    log "required non-secret configuration is missing: $name"
    return 1
  }
}

load_runtime_config() {
  [[ -r "$RUNTIME_CONFIG" ]] || {
    log "runtime configuration is not readable"
    return 1
  }

  # The file is root-owned and contains identifiers only, never credentials.
  # shellcheck source=/dev/null
  source "$RUNTIME_CONFIG"

  local required=(
    WB_IMAGE_URI
    WB_IMAGE_DIGEST
    WB_LOCKBOX_SECRET_ID
    WB_LOCKBOX_VERSION_ID
    WB_LOCKBOX_KEY
    CLICKHOUSE_HOST
    CLICKHOUSE_PUBLIC_IP
    CLICKHOUSE_PORT
    CLICKHOUSE_DATABASE
    CLICKHOUSE_USER
    CLICKHOUSE_SECURE
  )
  local name
  for name in "${required[@]}"; do
    require_config "$name"
  done

  [[ "$WB_IMAGE_URI" =~ ^cr\.yandex/[a-z0-9]+/[a-z0-9._/-]+(@sha256:[0-9a-f]{64}|:[0-9a-f]{40})$ ]] || {
    log "WB_IMAGE_URI must use a sha256 digest or a 40-character Git SHA tag"
    return 1
  }
  [[ "$WB_IMAGE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || {
    log "WB_IMAGE_DIGEST must be an immutable sha256 digest"
    return 1
  }
  [[ "$CLICKHOUSE_HOST" =~ ^[A-Za-z0-9.-]+$ ]]
  [[ "$CLICKHOUSE_PUBLIC_IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]
  [[ "$CLICKHOUSE_PORT" == "8443" ]]
  [[ "$CLICKHOUSE_DATABASE" == "wb_insight" ]]
  [[ "$CLICKHOUSE_USER" == "wb_tool_api_v2" ]]
  [[ "${CLICKHOUSE_SECURE,,}" == "true" ]]
  [[ "$WB_LOCKBOX_SECRET_ID" =~ ^[a-z0-9]+$ ]]
  [[ "$WB_LOCKBOX_VERSION_ID" =~ ^[a-z0-9]+$ ]]
  [[ "$WB_LOCKBOX_KEY" =~ ^[A-Za-z0-9_.-]+$ ]]

  if [[ "$WB_IMAGE_URI" == *@sha256:* ]]; then
    image_repository="${WB_IMAGE_URI%@sha256:*}"
  else
    image_repository="${WB_IMAGE_URI%:*}"
  fi
}

ensure_yandex_ca_bundle() {
  install -d -o root -g root -m 0755 "$(dirname "$CA_BUNDLE_HOST")"
  ca_root_tmp="$(mktemp)"
  ca_intermediate_tmp="$(mktemp)"
  ca_bundle_tmp="$(mktemp)"

  curl --fail --silent --location --retry 5 --retry-all-errors \
    --noproxy '*' --proto '=https' --tlsv1.2 \
    --output "$ca_root_tmp" "$YANDEX_ROOT_CA_URL" 2>/dev/null
  curl --fail --silent --location --retry 5 --retry-all-errors \
    --noproxy '*' --proto '=https' --tlsv1.2 \
    --output "$ca_intermediate_tmp" "$YANDEX_INTERMEDIATE_CA_URL" 2>/dev/null
  grep -q -- '-----BEGIN CERTIFICATE-----' "$ca_root_tmp"
  grep -q -- '-----BEGIN CERTIFICATE-----' "$ca_intermediate_tmp"
  cat "$ca_root_tmp" "$ca_intermediate_tmp" >"$ca_bundle_tmp"
  install -o root -g root -m 0644 "$ca_bundle_tmp" "$CA_BUNDLE_HOST"
  rm -f -- "$ca_root_tmp" "$ca_intermediate_tmp" "$ca_bundle_tmp"
  ca_root_tmp=""
  ca_intermediate_tmp=""
  ca_bundle_tmp=""
  log "Yandex CA bundle ready"
}

verify_public_clickhouse_https_path() {
  local attempt ping_tmp
  ensure_yandex_ca_bundle

  for attempt in $(seq 1 30); do
    if timeout 5 bash -c "</dev/tcp/${CLICKHOUSE_PUBLIC_IP}/${CLICKHOUSE_PORT}" \
      >/dev/null 2>&1; then
      log "PUBLIC_CLICKHOUSE_TCP_8443=ok"
      break
    fi
    if [[ "$attempt" -eq 30 ]]; then
      log "PUBLIC_CLICKHOUSE_TCP_8443=closed"
      return 1
    fi
    sleep 2
  done

  ping_tmp="$(mktemp)"
  ca_bundle_tmp="$ping_tmp"
  for attempt in $(seq 1 30); do
    if curl --fail --silent --noproxy '*' \
      --cacert "$CA_BUNDLE_HOST" \
      --resolve "${CLICKHOUSE_HOST}:${CLICKHOUSE_PORT}:${CLICKHOUSE_PUBLIC_IP}" \
      --connect-timeout 5 --max-time 10 \
      --output "$ping_tmp" \
      "https://${CLICKHOUSE_HOST}:${CLICKHOUSE_PORT}/ping" 2>/dev/null \
      && grep -qx 'Ok\.' "$ping_tmp"; then
      rm -f -- "$ping_tmp"
      ca_bundle_tmp=""
      log "PUBLIC_CLICKHOUSE_TLS=ok"
      return 0
    fi
    sleep 2
  done

  rm -f -- "$ping_tmp"
  ca_bundle_tmp=""
  log "PUBLIC_CLICKHOUSE_TLS=failed"
  return 1
}

fetch_iam_token() {
  token_response="$(curl --fail --silent --show-error --max-time 20 \
    --header 'Metadata-Flavor: Google' \
    "$METADATA_TOKEN_URL")"
  iam_token="$(jq -er '.access_token | select(type == "string" and length > 0)' \
    <<<"$token_response")"
  unset token_response
}

pull_immutable_image() {
  docker_config_dir="$(mktemp -d /run/wb-tool-api-docker.XXXXXX)"
  export DOCKER_CONFIG="$docker_config_dir"

  printf '%s' "$iam_token" | docker login \
    --username iam \
    --password-stdin \
    cr.yandex >/dev/null
  docker pull "$WB_IMAGE_URI" >/dev/null
  docker logout cr.yandex >/dev/null 2>&1 || true

  local repo_digests
  repo_digests="$(docker image inspect "$WB_IMAGE_URI" \
    --format '{{range .RepoDigests}}{{println .}}{{end}}')"
  grep -Fqx "${image_repository}@${WB_IMAGE_DIGEST}" <<<"$repo_digests" || {
    log "immutable image digest validation failed"
    return 1
  }

  rm -f -- "$docker_config_dir/config.json"
  rmdir -- "$docker_config_dir" 2>/dev/null || true
  unset DOCKER_CONFIG docker_config_dir
  log "immutable image digest verified: ${WB_IMAGE_DIGEST}"
}

fetch_clickhouse_password() {
  lockbox_payload="$(curl --fail --silent --show-error --max-time 30 \
    --header "Authorization: Bearer ${iam_token}" \
    "${LOCKBOX_PAYLOAD_URL}/${WB_LOCKBOX_SECRET_ID}/payload?versionId=${WB_LOCKBOX_VERSION_ID}")"

  local returned_version
  returned_version="$(jq -er '.versionId' <<<"$lockbox_payload")"
  [[ "$returned_version" == "$WB_LOCKBOX_VERSION_ID" ]] || {
    log "Lockbox returned an unexpected secret version"
    return 1
  }

  clickhouse_password="$(jq -er --arg key "$WB_LOCKBOX_KEY" \
    '[.entries[] | select(.key == $key) | .textValue]
     | if length == 1 then .[0] else error("configured Lockbox key is not unique") end' \
    <<<"$lockbox_payload")"
  unset lockbox_payload iam_token
  [[ -n "$clickhouse_password" ]]
}

run_container() {
  export CLICKHOUSE_PASSWORD="$clickhouse_password"
  docker rm --force "$CONTAINER_NAME" >/dev/null 2>&1 || true
  docker run --detach \
    --name "$CONTAINER_NAME" \
    --restart=always \
    --publish 8000:8000 \
    --log-driver json-file \
    --log-opt max-size=10m \
    --log-opt max-file=3 \
    --add-host "${CLICKHOUSE_HOST}:${CLICKHOUSE_PUBLIC_IP}" \
    --volume "${CA_BUNDLE_HOST}:${CA_BUNDLE_CONTAINER}:ro" \
    --env SSL_CERT_FILE="$CA_BUNDLE_CONTAINER" \
    --env REQUESTS_CA_BUNDLE="$CA_BUNDLE_CONTAINER" \
    --env PORT=8000 \
    --env APP_ENV=prod \
    --env LOG_LEVEL=INFO \
    --env API_HOST=0.0.0.0 \
    --env API_DOCS_ENABLED=false \
    --env MARTS_CONFIG_PATH=/app/configs/marts.yaml \
    --env CLICKHOUSE_HOST="$CLICKHOUSE_HOST" \
    --env CLICKHOUSE_PORT="$CLICKHOUSE_PORT" \
    --env CLICKHOUSE_DATABASE="$CLICKHOUSE_DATABASE" \
    --env CLICKHOUSE_USER="$CLICKHOUSE_USER" \
    --env CLICKHOUSE_SECURE="$CLICKHOUSE_SECURE" \
    --env CLICKHOUSE_PASSWORD \
    "${image_repository}@${WB_IMAGE_DIGEST}" >/dev/null

  unset CLICKHOUSE_PASSWORD clickhouse_password
  log "container launched"
}

wait_for_health() {
  local endpoint attempt status
  for endpoint in live ready; do
    status="000"
    for attempt in $(seq 1 60); do
      status="$(curl --silent --output /dev/null --write-out '%{http_code}' \
        --max-time 5 "http://127.0.0.1:8000/health/${endpoint}" || true)"
      [[ "$status" == "200" ]] && break
      sleep 5
    done
    [[ "$status" == "200" ]] || {
      log "local health check failed: ${endpoint}"
      return 1
    }
    log "health/${endpoint}=200"
  done
}

validate_data_counts() {
  docker exec -i "$CONTAINER_NAME" python - <<'PY'
import json

from wb_insight.config import get_settings
from wb_insight.storage import ClickHouseRepository

settings = get_settings()
with ClickHouseRepository.from_settings(settings) as repository:
    checks = {
        "run_id": "SELECT argMax(run_id, loaded_at) FROM etl_run WHERE status = 'loaded'",
        "countries": "SELECT uniqExact(country_code) FROM mart_indicator_timeseries",
        "indicators": "SELECT uniqExact((source_id, indicator_code)) FROM mart_indicator_timeseries",
        "observations": "SELECT count() FROM mart_indicator_timeseries",
        "wide_rows": "SELECT count() FROM mart_country_year_wide",
        "metric_catalog_rows": "SELECT count() FROM mart_metric_catalog",
        "min_year": "SELECT min(year) FROM mart_indicator_timeseries",
        "max_year": "SELECT max(year) FROM mart_indicator_timeseries",
    }
    result = {name: repository.scalar(query) for name, query in checks.items()}
print("DATA_COUNTS " + json.dumps(result, sort_keys=True, separators=(",", ":")))
PY
}

validate_ddl_rejection() {
  local ddl_table
  ddl_table="__wb_tool_api_ddl_probe_$(date -u +%Y%m%dT%H%M%SZ)"
  docker exec --env DDL_TABLE="$ddl_table" -i "$CONTAINER_NAME" python - <<'PY'
import os
import ssl
import sys
import urllib.error
import urllib.request

table = os.environ["DDL_TABLE"]
secure = os.environ.get("CLICKHOUSE_SECURE", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
scheme = "https" if secure else "http"
query = f"CREATE TABLE wb_insight.{table} (value UInt8) ENGINE = Memory"

try:
    context = None
    if secure:
        ca_file = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
        context = ssl.create_default_context(cafile=ca_file)
    request = urllib.request.Request(
        f"{scheme}://{os.environ['CLICKHOUSE_HOST']}:{os.environ['CLICKHOUSE_PORT']}/"
        "?database=wb_insight",
        data=query.encode("utf-8"),
        headers={
            "X-ClickHouse-User": os.environ["CLICKHOUSE_USER"],
            "X-ClickHouse-Key": os.environ["CLICKHOUSE_PASSWORD"],
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20, context=context) as response:
        response.read()
except urllib.error.HTTPError as exc:
    body = exc.read().decode("utf-8", errors="replace").lower()
    if (
        "readonly" in body
        or "read-only" in body
        or "cannot execute query in readonly mode" in body
    ):
        print(f"DDL_REJECTED reason=readonly http_status={exc.code} table={table}")
        sys.exit(0)
    print(f"DDL_INCONCLUSIVE http_status={exc.code} table={table}")
    sys.exit(41)
except Exception as exc:
    print(f"DDL_INCONCLUSIVE transport={type(exc).__name__} table={table}")
    sys.exit(41)
else:
    print(f"DDL_UNEXPECTEDLY_SUCCEEDED table={table}")
    sys.exit(42)
PY
}

main() {
  require_command curl
  require_command docker
  require_command grep
  require_command install
  require_command jq
  require_command timeout
  load_runtime_config
  verify_public_clickhouse_https_path
  fetch_iam_token
  pull_immutable_image
  fetch_clickhouse_password
  run_container
  wait_for_health
  log "container started and locally ready"
}

case "${1:-run}" in
  run)
    main
    ;;
  validate-data)
    validate_data_counts
    ;;
  validate-ddl)
    validate_ddl_rejection
    ;;
  complete)
    log "bootstrap complete"
    ;;
  *)
    log "unsupported action"
    exit 64
    ;;
esac
