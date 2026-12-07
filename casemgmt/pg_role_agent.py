#!/usr/bin/env python3
# ===========================================================================
# pg_role_agent.py - Patroni-style role endpoint on each PostgreSQL node
# (kpsg-nnv-40451 / kpsg-nnv-40452), port 8008. Runs as the postgres OS user
# and talks to the local server over the unix socket (peer auth).
#
# The listener (HAProxy on kpsg-sdv-40453) health-checks GET /primary on both
# nodes and routes :5432 only to the node answering 200, so after a failover
# (pg_promote on the standby) traffic follows the new primary automatically.
#
#   GET /primary  200 if this node is the authoritative primary, else 503
#   GET /replica  200 if this node is a streaming standby, else 503
#   GET /health   200 if PostgreSQL answers at all
#   GET /state    local facts only (JSON) - what the PEER agent reads
#   GET /metrics  one key=value line for Splunk (postgres:metrics)
#
# Split-brain guard: when an old primary comes back after a failover it still
# believes it is primary. Each node compares its WAL timeline with its peer's
# (promotion bumps the timeline); the lower timeline is "stale_primary" and
# answers 503 on /primary, so the listener never routes to it. On equal
# timelines the lower CASEMGMT_PG_PRIORITY wins. demo-chaos.sh casemgmt-recover then
# re-seeds the stale node as a standby (casemgmt-pg-reseed).
#
# Env: CASEMGMT_PG_PEER (peer IP or ip:port), CASEMGMT_PG_PRIORITY (1 = preferred),
#      CASEMGMT_AGENT_PORT (8008), CASEMGMT_NODE (label for /metrics).
# ===========================================================================
import json
import os
import socket
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import urlopen

PORT = int(os.environ.get("CASEMGMT_AGENT_PORT", "8008"))
PEER = os.environ.get("CASEMGMT_PG_PEER", "")
PRIORITY = int(os.environ.get("CASEMGMT_PG_PRIORITY", "1"))
NODE = os.environ.get("CASEMGMT_NODE", socket.gethostname())

_peer_cache = {"t": 0.0, "v": None}


def psql(sql):
    out = subprocess.run(["psql", "-XAtq", "-F", "|", "-d", "postgres", "-c", sql],
                         capture_output=True, text=True, timeout=3)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "psql failed")
    return out.stdout.strip()


def local_state():
    try:
        in_rec = psql("SELECT pg_is_in_recovery()") == "t"
    except Exception as exc:  # noqa: BLE001
        return {"up": False, "error": str(exc)[:200], "priority": PRIORITY}
    st = {"up": True, "in_recovery": in_rec, "priority": PRIORITY}
    try:
        st["connections"] = int(psql("SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend'") or 0)
        if in_rec:
            row = psql("SELECT coalesce((SELECT received_tli FROM pg_stat_wal_receiver), 0), "
                       "coalesce((SELECT status FROM pg_stat_wal_receiver), 'none'), "
                       "coalesce(pg_wal_lsn_diff(pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn()), 0), "
                       "coalesce(extract(epoch FROM now() - pg_last_xact_replay_timestamp()), 0)").split("|")
            st.update(timeline=int(row[0]), receiver=row[1], repl_lag_bytes=int(float(row[2])),
                      replay_delay_s=round(float(row[3]), 1), replicas=0)
        else:
            row = psql("SELECT substr(pg_walfile_name(pg_current_wal_lsn()), 1, 8), "
                       "(SELECT count(*) FROM pg_stat_replication), "
                       "coalesce((SELECT max(pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn)) FROM pg_stat_replication), 0)").split("|")
            st.update(timeline=int(row[0], 16), replicas=int(row[1]), repl_lag_bytes=int(float(row[2])),
                      receiver="none", replay_delay_s=0)
    except Exception as exc:  # noqa: BLE001
        st["error"] = str(exc)[:200]
    return st


def peer_state():
    if not PEER:
        return None
    now = time.time()
    if now - _peer_cache["t"] < 2:
        return _peer_cache["v"]
    try:
        peer = PEER if ":" in PEER else "%s:%d" % (PEER, PORT)
        with urlopen("http://%s/state" % peer, timeout=1) as r:
            v = json.loads(r.read().decode())
    except Exception:  # noqa: BLE001
        v = None
    _peer_cache.update(t=now, v=v)
    return v


def role(st):
    if not st.get("up"):
        return "down"
    if st.get("in_recovery"):
        return "standby"
    peer = peer_state()
    if peer and peer.get("up") and not peer.get("in_recovery"):
        mine, theirs = st.get("timeline", 0), peer.get("timeline", 0)
        if theirs > mine or (theirs == mine and peer.get("priority", 99) < PRIORITY):
            return "stale_primary"
    return "primary"


class Handler(BaseHTTPRequestHandler):
    server_version = "casemgmt-pg-agent/1.0"

    def _send(self, code, body, ctype="text/plain"):
        b = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        path = self.path.split("?")[0]
        st = local_state()
        if path == "/state":
            self._send(200, json.dumps(st), "application/json")
            return
        r = role(st)
        if path == "/primary":
            self._send(200 if r == "primary" else 503, r)
        elif path == "/replica":
            self._send(200 if r == "standby" and st.get("receiver") == "streaming" else 503, r)
        elif path == "/health":
            self._send(200 if st.get("up") else 503, r)
        elif path == "/metrics":
            peer = peer_state()
            self._send(200, "metric_ts=%s source=pg_role_agent node=%s role=%s up=%d timeline=%s "
                            "connections=%s replicas=%s receiver=%s repl_lag_bytes=%s replay_delay_s=%s "
                            "peer=%s peer_up=%d\n" % (
                                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), NODE, r,
                                1 if st.get("up") else 0, st.get("timeline", 0), st.get("connections", 0),
                                st.get("replicas", 0), st.get("receiver", "none"), st.get("repl_lag_bytes", 0),
                                st.get("replay_delay_s", 0), PEER or "none",
                                1 if peer and peer.get("up") else 0))
        else:
            self._send(200, json.dumps(dict(st, role=r)), "application/json")

    def log_message(self, *args):
        return


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
