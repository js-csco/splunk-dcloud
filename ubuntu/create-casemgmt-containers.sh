#!/usr/bin/env bash
# ===========================================================================
# create-casemgmt-containers.sh - create the 8 LXC containers of the Case Management app on
# the Berlin Proxmox and provision each one with casemgmt/deploy-node.sh.
#
#   NetScaler VIP        CaseMgmt-VIPGB-40165-PRD     kpsg-nnv-40165  198.18.3.60  VMID 210  HAProxy :80
#   Applikations-Server  CaseMgmt-LOAS-40401-PRD      kpsg-nnv-40401  198.18.3.61  VMID 211  app :8080
#                        CaseMgmt-LOAS-40402-PRD      kpsg-nnv-40402  198.18.3.62  VMID 212
#                        CaseMgmt-LOAS-40403-PRD      kpsg-nnv-40403  198.18.3.63  VMID 213
#                        CaseMgmt-LOAS-40404-PRD      kpsg-nnv-40404  198.18.3.64  VMID 214
#   PostgreSQL Listener  Postgre-CLGRP-40453-PRD   kpsg-sdv-40453  198.18.3.65  VMID 215  HAProxy :5432
#   PostgreSQL Datenbank Postgre-PGSSQL-40451-PRD  kpsg-nnv-40451  198.18.3.66  VMID 216  primary
#                        Postgre-PGSSQL-40452-PRD  kpsg-nnv-40452  198.18.3.67  VMID 217  streaming standby
#
# Built back to front (DB primary -> standby -> listener -> app servers -> VIP)
# so every tier finds the one behind it.
#
# Run it EITHER:
#   * directly on the Proxmox host as root (recommended - runs pct locally):
#       curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-casemgmt-containers.sh | bash
#   * OR on ubuntu-berlin (SSHes to Proxmox):
#       curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-casemgmt-containers.sh | sudo bash
#
# Optional args: host labels to (re)build only those, e.g. `... | bash -s -- kpsg-nnv-40402`.
# Idempotent: an existing VMID is (re)started and re-provisioned, never recreated.
# Overridable via env: PROXMOX_HOST, PROXMOX_PW, CT_GW, CT_DNS, CT_BRIDGE,
# CT_STORAGE, CT_TEMPLATE, DCLOUD_REPO, DCLOUD_BRANCH.
# ===========================================================================
set -euo pipefail

PROX="${PROXMOX_HOST:-198.18.3.11}"
PPW="${PROXMOX_PW:-C1sco12345}"
BRIDGE="${CT_BRIDGE:-vmbr0}"
CT_GW="${CT_GW:-$(ip route 2>/dev/null | awk '/^default/{print $3; exit}')}"
CT_DNS="${CT_DNS:-${CT_GW}}"
REPO="${DCLOUD_REPO:-js-csco/splunk-dcloud}"; BRANCH="${DCLOUD_BRANCH:-main}"
DEPLOY_URL="https://raw.githubusercontent.com/${REPO}/${BRANCH}/casemgmt/deploy-node.sh"

# vmid|host label|ip|role|CI name|cores|memory MB|disk GB  (build order)
NODES=(
  "216|kpsg-nnv-40451|198.18.3.66|db-primary|Postgre-PGSSQL-40451-PRD|1|1024|6"
  "217|kpsg-nnv-40452|198.18.3.67|db-standby|Postgre-PGSSQL-40452-PRD|1|1024|6"
  "215|kpsg-sdv-40453|198.18.3.65|listener|Postgre-CLGRP-40453-PRD|1|512|4"
  "211|kpsg-nnv-40401|198.18.3.61|app|CaseMgmt-LOAS-40401-PRD|1|512|4"
  "212|kpsg-nnv-40402|198.18.3.62|app|CaseMgmt-LOAS-40402-PRD|1|512|4"
  "213|kpsg-nnv-40403|198.18.3.63|app|CaseMgmt-LOAS-40403-PRD|1|512|4"
  "214|kpsg-nnv-40404|198.18.3.64|app|CaseMgmt-LOAS-40404-PRD|1|512|4"
  "210|kpsg-nnv-40165|198.18.3.60|vip|CaseMgmt-VIPGB-40165-PRD|1|512|4"
)

run_root() { if [ "$(id -u)" = "0" ]; then "$@"; else sudo "$@"; fi; }

if command -v pct >/dev/null 2>&1; then
  echo "Detected Proxmox host locally (pct present) - running pct directly, no SSH."
  remote() { bash -c "$*"; }
else
  command -v sshpass >/dev/null 2>&1 || { export DEBIAN_FRONTEND=noninteractive; run_root apt-get update -y && run_root apt-get install -y sshpass; }
  SSH=(sshpass -p "${PPW}" ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 "root@${PROX}")
  if ! "${SSH[@]}" true 2>/dev/null; then
    echo "ERROR: cannot SSH to Proxmox at ${PROX}. Check reachability/creds (root/${PPW})." >&2
    exit 1
  fi
  remote() { "${SSH[@]}" "$@"; }
fi
[ -n "${CT_GW:-}" ] || { echo "ERROR: could not determine gateway; pass CT_GW=..." >&2; exit 1; }

STORAGE=""; TEMPLATE=""
resolve_storage_and_template() {
  [ -n "${TEMPLATE}" ] && return 0
  STORAGE="${CT_STORAGE:-$(remote "pvesm status -content rootdir 2>/dev/null | awk 'NR>1{print \$1; exit}'")}"
  [ -n "${STORAGE:-}" ] || STORAGE="local-lvm"
  remote "pveam update >/dev/null 2>&1 || true"
  TEMPLATE="${CT_TEMPLATE:-$(remote "pveam list local 2>/dev/null | awk '/ubuntu-2[24].*standard/{print \$1; exit}'")}"
  if [ -z "${TEMPLATE:-}" ]; then
    AVAIL="$(remote "pveam available --section system 2>/dev/null | awk '/ubuntu-22.04-standard/{print \$2; exit}'")"
    [ -n "${AVAIL:-}" ] || { echo "ERROR: no ubuntu template available via pveam." >&2; exit 1; }
    echo "Downloading template ${AVAIL} ..."
    remote "pveam download local '${AVAIL}'"
    TEMPLATE="local:vztmpl/${AVAIL}"
  fi
  echo "Using storage=${STORAGE} template=${TEMPLATE}"
}

create_ct() { # <vmid> <host> <ip> <ci> <cores> <mem> <disk> <storage>
  remote "pct create $1 '${TEMPLATE}' --hostname $2 --cores $5 --memory $6 --swap 256 \
    --net0 name=eth0,bridge=${BRIDGE},ip=$3/24,gw=${CT_GW} --nameserver ${CT_DNS} \
    --storage $8 --rootfs $8:$7 --unprivileged 1 --features nesting=1 \
    --onboot 1 --password '${PPW}' --description 'Case Management demo: $4 ($2)'"
}

build_node() { # <spec>
  IFS='|' read -r vmid host ip role ci cores mem disk <<<"$1"
  echo
  echo "== ${ci} (${host}) - VMID ${vmid}, ${ip}, role ${role} =="
  if remote "pct status ${vmid}" >/dev/null 2>&1; then
    echo "Container ${vmid} already exists - ensuring it is running."
    remote "pct start ${vmid} 2>/dev/null || true"
  else
    resolve_storage_and_template
    if ! create_ct "${vmid}" "${host}" "${ip}" "${ci}" "${cores}" "${mem}" "${disk}" "${STORAGE}"; then
      echo "pct create on '${STORAGE}' failed - enabling rootdir on 'local' and retrying there..." >&2
      remote "pvesm set local --content rootdir,images,vztmpl,iso,backup,snippets" || true
      STORAGE=local
      create_ct "${vmid}" "${host}" "${ip}" "${ci}" "${cores}" "${mem}" "${disk}" "${STORAGE}"
    fi
    remote "pct start ${vmid}"
  fi
  for _ in $(seq 1 15); do remote "pct exec ${vmid} -- ping -c1 -W1 ${CT_GW}" >/dev/null 2>&1 && break; sleep 2; done
  remote "pct exec ${vmid} -- bash -c 'export DEBIAN_FRONTEND=noninteractive; \
    (command -v curl >/dev/null || (apt-get update -y && apt-get install -y curl)); \
    curl -fsSL ${DEPLOY_URL} | CASEMGMT_ROLE=${role} CASEMGMT_HOST=${host} CASEMGMT_CI=${ci} \
      DCLOUD_REPO=${REPO} DCLOUD_BRANCH=${BRANCH} bash'"
}

echo "== Case Management: building on Proxmox ${PROX}, gw ${CT_GW}, repo ${REPO}@${BRANCH} =="
built=0
for spec in "${NODES[@]}"; do
  host="$(cut -d'|' -f2 <<<"${spec}")"
  if [ "$#" -gt 0 ]; then
    match=0; for want in "$@"; do [ "${want}" = "${host}" ] && match=1; done
    [ "${match}" = 1 ] || continue
  fi
  build_node "${spec}"
  built=$((built + 1))
done
[ "${built}" -gt 0 ] || { echo "ERROR: no node matched: $*" >&2; exit 2; }

cat <<EOF

Done (${built} node(s)). Case Management is served at http://198.18.3.60/ (VIP), stats on :8404
of the VIP and the listener. Seed ITSI afterwards (itsi/seed_itsi_demo.py) and try
  demo-chaos.sh casemgmt-status | casemgmt-break-app 2 | casemgmt-break-db-primary | casemgmt-failover-db | casemgmt-recover
EOF
