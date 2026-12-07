#!/usr/bin/env python3
# ===========================================================================
# seed_deep_dive.py - create the "Case Management - Deep Dive" in ITSI.
#
# One swim lane per question an operator asks during a Case Management incident, top to
# bottom = user impact first, then front-to-back through the tiers:
#
#   USER IMPACT   Case Management health score, end-to-end /healthz, latency, 5xx,
#                 failing case writes
#   NETSCALER     VIP backends up %, VIP response time, VIP request volume
#   APP TIER      pool nodes up %, pool error rate, per-node latency
#   DATABASE      listener sessions, primary available, replication lag,
#                 DB connections, DB errors
#   PLATFORM      Proxmox reachability
#
# KPI lanes reference the KPIs seed_itsi_demo.py creates (looked up by service +
# KPI title, so they survive re-seeds - just re-run this script afterwards).
#
# MATCHING YOUR EXISTING DEEP DIVE: the deep-dive schema differs between ITSI
# versions, so by default the script reads an existing deep dive whose title
# contains "Directory App" and reuses its settings (time range, lane height,
# graph style, threshold overlay ...) and lane format; only the lanes' service,
# KPI and title are swapped. Pick another template with --template TITLE, or
# --no-template to use the built-in schema.
#
# RUN (after seed_itsi_demo.py):
#   sudo -u splunk /opt/splunk/bin/splunk cmd python3 \
#     /opt/dcloud-splunk/itsi/seed_deep_dive.py --user admin --password C1sco12345 --verbose
# Then: ITSI -> Deep Dives -> "Case Management - Deep Dive".  Idempotent per title.
# ===========================================================================
import argparse
import copy
import json
import os
import sys

from seed_itsi_demo import ITSI, APP_NS, SEC_GRP, CASEMGMT_VIP, CASEMGMT_LISTENER, CASEMGMT_DBS, CASEMGMT_APPS

TITLE = "Case Management - Deep Dive"
DESCRIPTION = ("Case Management front to back: user impact, NetScaler VIP, app server pool, "
               "PostgreSQL listener + cluster, Proxmox.")

VIP, LISTENER = CASEMGMT_VIP[1], CASEMGMT_LISTENER[1]
DB1, DB2 = CASEMGMT_DBS[0][1], CASEMGMT_DBS[1][1]
APP_HOSTS = ",".join(h for h, _ in CASEMGMT_APPS)

# (lane title, service title, KPI title). KPI None = the service health score.
KPI_LANES = [
    ("Case Management - Service Health", "Case Management", None),
    ("Case Management - End-to-End Reachability (/healthz via VIP)", "Case Management", "Reachability"),
    ("Case Management - End-to-End Latency (ms)", "Case Management", "End-to-End Latency"),
    ("Case Management - Error Rate % (VIP 5xx)", "Case Management", "Error Rate %"),
    ("Case Management - Case Writes Failing %", "Case Management", "Case Writes Failing %"),
    ("NetScaler VIP - Backend Servers Up %", VIP, "Backend Servers Up %"),
    ("NetScaler VIP - Response Time (ms)", VIP, "Response Time"),
    ("NetScaler VIP - Request Volume", VIP, "Request Volume"),
    ("App Server Pool - Nodes Up %", "Case Management App Server Pool", "Nodes Up %"),
    ("App Server Pool - Error Rate %", "Case Management App Server Pool", "Pool Error Rate %"),
    ("PostgreSQL Listener - Active DB Sessions", LISTENER, "Active DB Sessions"),
    ("PostgreSQL Cluster - Primary Available", "Case Management PostgreSQL Cluster", "Primary Available"),
    ("PostgreSQL Cluster - Replicas Streaming", "Case Management PostgreSQL Cluster", "Replicas Streaming"),
    ("DB Node 1 - Replication Lag (MB)", DB1, "Replication Lag (MB)"),
    ("DB Node 2 - Replication Lag (MB)", DB2, "Replication Lag (MB)"),
    ("DB Node 1 - DB Connections", DB1, "DB Connections"),
    ("DB Node 2 - DB Connections", DB2, "DB Connections"),
    ("Proxmox Hypervisor - Reachability", "Proxmox Hypervisor", None),
]

# Ad-hoc metric lanes: raw signals with no KPI of their own (one series each).
METRIC_LANES = [
    ("App Servers - Slowest Node Latency (ms)",
     "index=berlin_web sourcetype=casemgmt:access host IN (%s) "
     "| bin _time span=1m | stats avg(latency_ms) as l by _time host "
     "| stats max(l) as slowest_ms by _time | timechart span=1m max(slowest_ms) as slowest_ms" % APP_HOSTS),
    ("App Servers - Requests per Minute",
     "index=berlin_web sourcetype=casemgmt:access host IN (%s) | timechart span=1m count as requests" % APP_HOSTS),
    ("PostgreSQL - Errors / Fatals in DB Log",
     "index=berlin_db sourcetype=postgres:log (ERROR OR FATAL) | timechart span=1m count as db_errors"),
    ("Zabbix - Case Management Problems Raised",
     "index=*_zabbix status=PROBLEM host=kpsg-* | timechart span=5m dc(event_id) as problems"),
]


def kpi_search(svc_key, kpi_key):
    return ("index=itsi_summary itsi_service_id=%s itsi_kpi_id=%s is_service_aggregate=1 "
            "| timechart avg(alert_value) as alert_value latest(alert_severity) as alert_severity "
            "latest(alert_color) as alert_color" % (svc_key, kpi_key))


def builtin_kpi_lane(title, svc_key, kpi_key):
    return {"title": title, "subtitle": "", "laneType": "kpi", "graphType": "line",
            "kpiServiceId": svc_key, "kpiId": kpi_key, "search": kpi_search(svc_key, kpi_key),
            "searchSource": "kpi", "fieldName": "alert_value",
            "thresholdIndicationEnabled": "enabled", "thresholdIndicationType": "stateIndication"}


def builtin_metric_lane(title, search):
    return {"title": title, "subtitle": "", "laneType": "metric", "graphType": "line",
            "search": search, "searchSource": "adhoc",
            "thresholdIndicationEnabled": "disabled"}


def _swap(obj, old_new):
    """Deep-copy obj, replacing every occurrence of each old id string."""
    s = json.dumps(obj)
    for old, new in old_new:
        if old:
            s = s.replace(old, new)
    return json.loads(s)


def lane_kind(lane):
    t = str(lane.get("laneType", lane.get("lane_type", ""))).lower()
    if t:
        return t
    return "kpi" if lane.get("kpiId") else "metric"


class Builder:
    def __init__(self, template):
        self.top, self.kpi_proto, self.metric_proto = {}, None, None
        if not template:
            return
        lanes = template.get("lane_settings_collection") or []
        self.top = {k: v for k, v in template.items()
                    if k not in ("_key", "title", "description", "lane_settings_collection", "focus_id",
                                 "_user", "mod_time", "mod_timestamp", "create_time", "object_type",
                                 "identifying_name", "permissions")}
        self.kpi_proto = next((l for l in lanes if lane_kind(l) == "kpi" and l.get("kpiId")), None)
        self.metric_proto = next((l for l in lanes if lane_kind(l) == "metric"), None)

    def kpi_lane(self, title, svc_key, kpi_key):
        p = self.kpi_proto
        if not p:
            return builtin_kpi_lane(title, svc_key, kpi_key)
        lane = _swap(p, [(p.get("kpiId"), kpi_key), (p.get("kpiServiceId"), svc_key)])
        lane.update(title=title, subtitle="", kpiServiceId=svc_key, kpiId=kpi_key)
        if p.get("kpiId") not in str(p.get("search", "")):
            lane["search"] = kpi_search(svc_key, kpi_key)
        return lane

    def metric_lane(self, title, search):
        if self.metric_proto:
            lane = copy.deepcopy(self.metric_proto)
            lane.update(title=title, subtitle="", search=search)
            return lane
        lane = builtin_metric_lane(title, search)
        if self.kpi_proto:
            # Same look as the template's lanes, but an ad-hoc search.
            base = {k: v for k, v in self.kpi_proto.items()
                    if k not in ("kpiId", "kpiServiceId", "search", "title", "subtitle", "fieldName",
                                 "laneType", "searchSource", "thresholdIndicationEnabled",
                                 "thresholdIndicationType", "laneOverlaySettings")}
            lane = dict(base, **lane)
            lane["graphType"] = base.get("graphType", lane["graphType"])
        return lane


def get_service(itsi, title):
    code, res = itsi._call("GET", "%s/itoa_interface/service" % APP_NS,
                           params={"filter": json.dumps({"title": title}), "fields": "_key,title,kpis"})
    return res[0] if code == 200 and isinstance(res, list) and res else None


def kpi_key(svc, kpi_title):
    for k in svc.get("kpis") or []:
        if kpi_title is None and (k.get("title") == "ServiceHealthScore" or str(k.get("_key", "")).startswith("SHKPI-")):
            return k["_key"]
        if kpi_title is not None and k.get("title") == kpi_title:
            return k["_key"]
    return "SHKPI-%s" % svc["_key"] if kpi_title is None else None


def find_template(itsi, wanted, explicit):
    code, res = itsi._call("GET", "%s/itoa_interface/deep_dive" % APP_NS)
    if code != 200 or not isinstance(res, list):
        sys.stderr.write("  note: cannot list deep dives (HTTP %s) - using the built-in schema.\n" % code)
        return None
    for dd in res:
        t = dd.get("title", "")
        if t != TITLE and (t == wanted if explicit else wanted.lower() in t.lower()):
            return dd
    if explicit:
        sys.stderr.write("  WARN template deep dive '%s' not found - using the built-in schema.\n" % wanted)
    return None


def main():
    ap = argparse.ArgumentParser(description="Create the Case Management deep dive in ITSI.")
    ap.add_argument("--host", default=os.environ.get("SPLUNK_MGMT", "https://localhost:8089"))
    ap.add_argument("--user", default=os.environ.get("SPLUNK_ADMIN_USER", "admin"))
    ap.add_argument("--password", default=os.environ.get("SPLUNK_ADMIN_PASSWORD", "C1sco12345"))
    ap.add_argument("--template", default=None,
                    help="exact title of a deep dive to copy settings/lane format from "
                         "(default: first one whose title contains 'Directory App')")
    ap.add_argument("--no-template", action="store_true", help="use the built-in schema")
    ap.add_argument("--earliest", default=None, help="default time range, e.g. -4h (default: template's or -4h)")
    ap.add_argument("--print", action="store_true", help="print the payload instead of saving it")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    itsi = ITSI(args.host, args.user, args.password, verbose=args.verbose)
    template = None
    if not args.no_template:
        template = find_template(itsi, args.template or "Directory App", bool(args.template))
        if template:
            print("Using '%s' as the template (%d lanes)." % (
                template.get("title"), len(template.get("lane_settings_collection") or [])))
    b = Builder(template)

    lanes, missing, focus = [], [], []
    services = {}
    for lane_title, svc_title, kpi_title in KPI_LANES:
        if svc_title not in services:
            services[svc_title] = get_service(itsi, svc_title)
        svc = services[svc_title]
        k = kpi_key(svc, kpi_title) if svc else None
        if not k:
            missing.append("%s / %s" % (svc_title, kpi_title or "health score"))
            continue
        lanes.append(b.kpi_lane(lane_title, svc["_key"], k))
        if svc["_key"] not in focus:
            focus.append(svc["_key"])
    for lane_title, search in METRIC_LANES:
        lanes.append(b.metric_lane(lane_title, search))

    if missing:
        sys.stderr.write("  WARN skipped lanes (service/KPI not found - run seed_itsi_demo.py first):\n    %s\n"
                         % "\n    ".join(missing))
    if not focus:
        sys.stderr.write("No Case Management services found in ITSI - run seed_itsi_demo.py first.\n")
        return 1

    payload = dict(b.top)
    payload.update(title=TITLE, description=DESCRIPTION, lane_settings_collection=lanes,
                   focus_id=focus[0], is_named=True, sec_grp=payload.get("sec_grp", SEC_GRP),
                   _owner=payload.get("_owner", "nobody"))
    if args.earliest or "earliest_time" not in payload:
        payload["earliest_time"] = args.earliest or "-4h"
        payload["latest_time"] = "now"
    payload.setdefault("acl", {"sharing": "app"})

    if args.print:
        print(json.dumps(payload, indent=2))
        return 0

    code, res = itsi._call("GET", "%s/itoa_interface/deep_dive" % APP_NS,
                           params={"filter": json.dumps({"title": TITLE}), "fields": "_key,title"})
    key = res[0]["_key"] if code == 200 and isinstance(res, list) and res else None
    if key:
        payload["_key"] = key
        code, res = itsi._call("POST", "%s/itoa_interface/deep_dive/%s" % (APP_NS, key),
                               body={"data": json.dumps(payload)})
        action = "updated"
    else:
        code, res = itsi._call("POST", "%s/itoa_interface/deep_dive" % APP_NS,
                               body={"data": json.dumps(payload)})
        action = "created"
    if code not in (200, 201):
        sys.stderr.write("FAILED to save '%s' (HTTP %s): %s\n  -> re-run with --verbose; if your "
                         "ITSI rejects the built-in schema, create any deep dive with one KPI lane "
                         "in the UI and pass its title with --template.\n" % (TITLE, code, str(res)[:600]))
        return 1
    print("%s '%s' with %d lanes. ITSI -> Deep Dives -> %s" % (action, TITLE, len(lanes), TITLE))
    return 0


if __name__ == "__main__":
    sys.exit(main())
