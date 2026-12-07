#!/usr/bin/env bash
# ===========================================================================
# probe_http.sh <url> [node] - end-to-end synthetic HTTP check, run FROM the
# Splunk server. Emits one key=value line on every run (present value, never a
# gap): reachable=1 only for HTTP 200. Also records which backend answered via
# the X-App-Node / X-VIP-Server response headers, so round-robin and failover
# are visible in Splunk.
#   [script://./bin/probe_http.sh http://198.18.3.60/healthz casemgmt]
# ===========================================================================
set -u
URL="${1:?usage: probe_http.sh <url> [node]}"
NODE="${2:-${URL}}"
ts="$(date -u +%FT%TZ)"
hdr="$(mktemp)"
start="$(date +%s%3N)"
code="$(curl -s -o /dev/null -D "${hdr}" -w '%{http_code}' --max-time 5 "${URL}" 2>/dev/null)"
end="$(date +%s%3N)"
[ -n "${code}" ] || code="000"
app_node="$(awk -F': ' 'tolower($1)=="x-app-node"{gsub(/\r/,"",$2); print $2}' "${hdr}")"
vip_server="$(awk -F': ' 'tolower($1)=="x-vip-server"{gsub(/\r/,"",$2); print $2}' "${hdr}")"
rm -f "${hdr}"
reachable=0; [ "${code}" = "200" ] && reachable=1
printf 'metric_ts=%s source=http_probe node=%s url=%s reachable=%s http_status=%s latency_ms=%s app_node=%s vip_server=%s\n' \
  "$ts" "$NODE" "$URL" "$reachable" "$code" "$(( end - start ))" "${app_node:-none}" "${vip_server:-none}"
