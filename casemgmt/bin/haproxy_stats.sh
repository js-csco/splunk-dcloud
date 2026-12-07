#!/usr/bin/env bash
# ===========================================================================
# haproxy_stats.sh - UF scripted input on the Case Management VIP and listener. Reads the
# local HAProxy stats CSV (:8404) and emits one key=value line per backend
# server + backend total -> sourcetype haproxy:stats.
#   status=UP|DOWN|MAINT|NOLB   scur=current sessions   stot=total sessions
#   chkfail=failed checks       lastchg=seconds since last state change
# If HAProxy itself is down, one line with proxy=haproxy status=DOWN is emitted
# so the dashboards/KPIs see a present "down" rather than a data gap.
# ===========================================================================
set -u
URL="${1:-http://127.0.0.1:8404/stats;csv}"
ts="$(date -u +%FT%TZ)"
csv="$(curl -s -m 3 "${URL}" 2>/dev/null)"
if [ -z "${csv}" ]; then
  printf 'metric_ts=%s source=haproxy_stats proxy=haproxy server=haproxy status=DOWN\n' "$ts"
  exit 0
fi
printf '%s\n' "${csv}" | awk -F, -v ts="$ts" '
  NR == 1 { sub(/^# /, ""); for (i = 1; i <= NF; i++) col[$i] = i; next }
  $1 == "stats" || $2 == "FRONTEND" || $1 == "" { next }
  {
    st = $col["status"]; gsub(/ /, "_", st)
    printf "metric_ts=%s source=haproxy_stats proxy=%s server=%s status=%s scur=%s smax=%s stot=%s chkfail=%s downtime=%s lastchg=%s rate=%s\n",
      ts, $col["pxname"], $col["svname"], st, $col["scur"]+0, $col["smax"]+0, $col["stot"]+0,
      $col["chkfail"]+0, $col["downtime"]+0, $col["lastchg"]+0, $col["rate"]+0
  }'
