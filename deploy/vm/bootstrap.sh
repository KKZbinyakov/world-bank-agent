#!/usr/bin/env bash
set -Eeuo pipefail

umask 077

readonly CONTAINER_NAME="wb-tool-api"
readonly METADATA_TOKEN_URL="http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
readonly LOCKBOX_PAYLOAD_URL="https://payload.lockbox.api.cloud.yandex.net/lockbox/v1/secrets"
readonly RUNTIME_CONFIG="${WB_RUNTIME_CONFIG:-/etc/wb-tool-api/runtime.conf}"

iam_token=""
token_response=""
lockbox_payload=""
clickhouse_password=""
docker_config_dir=""

log() {
  printf 'WB-TOOL-API: %s\n' "$1"
}

cleanup() {
  unset IAM_TOKEN CLICKHOUSE_PASSWORD
  unset iam_token token_response lockbox_payload clickhouse_password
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
    WB_LOCKBOX_SECRET_ID
    WB_LOCKBOX_VERSION_ID
    WB_LOCKBOX_KEY
    CLICKHOUSE_HOST
    CLICKHOUSE_USER
  )
  local name
  for name in "${required[@]}"; do
    require_config "$name"
  done

  [[ "$WB_IMAGE_URI" =~ ^cr\.yandex/[a-z0-9]+/[a-z0-9._/-]+(@sha256:[0-9a-f]{64}|:[0-9a-f]{40})$ ]] || {
    log "WB_IMAGE_URI must use a sha256 digest or a 40-character Git SHA tag"
    return 1
  }
  [[ "$CLICKHOUSE_HOST" =~ ^[A-Za-z0-9.-]+$ ]]
  [[ "$CLICKHOUSE_USER" =~ ^[A-Za-z0-9_]+$ ]]
  [[ "$WB_LOCKBOX_SECRET_ID" =~ ^[a-z0-9]+$ ]]
  [[ "$WB_LOCKBOX_VERSION_ID" =~ ^[a-z0-9]+$ ]]
  [[ "$WB_LOCKBOX_KEY" =~ ^[A-Za-z0-9_.-]+$ ]]
}

verify_private_clickhouse_path() {
  local address
  local -a resolved_addresses=()
  mapfile -t resolved_addresses < <(getent ahostsv4 "$CLICKHOUSE_HOST" | awk '{print $1}' | sort -u)
  ((${#resolved_addresses[@]} > 0)) || {
    log "ClickHouse hostname did not resolve"
    return 1
  }
  for address in "${resolved_addresses[@]}"; do
    [[ "$address" =~ ^10\. || "$address" =~ ^192\.168\. ||
      "$address" =~ ^172\.(1[6-9]|2[0-9]|3[01])\. ]] || {
      log "ClickHouse hostname did not resolve exclusively to RFC1918 addresses"
      return 1
    }
  done
  timeout 10 bash -c "</dev/tcp/${CLICKHOUSE_HOST}/8123" || {
    log "private ClickHouse TCP 8123 check failed"
    return 1
  }
  log "private ClickHouse DNS and TCP 8123 checks passed"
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

  rm -f -- "$docker_config_dir/config.json"
  rmdir -- "$docker_config_dir" 2>/dev/null || true
  unset DOCKER_CONFIG docker_config_dir
  log "immutable container image pulled"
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
    --env PORT=8000 \
    --env APP_ENV=prod \
    --env LOG_LEVEL=INFO \
    --env API_HOST=0.0.0.0 \
    --env API_DOCS_ENABLED=false \
    --env MARTS_CONFIG_PATH=/app/configs/marts.yaml \
    --env CLICKHOUSE_HOST="$CLICKHOUSE_HOST" \
    --env CLICKHOUSE_PORT=8123 \
    --env CLICKHOUSE_DATABASE=wb_insight \
    --env CLICKHOUSE_USER="$CLICKHOUSE_USER" \
    --env CLICKHOUSE_SECURE=false \
    --env CLICKHOUSE_PASSWORD \
    "$WB_IMAGE_URI" >/dev/null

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
    log "local health/${endpoint}=200"
  done
}

main() {
  require_command curl
  require_command docker
  require_command getent
  require_command jq
  require_command timeout
  load_runtime_config
  verify_private_clickhouse_path
  fetch_iam_token
  pull_immutable_image
  fetch_clickhouse_password
  run_container
  wait_for_health
  log "bootstrap completed"
}

case "${1:-run}" in
  run)
    main
    ;;
  *)
    log "unsupported action"
    exit 64
    ;;
esac
