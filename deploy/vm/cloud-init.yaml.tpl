#cloud-config
package_update: true
packages:
  - ca-certificates
  - curl
  - docker.io
  - jq

write_files:
  - path: /usr/local/sbin/wb-tool-api-bootstrap
    owner: root:root
    permissions: "0700"
    encoding: b64
    content: __BOOTSTRAP_BASE64__
  - path: /etc/systemd/system/wb-tool-api.service
    owner: root:root
    permissions: "0644"
    encoding: b64
    content: __SERVICE_BASE64__
  - path: /etc/wb-tool-api/runtime.conf
    owner: root:root
    permissions: "0600"
    encoding: b64
    content: __RUNTIME_CONFIG_BASE64__

runcmd:
  - [systemctl, daemon-reload]
  - [systemctl, enable, --now, docker.service]
  - [systemctl, enable, --now, wb-tool-api.service]

final_message: "WB Tool API VM cloud-init finished"
