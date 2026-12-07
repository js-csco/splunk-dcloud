#!/usr/bin/env bash
# ===========================================================================
# install-agent2.sh - run INSIDE a monitored LXC (webapp, db, Case Management nodes).
# Installs Zabbix agent 2 (passive, polled by the Zabbix server) with the
# container's hostname as its Zabbix host name. On PostgreSQL nodes it also
# adds the agent 2 PostgreSQL plugin and a pg_monitor login for it (created on
# the primary only; a streaming standby receives it through replication).
#
#   curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/zabbix/install-agent2.sh \
#     | ZBX_SERVER=198.18.3.70 bash
# ===========================================================================
set -euo pipefail
ZBX_SERVER="${ZBX_SERVER:-198.18.3.70}"
ZBX_VER="${ZBX_VER:-7.0}"
PG_MON_USER="${PG_MON_USER:-zbx_monitor}"; PG_MON_PW="${PG_MON_PW:-C1sco12345}"
HOSTLABEL="${ZBX_HOSTNAME:-$(hostname)}"
export DEBIAN_FRONTEND=noninteractive LC_ALL=C

echo "== Zabbix agent 2 on ${HOSTLABEL} -> server ${ZBX_SERVER} =="
if ! dpkg -s zabbix-release >/dev/null 2>&1; then
  . /etc/os-release
  deb="zabbix-release_latest_${ZBX_VER}+ubuntu${VERSION_ID}_all.deb"
  curl -fsSL -o "/tmp/${deb}" "https://repo.zabbix.com/zabbix/${ZBX_VER}/ubuntu/pool/main/z/zabbix-release/${deb}"
  dpkg -i "/tmp/${deb}" >/dev/null; rm -f "/tmp/${deb}"
  apt-get update -y -q >/dev/null
fi
pkgs=(zabbix-agent2)
command -v psql >/dev/null 2>&1 && pkgs+=(zabbix-agent2-plugin-postgresql)
apt-get install -y -q "${pkgs[@]}" >/dev/null

conf=/etc/zabbix/zabbix_agent2.conf
set_conf() { if grep -qE "^#? ?$1=" "$conf"; then sed -i -E "s|^#? ?$1=.*|$1=$2|" "$conf"; else echo "$1=$2" >> "$conf"; fi; }
set_conf Server "${ZBX_SERVER}"
set_conf ServerActive "${ZBX_SERVER}"
set_conf Hostname "${HOSTLABEL}"
systemctl enable zabbix-agent2 >/dev/null 2>&1 || true
systemctl restart zabbix-agent2

if command -v psql >/dev/null 2>&1; then
  cd /tmp
  if [ "$(runuser -u postgres -- psql -XAtqc 'SELECT pg_is_in_recovery()' 2>/dev/null)" = "f" ]; then
    runuser -u postgres -- psql -XAtq -v ON_ERROR_STOP=1 <<SQL
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='${PG_MON_USER}') THEN
    CREATE ROLE ${PG_MON_USER} LOGIN PASSWORD '${PG_MON_PW}' IN ROLE pg_monitor;
  END IF;
END \$\$;
SQL
    echo "  PostgreSQL: monitoring login ${PG_MON_USER} (pg_monitor) ready."
  else
    echo "  PostgreSQL: standby - ${PG_MON_USER} arrives via replication."
  fi
fi
echo "Done. ${HOSTLABEL}: zabbix-agent2 listening on :10050 for ${ZBX_SERVER}."
