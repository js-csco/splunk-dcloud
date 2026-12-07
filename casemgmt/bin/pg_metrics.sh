#!/usr/bin/env bash
# ===========================================================================
# pg_metrics.sh - UF scripted input on the Case Management PostgreSQL nodes. Emits the
# local pg_role_agent's view (role, timeline, replication lag, connections) as
# one key=value line -> sourcetype postgres:metrics. If the agent or Postgres is
# down it still emits role=down up=0, so Splunk sees a present value, not a gap.
# ===========================================================================
set -u
out="$(curl -s -m 4 http://127.0.0.1:8008/metrics 2>/dev/null)"
if [ -n "${out}" ]; then
  printf '%s\n' "${out}"
else
  printf 'metric_ts=%s source=pg_role_agent node=%s role=down up=0\n' "$(date -u +%FT%TZ)" "$(hostname)"
fi
