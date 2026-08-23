#cloud-boothook
#!/bin/sh
set -eu

umask 077

install_payload() {
  path="$1"
  mode="$2"
  payload="$3"
  temporary="$(mktemp)"
  printf '%s' "$payload" | base64 --decode >"$temporary"
  install -o root -g root -m "$mode" "$temporary" "$path"
  rm -f -- "$temporary"
}

export DEBIAN_FRONTEND=noninteractive
if ! command -v docker >/dev/null 2>&1 \
  || ! command -v curl >/dev/null 2>&1 \
  || ! command -v jq >/dev/null 2>&1; then
  apt-get update -y
  apt-get install -y ca-certificates curl docker.io jq
fi

install -d -o root -g root -m 0755 /etc/wb-tool-api /var/lib/wb-tool-api
install_payload /usr/local/sbin/wb-tool-api-bootstrap 0700 '__BOOTSTRAP_BASE64__'
install_payload /etc/systemd/system/wb-tool-api.service 0644 '__SERVICE_BASE64__'
install_payload /etc/wb-tool-api/runtime.conf 0600 '__RUNTIME_CONFIG_BASE64__'

systemctl daemon-reload
systemctl enable --now docker.service
systemctl enable wb-tool-api.service
systemctl restart wb-tool-api.service
systemctl is-active --quiet wb-tool-api.service
