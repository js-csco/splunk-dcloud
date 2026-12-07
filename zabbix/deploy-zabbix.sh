#!/usr/bin/env bash
# ===========================================================================
# deploy-zabbix.sh - run INSIDE the Zabbix LXC (zabbix-berlin). Installs
# Zabbix 7.0 LTS (server + nginx frontend + PostgreSQL + agent 2), installs the
# Splunk HEC alert script, then configures hosts / templates / forwarding via
# the API (configure_zabbix.py). Idempotent - re-run it any time.
#
# Invoked by ubuntu/create-zabbix-container.sh, which passes the Proxmox API
# token and the list of existing containers. By hand inside the container:
#   curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/zabbix/deploy-zabbix.sh | bash
# ===========================================================================
set -euo pipefail

REPO="${DCLOUD_REPO:-js-csco/splunk-dcloud}"; BRANCH="${DCLOUD_BRANCH:-main}"
RAW="https://raw.githubusercontent.com/${REPO}/${BRANCH}"
ZBX_VER="${ZBX_VER:-7.0}"
LAB_PW="${LAB_PW:-C1sco12345}"
DB_PASS="${ZBX_DB_PASS:-${LAB_PW}}"
MY_IP="$(ip -4 -o addr show scope global 2>/dev/null | awk '{sub(/\/.*/,"",$4); print $4; exit}')"
export ZBX_URL="${ZBX_URL:-http://${MY_IP:-198.18.3.70}}"
export ZBX_ADMIN_PW="${LAB_PW}"

echo "== deploy-zabbix on $(hostname) (${MY_IP}) - Zabbix ${ZBX_VER} LTS =="
export DEBIAN_FRONTEND=noninteractive

# The Ubuntu LXC template ships without locales; Zabbix's frontend wants en_US.UTF-8
# (and it silences perl's locale warnings during apt).
if ! locale -a 2>/dev/null | grep -qi '^en_US.utf8$'; then
  apt-get update -y -q
  apt-get install -y -q locales
  sed -i 's/^# *en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen
  locale-gen >/dev/null
  update-locale LANG=en_US.UTF-8
fi
export LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8

if ! dpkg -s zabbix-release >/dev/null 2>&1; then
  . /etc/os-release
  deb="zabbix-release_latest_${ZBX_VER}+ubuntu${VERSION_ID}_all.deb"
  curl -fsSL -o "/tmp/${deb}" "https://repo.zabbix.com/zabbix/${ZBX_VER}/ubuntu/pool/main/z/zabbix-release/${deb}"
  dpkg -i "/tmp/${deb}"; rm -f "/tmp/${deb}"
fi
apt-get update -y -q
# php-pgsql / php-fpm resolve to the distro's PHP (8.1 on 22.04, 8.3 on 24.04).
apt-get install -y -q postgresql zabbix-server-pgsql zabbix-frontend-php php-pgsql php-fpm zabbix-nginx-conf \
  zabbix-sql-scripts zabbix-agent2 fping python3
PHP_FPM="$(systemctl list-unit-files 'php*-fpm.service' --no-legend 2>/dev/null | awk '{print $1; exit}')"
PHP_FPM="${PHP_FPM%.service}"; PHP_FPM="${PHP_FPM:-php-fpm}"

# --- database ---------------------------------------------------------------
systemctl enable --now postgresql >/dev/null 2>&1 || true
for _ in $(seq 1 30); do runuser -u postgres -- pg_isready -q 2>/dev/null && break; sleep 1; done
cd /tmp
if ! runuser -u postgres -- psql -XAtqc "SELECT 1 FROM pg_roles WHERE rolname='zabbix'" | grep -q 1; then
  runuser -u postgres -- psql -XAtqc "CREATE ROLE zabbix LOGIN PASSWORD '${DB_PASS}'"
fi
if ! runuser -u postgres -- psql -XAtqc "SELECT 1 FROM pg_database WHERE datname='zabbix'" | grep -q 1; then
  runuser -u postgres -- createdb -O zabbix -E Unicode -T template0 zabbix
fi
if ! runuser -u postgres -- psql -d zabbix -XAtqc "SELECT 1 FROM pg_tables WHERE tablename='users'" | grep -q 1; then
  echo "Importing the Zabbix schema (takes a minute) ..."
  zcat /usr/share/zabbix-sql-scripts/postgresql/server.sql.gz | runuser -u zabbix -- \
    env PGPASSWORD="${DB_PASS}" psql -q -h localhost -U zabbix zabbix >/dev/null
fi

# --- server -----------------------------------------------------------------
set_conf() { # <file> <key> <value>
  if grep -qE "^#? ?$2=" "$1"; then sed -i -E "s|^#? ?$2=.*|$2=$3|" "$1"; else echo "$2=$3" >> "$1"; fi
}
set_conf /etc/zabbix/zabbix_server.conf DBPassword "${DB_PASS}"
set_conf /etc/zabbix/zabbix_server.conf DBHost localhost
set_conf /etc/zabbix/zabbix_server.conf StartPingers 2

install -d /usr/lib/zabbix/alertscripts
curl -fsSL "${RAW}/zabbix/splunk_hec.py" -o /usr/lib/zabbix/alertscripts/splunk_hec.py
chmod 755 /usr/lib/zabbix/alertscripts/splunk_hec.py

# --- frontend (nginx on :80, setup wizard pre-answered) ----------------------
sed -i -E 's|^#?\s*listen\s+[0-9]+;|        listen          80;|; s|^#?\s*server_name\s+.*;|        server_name     _;|' \
  /etc/zabbix/nginx.conf
rm -f /etc/nginx/sites-enabled/default
cat > /etc/zabbix/web/zabbix.conf.php <<EOF
<?php
\$DB['TYPE']            = 'POSTGRESQL';
\$DB['SERVER']          = 'localhost';
\$DB['PORT']            = '0';
\$DB['DATABASE']        = 'zabbix';
\$DB['USER']            = 'zabbix';
\$DB['PASSWORD']        = '${DB_PASS}';
\$DB['SCHEMA']          = '';
\$DB['ENCRYPTION']      = false;
\$DB['KEY_FILE']        = '';
\$DB['CERT_FILE']       = '';
\$DB['CA_FILE']         = '';
\$DB['VERIFY_HOST']     = false;
\$DB['CIPHER_LIST']     = '';
\$DB['VAULT']           = '';
\$DB['VAULT_URL']       = '';
\$DB['VAULT_PREFIX']    = '';
\$DB['VAULT_DB_PATH']   = '';
\$DB['VAULT_TOKEN']     = '';
\$DB['VAULT_CERT_FILE'] = '';
\$DB['VAULT_KEY_FILE']  = '';
\$DB['DOUBLE_IEEE754']  = true;
\$ZBX_SERVER_NAME       = 'dCloud Zabbix';
\$IMAGE_FORMAT_DEFAULT  = IMAGE_FORMAT_PNG;
EOF
chown www-data:www-data /etc/zabbix/web/zabbix.conf.php
chmod 640 /etc/zabbix/web/zabbix.conf.php
grep -q 'date.timezone' /etc/zabbix/php-fpm.conf || echo 'php_value[date.timezone] = Europe/Zurich' >> /etc/zabbix/php-fpm.conf

# --- local agent 2 (monitors the Zabbix server itself) ------------------------
set_conf /etc/zabbix/zabbix_agent2.conf Server "127.0.0.1"
set_conf /etc/zabbix/zabbix_agent2.conf ServerActive "127.0.0.1"
set_conf /etc/zabbix/zabbix_agent2.conf Hostname "Zabbix server"

systemctl enable zabbix-server zabbix-agent2 nginx "${PHP_FPM}" >/dev/null 2>&1
systemctl restart zabbix-server zabbix-agent2 "${PHP_FPM}" nginx

# --- keepalive: keep this container's MAC learned upstream (see deploy-webapp.sh)
GW="$(ip route 2>/dev/null | awk '/^default/{print $3; exit}')"
cat > /etc/systemd/system/dcloud-keepalive.service <<EOF
[Unit]
Description=dCloud keepalive (periodic gateway ping so this container's MAC stays learned upstream)
After=network-online.target

[Service]
ExecStart=/bin/sh -c 'while true; do ping -c1 -W2 ${GW:-198.18.3.1} >/dev/null 2>&1; sleep 30; done'
Restart=always

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now dcloud-keepalive.service >/dev/null 2>&1 || true

# --- API configuration --------------------------------------------------------
curl -fsSL "${RAW}/zabbix/configure_zabbix.py" -o /usr/local/sbin/configure_zabbix.py
curl -fsSL "${RAW}/zabbix/dashboard.py" -o /usr/local/sbin/dashboard.py
python3 /usr/local/sbin/configure_zabbix.py

echo "Done. Zabbix UI: ${ZBX_URL}/  (Admin / ${LAB_PW})"
