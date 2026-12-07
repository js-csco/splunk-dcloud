#!/usr/bin/env python3
# ===========================================================================
# zabbix_bridge.py - custom Splunk alert action: write Splunk / ITSI context
# back into Zabbix.
#
# One script, three modes (param.mode in alert_actions.conf):
#   augment  "[dcloud - Zabbix problem augmentation]" results -> one Zabbix
#            event.acknowledge per row: adds the Splunk message (business
#            impact, likely cause, ITSI episode, routing) to the problem and,
#            when set_severity is filled, raises the problem's severity.
#            Annotated event ids are remembered in the KV store
#            dcloud_zabbix_augment, so a problem is only re-annotated when its
#            fingerprint (impact / cause / episode) changes.
#   health   "[dcloud - ITSI health to Zabbix]" results -> history.push of
#            itsi.health[...] / itsi.status[...] on the Zabbix host
#            "itsi-business-services" (created by zabbix/configure_zabbix.py).
#   ack      ITSI episode action "Acknowledge in Zabbix": acknowledges (and
#            optionally closes) every Zabbix problem of the episode.
#
# Every write is also logged to Splunk as sourcetype zabbix:bridge (index
# berlin_zabbix) for the "Zabbix bridge" dashboard.
#
# Zabbix credentials are read OUT OF REPO from
# $SPLUNK_HOME/var/lib/dcloud/zabbix.env:
#   ZABBIX_API=http://198.18.3.70/api_jsonrpc.php
#   ZABBIX_TOKEN=...                      (API token, preferred) -- or --
#   ZABBIX_USER=Admin / ZABBIX_PASSWORD=...
# Without the file the lab defaults (zabbix-berlin, Admin) are used.
# ===========================================================================
import csv
import gzip
import json
import os
import ssl
import sys
import time
from urllib import request, error, parse

SPLUNK_HOME = os.environ.get("SPLUNK_HOME", "/opt/splunk")
VAR_ENV = os.path.join(SPLUNK_HOME, "var", "lib", "dcloud", "zabbix.env")
DEFAULTS = {"ZABBIX_API": "http://198.18.3.70/api_jsonrpc.php", "ZABBIX_USER": "Admin",
            "ZABBIX_PASSWORD": "C1sco12345"}
ITSI_HOST = "itsi-business-services"
KV_COLLECTION = "dcloud_zabbix_augment"
AUDIT_INDEX = "berlin_zabbix"
MAX_MESSAGE = 2000  # Zabbix stores acknowledge messages up to 2048 chars
_ctx = ssl.create_default_context()
_ctx.check_hostname = False
_ctx.verify_mode = ssl.CERT_NONE


def log(msg):
    sys.stderr.write("zabbix_bridge: %s\n" % msg)


def load_env():
    cfg = dict(DEFAULTS)
    try:
        with open(VAR_ENV) as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    for k in ("ZABBIX_API", "ZABBIX_TOKEN", "ZABBIX_USER", "ZABBIX_PASSWORD"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    return cfg


class ZabbixError(Exception):
    pass


class Zabbix:
    def __init__(self, cfg):
        self.url = cfg["ZABBIX_API"]
        self.token = cfg.get("ZABBIX_TOKEN") or None
        self.session = False
        if not self.token:
            self.token = self.call("user.login", {"username": cfg["ZABBIX_USER"],
                                                  "password": cfg["ZABBIX_PASSWORD"]})
            self.session = True

    def call(self, method, params):
        hdrs = {"Content-Type": "application/json-rpc"}
        if self.token and method != "user.login":
            hdrs["Authorization"] = "Bearer %s" % self.token
        body = json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": 1}).encode()
        req = request.Request(self.url, data=body, headers=hdrs, method="POST")
        with request.urlopen(req, timeout=20, context=_ctx) as r:
            resp = json.loads(r.read().decode())
        if "error" in resp:
            e = resp["error"]
            raise ZabbixError("%s: %s" % (e.get("message"), e.get("data")))
        return resp["result"]

    def close(self):
        if self.session:
            try:
                self.call("user.logout", [])
            except Exception:  # noqa: BLE001
                pass


class Splunk:
    def __init__(self, payload):
        self.uri = (payload.get("server_uri") or "https://127.0.0.1:8089").rstrip("/")
        self.key = payload.get("session_key", "")

    def _req(self, path, data=None, ctype="application/json", method=None):
        hdrs = {"Authorization": "Splunk %s" % self.key}
        if data is not None:
            hdrs["Content-Type"] = ctype
        req = request.Request(self.uri + path, data=data, headers=hdrs, method=method)
        with request.urlopen(req, timeout=30, context=_ctx) as r:
            return r.read().decode()

    def kv_save(self, docs):
        if docs:
            self._req("/servicesNS/nobody/zabbix_bridge/storage/collections/data/%s/batch_save" % KV_COLLECTION,
                      json.dumps(docs).encode())

    def audit(self, events):
        if not events:
            return
        q = parse.urlencode({"index": AUDIT_INDEX, "sourcetype": "zabbix:bridge", "source": "zabbix_bridge",
                             "host": "splunk"})
        body = "\n".join(json.dumps(e, sort_keys=True) for e in events).encode()
        try:
            self._req("/services/receivers/simple?" + q, body, "text/plain")
        except Exception as exc:  # noqa: BLE001
            log("audit write failed: %s" % exc)

    def search(self, spl):
        body = parse.urlencode({"search": spl, "output_mode": "json", "exec_mode": "oneshot",
                                "earliest_time": "-7d", "count": "0"}).encode()
        out = self._req("/services/search/jobs", body, "application/x-www-form-urlencoded")
        return json.loads(out).get("results", [])


def read_results(path):
    if not path or not os.path.exists(path):
        return []
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", newline="") as fh:
        return [{k: v for k, v in row.items() if not k.startswith("__mv_")} for row in csv.DictReader(fh)]


def as_int(v, default=None):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
def mode_augment(z, sp, rows, cfg):
    allow_sev = cfg.get("change_severity", "1") == "1"
    done, audit, failed = [], [], 0
    for row in rows:
        eid = (row.get("event_id") or "").strip()
        msg = (row.get("message") or "").strip()
        if not eid or not msg:
            continue
        params = {"eventids": [eid], "action": 4, "message": msg[:MAX_MESSAGE]}
        sev = as_int(row.get("set_severity"))
        if allow_sev and sev is not None and 0 <= sev <= 5:
            params["action"] |= 8
            params["severity"] = sev
        try:
            z.call("event.acknowledge", params)
        except ZabbixError as exc:
            if "severity" not in params:
                log("event %s: %s" % (eid, exc))
                failed += 1
                continue
            # The API user may lack "change severity" on this host - keep the message.
            log("event %s: severity change refused (%s) - message only" % (eid, exc))
            params = {"eventids": [eid], "action": 4, "message": msg[:MAX_MESSAGE]}
            sev = None
            try:
                z.call("event.acknowledge", params)
            except ZabbixError as exc2:
                log("event %s: %s" % (eid, exc2))
                failed += 1
                continue
        now = int(time.time())
        done.append({"_key": eid, "event_id": eid, "fingerprint": row.get("fingerprint", ""),
                     "host": row.get("host", ""), "business_service": row.get("business_service", ""),
                     "severity_set": "" if sev is None else str(sev), "message": msg[:MAX_MESSAGE],
                     "updated": now})
        audit.append({"action": "augment", "event_id": eid, "host": row.get("host", ""),
                      "ci": row.get("ci", ""), "problem": row.get("problem", ""),
                      "business_service": row.get("business_service", ""),
                      "user_impact": row.get("user_impact", ""), "likely_cause": row.get("likely_cause", ""),
                      "zabbix_severity": row.get("zsev", ""),
                      "severity_set": "" if sev is None else sev, "episode_id": row.get("episode_id", ""),
                      "message": msg[:MAX_MESSAGE]})
    sp.kv_save(done)
    sp.audit(audit)
    log("augment: %d problem(s) annotated, %d failed" % (len(done), failed))
    return 0 if not failed else 1


def mode_health(z, sp, rows, cfg):
    now = int(time.time())
    data, audit = [], []
    for row in rows:
        svc = (row.get("business_service") or "").strip()
        if not svc:
            continue
        q = svc.replace('"', "")
        code = as_int(row.get("status_code"), 5)
        data.append({"host": ITSI_HOST, "key": 'itsi.status["%s"]' % q, "value": str(code), "clock": now})
        health = as_int(row.get("health"))
        if health is not None:
            data.append({"host": ITSI_HOST, "key": 'itsi.health["%s"]' % q, "value": str(health), "clock": now})
        audit.append({"action": "health", "business_service": svc, "health": health, "status_code": code,
                      "status": row.get("status", "")})
    if not data:
        return 0
    data.append({"host": ITSI_HOST, "key": "itsi.bridge.services", "value": str(len(audit)), "clock": now})
    res = z.call("history.push", data)
    bad = [(data[i]["key"], r.get("error")) for i, r in enumerate(res.get("data", [])) if r.get("error")]
    for key, err in bad:
        log("push %s: %s" % (key, err))
    sp.audit(audit)
    log("health: pushed %d value(s) (%d rejected)" % (len(data) - len(bad), len(bad)))
    return 0 if len(bad) < len(data) else 1


def mode_ack(z, sp, rows, cfg):
    ids, groups = set(), set()
    for row in rows:
        for f in ("zabbix_event_id", "orig_zabbix_event_id"):
            for v in (row.get(f) or "").split():
                if v.isdigit():
                    ids.add(v)
        if row.get("itsi_group_id"):
            groups.add(row["itsi_group_id"])
    if not ids and groups:
        flt = " OR ".join('itsi_group_id="%s"' % g.replace('"', "") for g in groups)
        for r in sp.search('search index=itsi_grouped_alerts (%s) zabbix_event_id=* '
                           '| stats count by zabbix_event_id' % flt):
            if str(r.get("zabbix_event_id", "")).isdigit():
                ids.add(str(r["zabbix_event_id"]))
    if not ids:
        log("ack: no Zabbix problems in this episode")
        return 0
    owner = cfg.get("owner") or (rows[0].get("owner") if rows else "") or "ITSI"
    msg = cfg.get("message") or "Acknowledged in Splunk ITSI Episode Review"
    msg = "[Splunk ITSI] %s (episode %s, by %s)" % (msg, ", ".join(sorted(groups)) or "-", owner)
    params = {"eventids": sorted(ids), "action": 2 | 4, "message": msg[:MAX_MESSAGE]}
    if cfg.get("close") == "1":
        try:
            z.call("event.acknowledge", dict(params, action=params["action"] | 1))
            closed = True
        except ZabbixError as exc:
            log("ack: close refused (%s) - acknowledging only" % exc)
            closed = False
    else:
        closed = False
    if not closed:
        try:
            z.call("event.acknowledge", params)
        except ZabbixError as exc:
            # Already acknowledged events make the whole call fail - fall back to a message.
            log("ack: %s - adding message only" % exc)
            z.call("event.acknowledge", dict(params, action=4))
    sp.audit([{"action": "ack", "event_id": e, "episode_id": ", ".join(sorted(groups)), "closed": closed,
               "message": msg} for e in sorted(ids)])
    log("ack: %d Zabbix problem(s) %s" % (len(ids), "closed" if closed else "acknowledged"))
    return 0


MODES = {"augment": mode_augment, "health": mode_health, "ack": mode_ack}


def main():
    if len(sys.argv) < 2 or sys.argv[1] != "--execute":
        log("expected --execute")
        return 2
    try:
        payload = json.load(sys.stdin)
    except Exception as exc:  # noqa: BLE001
        log("bad payload: %s" % exc)
        return 2
    cfg = payload.get("configuration", {}) or {}
    mode = cfg.get("mode", "augment")
    if mode not in MODES:
        log("unknown mode %r" % mode)
        return 2
    rows = read_results(payload.get("results_file"))
    if not rows:
        return 0
    env = load_env()
    try:
        z = Zabbix(env)
    except (ZabbixError, error.URLError, OSError) as exc:
        log("Zabbix API %s unreachable / login failed: %s" % (env["ZABBIX_API"], exc))
        return 1
    try:
        return MODES[mode](z, Splunk(payload), rows, cfg)
    except (ZabbixError, error.URLError, OSError) as exc:
        log("%s failed: %s" % (mode, exc))
        return 1
    finally:
        z.close()


if __name__ == "__main__":
    sys.exit(main())
