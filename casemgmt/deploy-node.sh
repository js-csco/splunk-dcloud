#!/usr/bin/env bash
# ===========================================================================
# deploy-node.sh - run INSIDE one Case Management LXC container. Provisions the node for
# its role, then installs a Universal Forwarder that ships the role's logs +
# host metrics to Splunk, stamped with the node's host label.
#
#   CASEMGMT_ROLE   vip | app | listener | db-primary | db-standby
#   CASEMGMT_HOST   host label in Splunk (kpsg-nnv-40401, ...)
#   CASEMGMT_CI     CI name (CaseMgmt-LOAS-40401-PRD, ...), shown in the app
#
# Roles:
#   vip        HAProxy :80 (the "NetScaler VIP") -> 4 app servers :8080, stats :8404,
#              plus a small synthetic-traffic loop so the app always has load.
#   app        casemgmt/app.py on :8080, DB via the listener.
#   listener   HAProxy :5432 (the PostgreSQL "cluster IP") -> the node whose
#              pg_role_agent answers 200 on /primary, stats :8404.
#   db-*       PostgreSQL with streaming replication + pg_role_agent :8008.
#              db-primary creates the schema; db-standby clones the primary with
#              pg_basebackup. Both are idempotent and never demote a node that
#              holds the newer timeline (see the guard in setup_db_standby).
#
# Invoked by ubuntu/create-casemgmt-containers.sh, or by hand inside a container:
#   curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/casemgmt/deploy-node.sh \
#     | CASEMGMT_ROLE=app CASEMGMT_HOST=kpsg-nnv-40401 CASEMGMT_CI=CaseMgmt-LOAS-40401-PRD bash
# ===========================================================================
set -euo pipefail

REPO="${DCLOUD_REPO:-js-csco/splunk-dcloud}"; BRANCH="${DCLOUD_BRANCH:-main}"
RAW="https://raw.githubusercontent.com/${REPO}/${BRANCH}"
INDEXER="${SPLUNK_INDEXER:-198.18.1.124}"
RECV_PORT="${RECV_PORT:-9997}"
UF_HOME="${SPLUNK_UF_HOME:-/opt/splunkforwarder}"
ADMIN_PW="${SPLUNK_ADMIN_PASSWORD:-C1sco12345}"
UF_URL="${SPLUNK_UF_URL:-https://download.splunk.com/products/universalforwarder/releases/9.2.1/linux/splunkforwarder-9.2.1-78803f08aabb-Linux-x86_64.tgz}"

ROLE="${CASEMGMT_ROLE:?set CASEMGMT_ROLE (vip|app|listener|db-primary|db-standby)}"
HOSTLABEL="${CASEMGMT_HOST:-$(hostname)}"
CI="${CASEMGMT_CI:-${HOSTLABEL}}"

# Topology (same defaults as create-casemgmt-containers.sh).
APP_NODES="${CASEMGMT_APP_NODES:-kpsg-nnv-40401=198.18.3.61 kpsg-nnv-40402=198.18.3.62 kpsg-nnv-40403=198.18.3.63 kpsg-nnv-40404=198.18.3.64}"
DB_NODES="${CASEMGMT_DB_NODES:-kpsg-nnv-40451=198.18.3.66 kpsg-nnv-40452=198.18.3.67}"
LISTENER_IP="${CASEMGMT_LISTENER_IP:-198.18.3.65}"
DB_NAME="${CASEMGMT_DB_NAME:-casemgmt}"; DB_USER="${CASEMGMT_DB_USER:-casemgmt}"; DB_PASS="${CASEMGMT_DB_PASS:-C1sco12345}"
REPL_USER="${CASEMGMT_REPL_USER:-replicator}"; REPL_PASS="${CASEMGMT_REPL_PASS:-C1sco12345}"
SUBNET="${CASEMGMT_ALLOW_SUBNET:-198.18.3.0/24}"

echo "== Case Management deploy-node on $(hostname): role=${ROLE} label=${HOSTLABEL} ci=${CI} =="
export DEBIAN_FRONTEND=noninteractive
APT_UPDATED=0
need() { # <pkg>...  install packages that are missing
  local missing=()
  for p in "$@"; do dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p"); done
  [ "${#missing[@]}" -eq 0 ] && return 0
  [ "${APT_UPDATED}" = 1 ] || { apt-get update -y; APT_UPDATED=1; }
  apt-get install -y "${missing[@]}"
}
need curl wget ca-certificates

db_ip_of() { local n; for n in ${DB_NODES}; do [ "${n%%=*}" = "$1" ] && { echo "${n#*=}"; return; }; done; }
my_db_peer() { local n; for n in ${DB_NODES}; do [ "${n%%=*}" != "${HOSTLABEL}" ] && { echo "${n#*=}"; return; }; done; }
db_priority() { local i=1 n; for n in ${DB_NODES}; do [ "${n%%=*}" = "${HOSTLABEL}" ] && { echo "$i"; return; }; i=$((i+1)); done; echo 9; }
# "ip=CI name" pairs, so the app can say which DB node answered (kpsg-nnv-40451 -> Postgre-PGSSQL-40451-PRD).
db_names_csv() { local n h out=""; for n in ${DB_NODES}; do h="${n%%=*}"; out="${out:+${out},}${n#*=}=Postgre-PGSSQL-${h##*-}-PRD"; done; echo "${out}"; }

write_unit() { # <name> <description> <ExecStart> [extra [Service] lines]
  cat > "/etc/systemd/system/$1.service" <<EOF
[Unit]
Description=$2
After=network-online.target

[Service]
ExecStart=$3
Restart=always
RestartSec=3
${4:-}

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable "$1.service" >/dev/null 2>&1 || true
  systemctl restart "$1.service"
}

# --- HAProxy common: rsyslog writes /var/log/haproxy.log (Ubuntu's packaged
# 49-haproxy.conf), the UF monitors it. Key=value log-format -> Splunk auto-KV.
haproxy_prepare() {
  need haproxy rsyslog
  systemctl enable rsyslog >/dev/null 2>&1 || true
  systemctl restart rsyslog || true
}

# Prints the config only - callers redirect it into the config file.
haproxy_base() {
  cat <<'EOF'
global
    log /dev/log local0
    chroot /var/lib/haproxy
    stats socket /run/haproxy/admin.sock mode 660 level admin
    user haproxy
    group haproxy
    daemon

defaults
    log global
    timeout connect 3s
    timeout client  30m
    timeout server  30m
    default-server inter 2s fall 2 rise 2

listen stats
    mode http
    bind *:8404
    stats enable
    stats uri /stats
    stats refresh 5s
    stats show-legends
EOF
}

install_haproxy_cfg() { # <file with full config>
  haproxy -c -f "$1"
  install -m 644 "$1" /etc/haproxy/haproxy.cfg
  systemctl enable haproxy >/dev/null 2>&1 || true
  systemctl restart haproxy
}

setup_vip() {
  haproxy_prepare
  local cfg; cfg="$(mktemp)"
  {
    haproxy_base
    cat <<'EOF'

frontend casemgmt_vip
    mode http
    bind *:80
    option forwardfor
    log-format "client_ip=%ci frontend=%f backend=%b server=%s status=%ST bytes=%B method=%HM path=%HP Tr=%Tr Tt=%Tt termination=%ts retries=%rc active_conn=%ac"
    http-response set-header X-VIP-Server %s
    default_backend casemgmt_app

backend casemgmt_app
    mode http
    balance roundrobin
    option httpchk GET /healthz/local
    http-check expect status 200
    retry-on conn-failure empty-response
    retries 2
    option redispatch
EOF
    for n in ${APP_NODES}; do printf '    server %s %s:8080 check\n' "${n%%=*}" "${n#*=}"; done
  } > "${cfg}"
  install_haproxy_cfg "${cfg}"; rm -f "${cfg}"
  echo "VIP HAProxy on :80 -> ${APP_NODES}"

  # Synthetic users: a page view every ~5s and a new case every ~minute, so the
  # pool always carries traffic and the 4-way round robin is visible in Splunk.
  cat > /usr/local/bin/casemgmt-traffic <<'EOF'
#!/usr/bin/env bash
i=0
while true; do
  curl -s -o /dev/null -m 5 -A "casemgmt-synthetic/1.0" http://127.0.0.1/ || true
  if [ $((i % 12)) -eq 0 ]; then
    curl -s -o /dev/null -m 5 -A "casemgmt-synthetic/1.0" \
      --data-urlencode "customer=Kunde $((RANDOM % 900 + 100)) AG" \
      --data-urlencode "subject=Synthetic case $(date -u +%H:%M)" http://127.0.0.1/case || true
  fi
  i=$((i + 1)); sleep 5
done
EOF
  chmod +x /usr/local/bin/casemgmt-traffic
  write_unit casemgmt-traffic "Case Management synthetic user traffic through the VIP" /usr/local/bin/casemgmt-traffic
}

setup_listener() {
  haproxy_prepare
  local cfg; cfg="$(mktemp)"
  {
    haproxy_base
    cat <<'EOF'

listen pg_primary
    mode tcp
    bind *:5432
    log-format "client_ip=%ci frontend=%f backend=%b server=%s bytes=%B Tw=%Tw Tc=%Tc Tt=%Tt termination=%ts active_conn=%ac"
    option httpchk GET /primary
    http-check expect status 200
    default-server inter 2s fall 2 rise 2 on-marked-down shutdown-sessions
EOF
    for n in ${DB_NODES}; do printf '    server %s %s:5432 check port 8008\n' "${n%%=*}" "${n#*=}"; done
  } > "${cfg}"
  install_haproxy_cfg "${cfg}"; rm -f "${cfg}"
  echo "Listener HAProxy on :5432 -> current primary of ${DB_NODES}"
}

setup_app() {
  need python3 python3-psycopg2
  mkdir -p /opt/casemgmt /var/log/casemgmt
  curl -fsSL "${RAW}/casemgmt/app.py" -o /opt/casemgmt/app.py
  write_unit casemgmt-app "Case Management application server (${CI})" "/usr/bin/python3 /opt/casemgmt/app.py" \
"Environment=CASEMGMT_PORT=8080
Environment=CASEMGMT_LOG=/var/log/casemgmt/access.log
Environment=CASEMGMT_NODE=${CI}
Environment=CASEMGMT_DB_NAMES=$(db_names_csv)
Environment=DB_HOST=${LISTENER_IP}
Environment=DB_PORT=5432
Environment=DB_NAME=${DB_NAME}
Environment=DB_USER=${DB_USER}
Environment=DB_PASS=${DB_PASS}"
  echo "Case Management app (${CI}) on :8080, DB via listener ${LISTENER_IP}:5432"
}

# --- PostgreSQL -------------------------------------------------------------
pg_common() {
  need postgresql python3
  PG_VER="$(ls /etc/postgresql | sort -V | tail -1)"
  PG_CONF="/etc/postgresql/${PG_VER}/main"
  PG_DATA="/var/lib/postgresql/${PG_VER}/main"
  mkdir -p "${PG_CONF}/conf.d"
  cat > "${PG_CONF}/conf.d/casemgmt.conf" <<EOF
listen_addresses = '*'
wal_level = replica
max_wal_senders = 10
wal_keep_size = '512MB'
hot_standby = on
log_connections = on
log_disconnections = on
log_statement = 'mod'
log_line_prefix = '%m [%p] %u@%d %r '
EOF
  grep -q "casemgmt-demo" "${PG_CONF}/pg_hba.conf" || cat >> "${PG_CONF}/pg_hba.conf" <<EOF
# casemgmt-demo
host    ${DB_NAME}      ${DB_USER}      ${SUBNET}    md5
host    replication     ${REPL_USER}    ${SUBNET}    md5
EOF

  # Re-seeds this node as a standby of <primary_ip>. Used by db-standby below and
  # by demo-chaos.sh casemgmt-recover after a failover. DESTROYS local data.
  cat > /usr/local/sbin/casemgmt-pg-reseed <<EOF
#!/usr/bin/env bash
set -euo pipefail
PRIMARY="\${1:?usage: casemgmt-pg-reseed <primary_ip>}"
echo "Re-seeding \$(hostname) as standby of \${PRIMARY} ..."
for i in \$(seq 1 30); do timeout 2 bash -c ">/dev/tcp/\${PRIMARY}/5432" 2>/dev/null && break; sleep 2; done
systemctl stop postgresql
rm -rf "${PG_DATA}"
install -d -o postgres -g postgres -m 700 "${PG_DATA}"
runuser -u postgres -- pg_basebackup -D "${PG_DATA}" -R -X stream -c fast \\
  -d "host=\${PRIMARY} port=5432 user=${REPL_USER} password=${REPL_PASS} application_name=${HOSTLABEL}"
systemctl start postgresql
echo "\$(hostname) is now a standby of \${PRIMARY}."
EOF
  chmod 755 /usr/local/sbin/casemgmt-pg-reseed

  mkdir -p /opt/casemgmt
  curl -fsSL "${RAW}/casemgmt/pg_role_agent.py" -o /opt/casemgmt/pg_role_agent.py
  systemctl enable postgresql >/dev/null 2>&1 || true
  systemctl restart postgresql
  for _ in $(seq 1 30); do runuser -u postgres -- pg_isready -q 2>/dev/null && break; sleep 1; done
  write_unit casemgmt-pg-agent "Case Management PostgreSQL role agent (:8008, listener health check)" \
    "/usr/bin/python3 /opt/casemgmt/pg_role_agent.py" \
"User=postgres
Environment=CASEMGMT_NODE=${HOSTLABEL}
Environment=CASEMGMT_PG_PEER=$(my_db_peer)
Environment=CASEMGMT_PG_PRIORITY=$(db_priority)
Environment=CASEMGMT_AGENT_PORT=8008"
}

pg_in_recovery() { runuser -u postgres -- psql -XAtqc "SELECT pg_is_in_recovery()" 2>/dev/null; }

setup_db_primary() {
  pg_common
  if [ "$(pg_in_recovery)" = "t" ]; then
    echo "NOTE: ${HOSTLABEL} is currently a STANDBY (a failover happened earlier) - leaving its role as is."
    return 0
  fi
  runuser -u postgres -- psql -v ON_ERROR_STOP=1 -q <<SQL
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='${DB_USER}') THEN
    CREATE ROLE ${DB_USER} LOGIN PASSWORD '${DB_PASS}';
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='${REPL_USER}') THEN
    CREATE ROLE ${REPL_USER} WITH REPLICATION LOGIN PASSWORD '${REPL_PASS}';
  END IF;
END \$\$;
SQL
  runuser -u postgres -- psql -XAtqc "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" | grep -q 1 || \
    runuser -u postgres -- createdb -O "${DB_USER}" "${DB_NAME}"
  runuser -u postgres -- psql -d "${DB_NAME}" -v ON_ERROR_STOP=1 -q <<SQL
CREATE SEQUENCE IF NOT EXISTS cases_ref_seq;
CREATE TABLE IF NOT EXISTS cases (
  id serial PRIMARY KEY,
  ref text UNIQUE NOT NULL,
  customer text NOT NULL,
  subject text NOT NULL,
  status text NOT NULL DEFAULT 'open',
  app_node text,
  src_ip text,
  created_at timestamptz DEFAULT now()
);
ALTER SEQUENCE cases_ref_seq OWNER TO ${DB_USER};
ALTER TABLE cases OWNER TO ${DB_USER};
INSERT INTO cases(ref, customer, subject, status, app_node)
SELECT 'CM-SEED-' || lpad(g::text, 3, '0'), c, s, st, 'seed'
FROM (VALUES (1,'Muster AG','Address change','closed'),
             (2,'Beispiel GmbH','Contract renewal','open'),
             (3,'Nordlicht KG','Invoice dispute','in progress'),
             (4,'Alpenblick SA','New policy','open')) v(g,c,s,st)
WHERE NOT EXISTS (SELECT 1 FROM cases);
SQL
  echo "PostgreSQL PRIMARY ready: db=${DB_NAME} user=${DB_USER}, replication user ${REPL_USER}."
}

setup_db_standby() {
  pg_common
  local primary="${CASEMGMT_PRIMARY_IP:-$(db_ip_of "${DB_NODES%%=*}")}"
  if [ "$(pg_in_recovery)" = "t" ] && [ "${FORCE_RESEED:-0}" != "1" ]; then
    echo "${HOSTLABEL} is already a standby - nothing to re-seed."
    return 0
  fi
  # Guard: this node is a primary. Only re-seed it if the intended primary really
  # IS primary and holds a timeline at least as new - otherwise this node may be
  # the live primary after a failover, and cloning over it would lose data.
  local peer; peer="$(curl -s -m 3 "http://${primary}:8008/state" || true)"
  if ! printf '%s' "${peer}" | grep -q '"in_recovery": false'; then
    if runuser -u postgres -- psql -XAtqc "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" | grep -q 1; then
      echo "WARN: ${primary} is not a primary (state: ${peer:-unreachable}) and ${HOSTLABEL} holds the ${DB_NAME} DB." >&2
      echo "      ${HOSTLABEL} is probably the live primary after a failover - NOT re-seeding it." >&2
      return 0
    fi
    echo "ERROR: primary ${primary} is not ready (state: ${peer:-unreachable}). Deploy the primary first." >&2
    exit 1
  fi
  /usr/local/sbin/casemgmt-pg-reseed "${primary}"
}

case "${ROLE}" in
  vip)        setup_vip;        LOG_MON="/var/log/haproxy.log"; LOG_ST="haproxy:http"; IDX="berlin_web" ;;
  listener)   setup_listener;   LOG_MON="/var/log/haproxy.log"; LOG_ST="haproxy:tcp";  IDX="berlin_db" ;;
  app)        setup_app;        LOG_MON="/var/log/casemgmt/access.log"; LOG_ST="casemgmt:access"; IDX="berlin_web" ;;
  db-primary) setup_db_primary; LOG_MON="/var/log/postgresql/postgresql-*-main.log"; LOG_ST="postgres:log"; IDX="berlin_db" ;;
  db-standby) setup_db_standby; LOG_MON="/var/log/postgresql/postgresql-*-main.log"; LOG_ST="postgres:log"; IDX="berlin_db" ;;
  *) echo "ERROR: unknown CASEMGMT_ROLE=${ROLE}" >&2; exit 2 ;;
esac

# --- keepalive: keep this container's MAC learned upstream (see deploy-webapp.sh)
GW="$(ip route 2>/dev/null | awk '/^default/{print $3; exit}')"
write_unit dcloud-keepalive "dCloud keepalive (periodic gateway ping so this container's MAC stays learned upstream)" \
  "/bin/sh -c 'while true; do ping -c1 -W2 ${GW:-198.18.3.1} >/dev/null 2>&1; sleep 30; done'"

# --- Universal Forwarder ------------------------------------------------------
if [ ! -x "${UF_HOME}/bin/splunk" ]; then
  tmp="$(mktemp /tmp/uf-XXXXXX.tgz)"
  echo "Downloading UF: ${UF_URL}"
  wget -qO "$tmp" "${UF_URL}" || { echo "ERROR: UF download failed; set SPLUNK_UF_URL." >&2; rm -f "$tmp"; exit 1; }
  tar -xzf "$tmp" -C /opt; rm -f "$tmp"
fi
mkdir -p "${UF_HOME}/etc/system/local"
cat > "${UF_HOME}/etc/system/local/outputs.conf" <<EOF
[tcpout]
defaultGroup = dcloud_indexers

[tcpout:dcloud_indexers]
server = ${INDEXER}:${RECV_PORT}
EOF

TA="${UF_HOME}/etc/apps/TA-dcloud-casemgmt"
mkdir -p "${TA}/bin" "${TA}/local"
curl -fsSL "${RAW}/splunk/apps/infra_monitoring/bin/collect_host_metrics.sh" -o "${TA}/bin/collect_host_metrics.sh"
curl -fsSL "${RAW}/splunk/uf-apps/TA-dcloud-host/bin/collect_processes.sh"   -o "${TA}/bin/collect_processes.sh"
curl -fsSL "${RAW}/casemgmt/bin/haproxy_stats.sh" -o "${TA}/bin/haproxy_stats.sh"
curl -fsSL "${RAW}/casemgmt/bin/pg_metrics.sh"    -o "${TA}/bin/pg_metrics.sh"
chmod +x "${TA}/bin/"*.sh
{
  cat <<EOF
[monitor://${LOG_MON}]
index = ${IDX}
sourcetype = ${LOG_ST}
host = ${HOSTLABEL}
disabled = 0

[script://./bin/collect_host_metrics.sh berlin]
index = berlin_metrics
sourcetype = linux:metrics
host = ${HOSTLABEL}
interval = 60
disabled = 0

[script://./bin/collect_processes.sh]
index = ${IDX}
sourcetype = linux:ps
host = ${HOSTLABEL}
interval = 60
disabled = 0
EOF
  case "${ROLE}" in
    vip|listener) cat <<EOF

[script://./bin/haproxy_stats.sh]
index = ${IDX}
sourcetype = haproxy:stats
host = ${HOSTLABEL}
interval = 30
disabled = 0
EOF
    ;;
    db-*) cat <<EOF

[script://./bin/pg_metrics.sh]
index = berlin_db
sourcetype = postgres:metrics
host = ${HOSTLABEL}
interval = 30
disabled = 0
EOF
    ;;
  esac
} > "${TA}/local/inputs.conf"

if [ ! -f "${UF_HOME}/etc/passwd" ]; then
  cat > "${UF_HOME}/etc/system/local/user-seed.conf" <<EOF
[user_info]
USERNAME = admin
PASSWORD = ${ADMIN_PW}
EOF
  "${UF_HOME}/bin/splunk" start --accept-license --answer-yes --no-prompt
  "${UF_HOME}/bin/splunk" enable boot-start --accept-license --answer-yes --no-prompt 2>/dev/null || true
else
  "${UF_HOME}/bin/splunk" restart --accept-license --answer-yes --no-prompt
fi

echo "Done. ${HOSTLABEL} (${CI}) role=${ROLE}; UF -> ${INDEXER}:${RECV_PORT}, ${LOG_ST} -> ${IDX}"
