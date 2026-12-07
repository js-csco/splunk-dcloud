#!/usr/bin/env bash
# ===========================================================================
# create-zabbix-container.sh - create the Zabbix LXC on the Berlin Proxmox,
# install Zabbix 7.0 LTS in it (zabbix/deploy-zabbix.sh) and Zabbix agent 2 in
# every lab container that exists (zabbix/install-agent2.sh).
#
#   zabbix-berlin   198.18.3.70   VMID 220   Zabbix server + UI :80 (Admin / C1sco12345)
#
# Zabbix monitors the routers (SNMP), Proxmox (API token minted here), the
# Directory App + Case Management containers (agent 2 + ICMP/HTTP checks) and pushes every
# problem / recovery / update to Splunk HEC -> index berlin_zabbix / london_zabbix.
#
# Run it EITHER:
#   * directly on the Proxmox host as root (recommended - runs pct locally):
#       curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-zabbix-container.sh | bash
#   * OR on ubuntu-berlin (SSHes to Proxmox):
#       curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-zabbix-container.sh | sudo bash
#
# Idempotent: an existing VMID is (re)started and re-provisioned, never recreated.
# Re-run it after creating more containers (e.g. Case Management) so they get an agent and
# a Zabbix host. Overridable via env: PROXMOX_HOST, PROXMOX_PW, CT_GW, CT_DNS,
# CT_BRIDGE, CT_STORAGE, CT_TEMPLATE, ZBX_VMID, ZBX_IP, DCLOUD_REPO, DCLOUD_BRANCH.
# ===========================================================================
set -euo pipefail

PROX="${PROXMOX_HOST:-198.18.3.11}"
PPW="${PROXMOX_PW:-C1sco12345}"
BRIDGE="${CT_BRIDGE:-vmbr0}"
CT_GW="${CT_GW:-$(ip route 2>/dev/null | awk '/^default/{print $3; exit}')}"
CT_DNS="${CT_DNS:-${CT_GW}}"
VMID="${ZBX_VMID:-220}"; HOSTNAME_CT="zabbix-berlin"; IP="${ZBX_IP:-198.18.3.70}"
REPO="${DCLOUD_REPO:-js-csco/splunk-dcloud}"; BRANCH="${DCLOUD_BRANCH:-main}"
RAW="https://raw.githubusercontent.com/${REPO}/${BRANCH}"
# Containers that get an agent if they exist: webapp, db, Case Management.
AGENT_VMIDS=(200 201 210 211 212 213 214 215 216 217)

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

echo "== Zabbix LXC ${VMID} (${HOSTNAME_CT}) on Proxmox ${PROX}, ip ${IP}, gw ${CT_GW} =="
if remote "pct status ${VMID}" >/dev/null 2>&1; then
  echo "Container ${VMID} already exists - ensuring it is running."
  remote "pct start ${VMID} 2>/dev/null || true"
else
  STORAGE="${CT_STORAGE:-$(remote "pvesm status -content rootdir 2>/dev/null | awk 'NR>1{print \$1; exit}'")}"
  [ -n "${STORAGE:-}" ] || STORAGE="local-lvm"
  remote "pveam update >/dev/null 2>&1 || true"
  TEMPLATE="${CT_TEMPLATE:-$(remote "pveam list local 2>/dev/null | awk '/ubuntu-22.*standard/{print \$1; exit}'")}"
  if [ -z "${TEMPLATE:-}" ]; then
    AVAIL="$(remote "pveam available --section system 2>/dev/null | awk '/ubuntu-22.04-standard/{print \$2; exit}'")"
    [ -n "${AVAIL:-}" ] || { echo "ERROR: no ubuntu-22.04 template available via pveam." >&2; exit 1; }
    echo "Downloading template ${AVAIL} ..."
    remote "pveam download local '${AVAIL}'"
    TEMPLATE="local:vztmpl/${AVAIL}"
  fi
  echo "Using storage=${STORAGE} template=${TEMPLATE}"
  create() {
    remote "pct create ${VMID} '${TEMPLATE}' --hostname ${HOSTNAME_CT} --cores 2 --memory 2048 --swap 512 \
      --net0 name=eth0,bridge=${BRIDGE},ip=${IP}/24,gw=${CT_GW} --nameserver ${CT_DNS} \
      --storage $1 --rootfs $1:10 --unprivileged 1 --features nesting=1 \
      --onboot 1 --password '${PPW}' --description 'dCloud lab: Zabbix 7.0 LTS (network/DC monitoring -> Splunk HEC)'"
  }
  if ! create "${STORAGE}"; then
    echo "pct create on '${STORAGE}' failed - enabling rootdir on 'local' and retrying there..." >&2
    remote "pvesm set local --content rootdir,images,vztmpl,iso,backup,snippets" || true
    create local
  fi
  remote "pct start ${VMID}"
fi
for _ in $(seq 1 15); do remote "pct exec ${VMID} -- ping -c1 -W1 ${CT_GW}" >/dev/null 2>&1 && break; sleep 2; done

# Proxmox API token for Zabbix's "Proxmox VE by HTTP" template. The secret is
# only shown at creation, so the token is re-minted on every run.
echo "Minting Proxmox API token root@pam!zabbix (read-only role PVEAuditor) ..."
PVE_SECRET="$(remote "pveum user token remove root@pam zabbix >/dev/null 2>&1; \
  pveum user token add root@pam zabbix --privsep 1 --output-format json" \
  | sed -n 's/.*"value" *: *"\([^"]*\)".*/\1/p')"
remote "pveum acl modify / --tokens 'root@pam!zabbix' --roles PVEAuditor" >/dev/null 2>&1 || true
[ -n "${PVE_SECRET}" ] || echo "WARN: could not mint the Proxmox token - proxmox-berlin gets ICMP checks only." >&2

# Which lab containers exist (their hostnames are the Zabbix / Splunk host labels).
PRESENT=""
for v in "${AGENT_VMIDS[@]}"; do
  h="$(remote "pct config ${v} 2>/dev/null | awk '/^hostname:/{print \$2}'" || true)"
  [ -n "${h}" ] && PRESENT="${PRESENT} ${h}"
done
echo "Lab containers found:${PRESENT:- none}"

echo "Provisioning Zabbix inside the container (first run takes a few minutes) ..."
remote "pct exec ${VMID} -- bash -c 'export DEBIAN_FRONTEND=noninteractive; \
  (command -v curl >/dev/null || (apt-get update -y && apt-get install -y curl)); \
  curl -fsSL ${RAW}/zabbix/deploy-zabbix.sh | DCLOUD_REPO=${REPO} DCLOUD_BRANCH=${BRANCH} \
    PVE_HOST=${PROX} PVE_TOKEN_ID=root@pam!zabbix PVE_TOKEN_SECRET=${PVE_SECRET} \
    ZBX_PRESENT=\"${PRESENT# }\" bash'"

for v in "${AGENT_VMIDS[@]}"; do
  remote "pct status ${v}" 2>/dev/null | grep -q running || continue
  remote "pct exec ${v} -- bash -c 'export DEBIAN_FRONTEND=noninteractive; \
    (command -v curl >/dev/null || (apt-get update -y && apt-get install -y curl)); \
    curl -fsSL ${RAW}/zabbix/install-agent2.sh | ZBX_SERVER=${IP} bash'" \
    || echo "WARN: agent install failed in VMID ${v} - re-run this script later." >&2
done

cat <<EOF

Done. Zabbix UI: http://${IP}/  (Admin / ${PPW})
Problems, recoveries and updates go to Splunk HEC -> index berlin_zabbix / london_zabbix
(sourcetype zabbix:event). Dashboard: Infrastructure Monitoring -> Zabbix Problems.
Try it: shut an interface on cat8kv-berlin, or demo-chaos.sh casemgmt-break-app 2.
EOF
