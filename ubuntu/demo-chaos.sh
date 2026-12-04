#!/usr/bin/env bash
# ===========================================================================
# demo-chaos.sh - break & recover lab containers to demo Splunk + ITSI live.
#
# The money-shot demo: stop a container, then watch (within a few minutes):
#   * the ITSI service go RED (App/DB Reachability KPI - Service Analyzer),
#   * the Correlation -> Root Cause Analysis dashboard pinpoint the layer,
#   * the "Service unavailable -> Webex" alert fire (enable it first).
# Then 'recover' and watch everything go green again.
#
# Run it EITHER:
#   * directly on the Proxmox host as root (recommended - runs pct locally):
#       curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/demo-chaos.sh | bash -s -- <action>
#     or, if the repo is already cloned there:  bash ubuntu/demo-chaos.sh <action>
#   * OR on ubuntu-berlin (SSHes to Proxmox; that box has sudo):
#       curl -fsSL .../demo-chaos.sh | sudo bash -s -- <action>
#
# Actions:
#   break-web    stop the web-app container (VMID 200)
#   break-db     stop the PostgreSQL container (VMID 201)
#   break-all    stop both
#   recover      start both again
#   status       show current status of both containers
#
# myABI (ubuntu/create-myabi-containers.sh, VMIDs 210-217):
#   myabi-break-app [1-4]    stop one app server (default 1) -> pool degraded (amber), app still up
#   myabi-break-apps         stop all 4 app servers          -> myABI red
#   myabi-break-vip          stop the VIP                    -> myABI red
#   myabi-break-listener     stop the PostgreSQL listener    -> myABI red (no DB path)
#   myabi-break-db-primary   stop whichever DB node is PRIMARY -> no writable primary, myABI red
#   myabi-break-db-standby   stop the standby                -> cluster degraded, app still up
#   myabi-failover-db        promote the surviving standby; the listener follows it -> myABI green again
#   myabi-recover            start all 8, re-seed a stale old primary as standby -> all green
#   myabi-status             container + PostgreSQL role status
#
# Overridable via env: PROXMOX_HOST, PROXMOX_PW, WEB_VMID, DB_VMID.
# ===========================================================================
set -euo pipefail

PROX="${PROXMOX_HOST:-198.18.3.11}"
PPW="${PROXMOX_PW:-C1sco12345}"
WEB_VMID="${WEB_VMID:-200}"
DB_VMID="${DB_VMID:-201}"
ACTION="${1:-status}"

# SNMP trap: PUSH the event the instant it happens (vs waiting for the poll/
# heartbeat to notice). Sent to the SC4SNMP trap receiver -> index berlin_snmp
# -> the "SNMP trap received -> Webex" alert fires. Set SEND_TRAP=0 to disable.
SEND_TRAP="${SEND_TRAP:-1}"
SNMP_TRAP_TARGET="${SNMP_TRAP_TARGET:-198.18.3.52}"   # ubuntu-berlin-snmp (SC4SNMP)
SNMP_COMMUNITY="${SNMP_COMMUNITY:-dcloud}"

run_root() { if [ "$(id -u)" = "0" ]; then "$@"; else sudo "$@"; fi; }

send_trap() { # <label> <STATE> [location]
  [ "${SEND_TRAP}" = "1" ] || return 0
  command -v snmptrap >/dev/null 2>&1 || { export DEBIAN_FRONTEND=noninteractive; \
    run_root apt-get update -y >/dev/null 2>&1 && run_root apt-get install -y snmp >/dev/null 2>&1 || true; }
  command -v snmptrap >/dev/null 2>&1 || { echo "   (snmptrap not installed - skipping trap)"; return 0; }
  local msg="dCloud ${1} container is ${2}"
  # Use linkDown (…5.3) for DOWN, linkUp (…5.4) for UP as the notification type,
  # and carry the details in standard DisplayString OIDs so SC4SNMP decodes them
  # into readable fields:
  #   sysName.0     (1.3.6.1.2.1.1.5.0) -> the affected component
  #   sysDescr.0    (1.3.6.1.2.1.1.1.0) -> the human message
  #   sysLocation.0 (1.3.6.1.2.1.1.6.0) -> where it lives
  local trapoid="1.3.6.1.6.3.1.1.5.3"           # linkDown
  [ "${2}" = "UP" ] && trapoid="1.3.6.1.6.3.1.1.5.4"   # linkUp
  if snmptrap -v2c -c "${SNMP_COMMUNITY}" "${SNMP_TRAP_TARGET}:162" '' "${trapoid}" \
       1.3.6.1.2.1.1.5.0 s "${1}" \
       1.3.6.1.2.1.1.1.0 s "${msg}" \
       1.3.6.1.2.1.1.6.0 s "${3:-Berlin / Directory App}" 2>/dev/null; then
    echo "   -> SNMP trap PUSHED to ${SNMP_TRAP_TARGET}:162  (\"${msg}\")"
  else
    echo "   (trap send failed - is SC4SNMP up on ${SNMP_TRAP_TARGET}? traps use UDP 162)"
  fi
}

# Run pct locally on the Proxmox host, or over SSH from elsewhere.
if command -v pct >/dev/null 2>&1; then
  remote() { bash -c "$*"; }
else
  command -v sshpass >/dev/null 2>&1 || { export DEBIAN_FRONTEND=noninteractive; run_root apt-get update -y && run_root apt-get install -y sshpass; }
  SSH=(sshpass -p "${PPW}" ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 "root@${PROX}")
  if ! "${SSH[@]}" true 2>/dev/null; then
    echo "ERROR: cannot SSH to Proxmox at ${PROX}. Run this on the Proxmox host, or check creds (root/${PPW})." >&2
    exit 1
  fi
  remote() { "${SSH[@]}" "$@"; }
fi

ct_exists() { remote "pct config ${1}" >/dev/null 2>&1; }

# Warn clearly if a container isn't there (it was never created, or got wiped) -
# stopping/starting a missing VMID is otherwise a confusing silent no-op.
missing_note() {
  cat >&2 <<EOF
!! Container VMID ${1} does not exist on this Proxmox node.
   Nothing to ${2}. (Re)create the lab containers first, on the Proxmox host:
     curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-webapp-container.sh | bash
     curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-db-container.sh | bash
   myABI (VMIDs 210-217):
     curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-myabi-containers.sh | bash
EOF
}

break_ct() { # <vmid> <label> [trap location]
  if ct_exists "$1"; then
    echo "== CHAOS: stopping ${2} container (VMID ${1}) =="
    remote "pct stop ${1}" || true
    send_trap "$2" "DOWN" "${3:-}"
  else
    missing_note "$1" "stop"
  fi
}
start_ct() { # <vmid> <label>
  if ct_exists "$1"; then
    remote "pct start ${1}" || true
    send_trap "$2" "UP"
  else
    missing_note "$1" "start"
  fi
}

show_status() {
  for pair in "web-app:${WEB_VMID}" "database:${DB_VMID}"; do
    name="${pair%%:*}"; vmid="${pair##*:}"
    if ct_exists "${vmid}"; then
      st="$(remote "pct status ${vmid}" 2>/dev/null | awk '{print $2}')"
    else
      st="NOT CREATED"
    fi
    printf '  %-9s (VMID %s): %s\n' "${name}" "${vmid}" "${st:-unknown}"
  done
}

# --- myABI ---------------------------------------------------------------------
MYABI_VIP_VMID=210; MYABI_APP_VMIDS=(211 212 213 214); MYABI_LISTENER_VMID=215; MYABI_DB_VMIDS=(216 217)
declare -A MYABI_LABEL=([210]="myABI-VIPGB-40165-PRD" [211]="myABI-LOAS-40401-PRD" [212]="myABI-LOAS-40402-PRD"
  [213]="myABI-LOAS-40403-PRD" [214]="myABI-LOAS-40404-PRD" [215]="Postgre-CLGRP-40453-PRD"
  [216]="Postgre-PGSSQL-40451-PRD" [217]="Postgre-PGSSQL-40452-PRD")
declare -A MYABI_IP=([216]="198.18.3.66" [217]="198.18.3.67")

ct_running() { remote "pct status ${1}" 2>/dev/null | grep -q running; }

# Role of a DB container as its pg_role_agent sees it: primary | stale_primary |
# standby | down, or "stopped" when the container is off.
pg_role() {
  ct_running "$1" || { echo stopped; return; }
  local st
  st="$(remote "pct exec ${1} -- curl -s -m 3 http://127.0.0.1:8008/" 2>/dev/null || true)"
  printf '%s' "${st}" | sed -n 's/.*"role": "\([a-z_]*\)".*/\1/p' | grep . || echo down
}

myabi_db_with_role() { # <role> -> first DB vmid with that role
  local v; for v in "${MYABI_DB_VMIDS[@]}"; do [ "$(pg_role "$v")" = "$1" ] && { echo "$v"; return 0; }; done; return 1
}

myabi_failover() {
  local p s
  if p="$(myabi_db_with_role primary)"; then
    echo "${MYABI_LABEL[$p]} is already primary - nothing to fail over."; return 0
  fi
  s="$(myabi_db_with_role standby)" || { echo "!! No running standby to promote." >&2; return 1; }
  echo "== FAILOVER: promoting ${MYABI_LABEL[$s]} (VMID ${s}) to primary =="
  remote "pct exec ${s} -- runuser -u postgres -- psql -XAtqc 'SELECT pg_promote()'"
  send_trap "${MYABI_LABEL[$s]}" "PROMOTED" "Berlin / myABI"
  echo "   The listener health-checks /primary every 2s and now routes :5432 to ${MYABI_LABEL[$s]}."
}

myabi_recover() {
  echo "== RECOVER: starting all myABI containers =="
  local v
  for v in "${MYABI_DB_VMIDS[@]}" "${MYABI_LISTENER_VMID}" "${MYABI_APP_VMIDS[@]}" "${MYABI_VIP_VMID}"; do
    ct_exists "$v" || { missing_note "$v" "start"; continue; }
    ct_running "$v" || { remote "pct start ${v}" || true; send_trap "${MYABI_LABEL[$v]}" "UP" "Berlin / myABI"; }
  done
  echo "Waiting for the PostgreSQL role agents ..."
  sleep 8
  local p stale
  if ! p="$(myabi_db_with_role primary)"; then
    echo "!! No primary yet - run: demo-chaos.sh myabi-failover-db   (then myabi-recover again)" >&2
    return 0
  fi
  if stale="$(myabi_db_with_role stale_primary)"; then
    echo "== ${MYABI_LABEL[$stale]} came back as an outdated primary - re-seeding it as standby of ${MYABI_LABEL[$p]} =="
    remote "pct exec ${stale} -- /usr/local/sbin/myabi-pg-reseed ${MYABI_IP[$p]}"
  fi
}

myabi_status() {
  echo "myABI containers:"
  local v st role
  for v in "${MYABI_VIP_VMID}" "${MYABI_APP_VMIDS[@]}" "${MYABI_LISTENER_VMID}" "${MYABI_DB_VMIDS[@]}"; do
    if ct_exists "$v"; then st="$(remote "pct status ${v}" 2>/dev/null | awk '{print $2}')"; else st="NOT CREATED"; fi
    role=""
    case " ${MYABI_DB_VMIDS[*]} " in *" $v "*) [ "$st" = running ] && role="  pg=$(pg_role "$v")" ;; esac
    printf '  %-26s (VMID %s): %s%s\n' "${MYABI_LABEL[$v]}" "$v" "${st:-unknown}" "${role}"
  done
}

if [[ "${ACTION}" == myabi-* ]]; then
  case "${ACTION}" in
    myabi-break-app)
      n="${2:-1}"; [[ "$n" =~ ^[1-4]$ ]] || { echo "myabi-break-app takes 1-4" >&2; exit 2; }
      v="${MYABI_APP_VMIDS[$((n-1))]}"; break_ct "$v" "${MYABI_LABEL[$v]}" "Berlin / myABI" ;;
    myabi-break-apps)     for v in "${MYABI_APP_VMIDS[@]}"; do break_ct "$v" "${MYABI_LABEL[$v]}" "Berlin / myABI"; done ;;
    myabi-break-vip)      break_ct "${MYABI_VIP_VMID}" "${MYABI_LABEL[${MYABI_VIP_VMID}]}" "Berlin / myABI" ;;
    myabi-break-listener) break_ct "${MYABI_LISTENER_VMID}" "${MYABI_LABEL[${MYABI_LISTENER_VMID}]}" "Berlin / myABI" ;;
    myabi-break-db-primary)
      if v="$(myabi_db_with_role primary)"; then break_ct "$v" "${MYABI_LABEL[$v]}" "Berlin / myABI"; else echo "!! No running primary found." >&2; fi ;;
    myabi-break-db-standby)
      if v="$(myabi_db_with_role standby)"; then break_ct "$v" "${MYABI_LABEL[$v]}" "Berlin / myABI"; else echo "!! No running standby found." >&2; fi ;;
    myabi-failover-db)    myabi_failover ;;
    myabi-recover)        myabi_recover ;;
    myabi-status)         : ;;
    *) echo "Unknown myABI action ${ACTION} - see the header of demo-chaos.sh" >&2; exit 2 ;;
  esac
  myabi_status
  cat <<'EOF'

Watch the effect in ITSI (Service Analyzer -> Berlin -> myABI):
  * one app server or the standby down -> that node red, the pool/cluster AMBER, myABI stays up
  * VIP, listener, all app servers, or the primary down -> myABI RED (end-to-end /healthz fails)
  * myabi-failover-db -> the listener follows the new primary: myABI green, cluster amber
  * myabi-recover -> all green; a stale old primary is re-seeded as the new standby
EOF
  exit 0
fi

case "${ACTION}" in
  break-web)  break_ct "${WEB_VMID}" "web-app" ;;
  break-db)   break_ct "${DB_VMID}"  "database" ;;
  break-all)  break_ct "${WEB_VMID}" "web-app"; break_ct "${DB_VMID}" "database" ;;
  recover)
    echo "== RECOVER: starting web-app + database containers =="
    start_ct "${WEB_VMID}" "web-app"; start_ct "${DB_VMID}" "database" ;;
  status) : ;;
  *)
    echo "Usage: demo-chaos.sh <break-web|break-db|break-all|recover|status|myabi-...>" >&2
    exit 2 ;;
esac

echo "Current container status:"
show_status
cat <<'EOF'

Watch the effect in Splunk:
  * INSTANT (push): the SNMP trap is in index=berlin_snmp within seconds; the
    "dcloud - SNMP trap received -> Webex" alert fires. This is the real-time signal.
  * ~2-5 min (poll): ITSI Service Analyzer turns "Web/Database Service" + the
    "Global IT Operations" rollup red as the heartbeat gap is detected.
  * Correlation -> Root Cause Analysis pinpoints the down layer.
Recover with:  demo-chaos.sh recover     (sends an "UP" trap too)
Note: the trap needs SC4SNMP running on ubuntu-berlin-snmp (snmp/setup-sc4snmp.sh).
EOF
