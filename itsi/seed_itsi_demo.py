#!/usr/bin/env python3
# ===========================================================================
# seed_itsi_demo.py - populate IT Essentials Work / ITSI with demo content.
#
# ITE-W / ITSI ships EMPTY: installing the app gives you the engine but no
# Entities, Services, or KPIs. Unlike the rest of this lab (plain config files
# that apply.sh rebuilds every session), ITSI's content lives in the KV store
# and is created through the ITSI REST API - which is what this script does.
#
# It creates, idempotently (matched by title):
#   * Entities   - the lab hosts, tagged with host + site.
#   * Services   - "London Infrastructure", "Berlin Infrastructure",
#                  "Web Service (Berlin)" - each with an entity rule so the
#                  right hosts attach automatically.
#   * KPIs       - ad-hoc KPIs over data already flowing in the lab
#                  (CPU %, Memory %, HTTP request volume).
#   * Case Management      - the 8-container app (ubuntu/create-casemgmt-containers.sh):
#                  one service per node, the App Server Pool and PostgreSQL
#                  Cluster tiers, and the Case Management business service under Berlin.
#
# RUN IT ONCE, AFTER ITE-W IS INSTALLED AND SPLUNK HAS RESTARTED:
#   sudo -u splunk /opt/splunk/bin/splunk cmd python3 \
#     /opt/dcloud-splunk/itsi/seed_itsi_demo.py --user admin --password C1sco12345
# (or from anywhere with network to the box: --host https://198.18.1.124:8089)
#
# NOTE: use `splunk cmd python3`, NOT `/opt/splunk/bin/python3` directly - the
# latter picks up the system OpenSSL and fails to import ssl. `splunk cmd` sets
# Splunk's LD_LIBRARY_PATH so the bundled Python's ssl loads. (System /usr/bin/
# python3 also works, since this script only uses the standard library.)
#
# CAVEAT: ITSI's REST schema shifts between versions. This targets the 4.x/5.x
# itoa_interface API. If the server rejects an object, run with --verbose to see
# the exact error body, then adjust the MODEL / KPI_TEMPLATE below. Entities and
# Services are the stable part; KPIs are the version-sensitive part.
# ===========================================================================
import argparse
import json
import os
import ssl
import sys
import uuid
from urllib import request, parse, error

SEC_GRP = "default_itsi_security_group"   # ITSI's built-in "Global" team
APP_NS = "servicesNS/nobody/itsi"         # ITSI objects live in the itsi app

# --- The demo model --------------------------------------------------------
# Entities to register. (host, site, role, description)
ENTITIES = [
    ("desktop-london",  "london", "client",     "Linux desktop client (London)"),
    ("ubuntu-london",   "london", "server",     "Ubuntu server (London)"),
    ("cat8kv-london",   "london", "router",     "Cisco Catalyst 8000v router (London)"),
    ("proxmox-berlin",  "berlin", "hypervisor", "Proxmox hypervisor (Berlin)"),
    ("webapp-berlin",   "berlin", "webserver",  "Web-app container (Berlin)"),
    ("db-berlin",       "berlin", "database",   "PostgreSQL container (Berlin)"),
    ("ubuntu-berlin",   "berlin", "server",     "Ubuntu server (Berlin)"),
    ("cat8kv-berlin",   "berlin", "router",     "Cisco Catalyst 8000v router (Berlin)"),
    ("splunk",          "loc1",   "splunk",     "Splunk server (Location 1)"),
    # Case Management (ubuntu/create-casemgmt-containers.sh) - 8 LXCs on proxmox-berlin.
    ("kpsg-nnv-40165",  "berlin", "casemgmt-vip",      "CaseMgmt-VIPGB-40165-PRD - NetScaler VIP (HAProxy), 198.18.3.60"),
    ("kpsg-nnv-40401",  "berlin", "casemgmt-app",      "CaseMgmt-LOAS-40401-PRD - application server, 198.18.3.61"),
    ("kpsg-nnv-40402",  "berlin", "casemgmt-app",      "CaseMgmt-LOAS-40402-PRD - application server, 198.18.3.62"),
    ("kpsg-nnv-40403",  "berlin", "casemgmt-app",      "CaseMgmt-LOAS-40403-PRD - application server, 198.18.3.63"),
    ("kpsg-nnv-40404",  "berlin", "casemgmt-app",      "CaseMgmt-LOAS-40404-PRD - application server, 198.18.3.64"),
    ("kpsg-sdv-40453",  "berlin", "casemgmt-listener", "Postgre-CLGRP-40453-PRD - PostgreSQL listener (HAProxy), 198.18.3.65"),
    ("kpsg-nnv-40451",  "berlin", "casemgmt-db",       "Postgre-PGSSQL-40451-PRD - PostgreSQL node, 198.18.3.66"),
    ("kpsg-nnv-40452",  "berlin", "casemgmt-db",       "Postgre-PGSSQL-40452-PRD - PostgreSQL node, 198.18.3.67"),
]

# --- Case Management service definitions ----------------------------------------------
# Built by helpers because the tree has 8 near-identical node services. Every
# Case Management KPI carries an opts dict (8th tuple element) so kpi_payload sets ITSI's
# `urgency` explicitly: gating KPIs 11, enrichment 0.
CASEMGMT_APPS = [("kpsg-nnv-40401", "CaseMgmt-LOAS-40401-PRD"), ("kpsg-nnv-40402", "CaseMgmt-LOAS-40402-PRD"),
              ("kpsg-nnv-40403", "CaseMgmt-LOAS-40403-PRD"), ("kpsg-nnv-40404", "CaseMgmt-LOAS-40404-PRD")]
CASEMGMT_DBS = [("kpsg-nnv-40451", "Postgre-PGSSQL-40451-PRD"), ("kpsg-nnv-40452", "Postgre-PGSSQL-40452-PRD")]
CASEMGMT_VIP = ("kpsg-nnv-40165", "CaseMgmt-VIPGB-40165-PRD")
CASEMGMT_LISTENER = ("kpsg-sdv-40453", "Postgre-CLGRP-40453-PRD")
# Child node services weigh in lightly on their pool so ONE dead node degrades
# the pool via its "Nodes Up %" KPI instead of turning it red.
CASEMGMT_NODE_DEP_URGENCY = 3


def _mk(title, search, field, agg, unit, medium, critical, **opts):
    return (title, search, field, agg, unit, medium, critical, dict(opts, set_urgency=True))


def _probe(host):
    return ("index=berlin_web sourcetype=port:probe host=%s "
            "| stats count as c latest(open) as o | eval up=if(c>0 AND o=1,100,0)" % host)


def _nodes_up(hosts):
    # % of the pool's nodes whose port probe answered most recently. A node with
    # no probe rows counts as down (fixed denominator).
    return ("index=berlin_web sourcetype=port:probe host IN (%s) | stats latest(open) as o by host "
            "| stats sum(o) as n | fillnull value=0 n | eval up=round(100*n/%d)" % (",".join(hosts), len(hosts)))


def _host_kpis(host):
    return [
        _mk("CPU Utilization",    "index=berlin_metrics sourcetype=linux:metrics host=%s" % host, "cpu_pct",      "avg", "%", 70, 90),
        _mk("Memory Utilization", "index=berlin_metrics sourcetype=linux:metrics host=%s" % host, "mem_used_pct", "avg", "%", 70, 90),
    ]


def casemgmt_services():
    svcs = []
    vh, vci = CASEMGMT_VIP
    svcs.append({"title": vci, "desc": "Case Management NetScaler VIP (HAProxy :80 on %s) - load-balances the 4 app servers." % vh,
                 "rule": ("host", vh), "depends_on": ["Proxmox Hypervisor"], "kpis": [
        _mk("Reachability", _probe(vh), "up", "max", "%", 50, 90),
        _mk("Backend Servers Up %", "index=berlin_web sourcetype=haproxy:stats host=%s proxy=casemgmt_app server!=BACKEND "
            "| stats latest(status) as st by server | eval u=if(match(st,\"^UP\"),100,0)" % vh, "u", "avg", "%", 0, 0, thr="ha"),
        _mk("Request Volume", "index=berlin_web sourcetype=haproxy:http host=%s" % vh, "count", "count", "req", 0, 0),
        _mk("HTTP Errors (5xx)", "index=berlin_web sourcetype=haproxy:http host=%s status>=500" % vh, "count", "count", "errors", 5, 25),
        _mk("Response Time", "index=berlin_web sourcetype=haproxy:http host=%s" % vh, "Tt", "avg", "ms", 500, 1500),
    ] + _host_kpis(vh)})

    for host, ci in CASEMGMT_APPS:
        svcs.append({"title": ci, "desc": "Case Management application server %s (:8080)." % host,
                     "rule": ("host", host), "depends_on": ["Proxmox Hypervisor"], "kpis": [
            _mk("Reachability", _probe(host), "up", "max", "%", 50, 90),
            _mk("Request Volume", "index=berlin_web sourcetype=casemgmt:access host=%s" % host, "count", "count", "req", 0, 0),
            _mk("HTTP Errors (5xx)", "index=berlin_web sourcetype=casemgmt:access host=%s status>=500" % host, "count", "count", "errors", 5, 25),
            _mk("Response Latency", "index=berlin_web sourcetype=casemgmt:access host=%s" % host, "latency_ms", "avg", "ms", 300, 1000),
        ] + _host_kpis(host)})
    svcs.append({"title": "Case Management App Server Pool", "desc": "The 4 Case Management application servers behind the VIP.",
                 "rule": ("role", "casemgmt-app"), "depends_on": [ci for _, ci in CASEMGMT_APPS],
                 "dep_urgency": {ci: CASEMGMT_NODE_DEP_URGENCY for _, ci in CASEMGMT_APPS}, "kpis": [
        _mk("Nodes Up %", _nodes_up([h for h, _ in CASEMGMT_APPS]), "up", "max", "%", 0, 0, thr="ha", gating=True),
        _mk("Pool Error Rate %", "index=berlin_web sourcetype=casemgmt:access | eval err=if(status>=500,100,0)", "err", "avg", "%", 5, 20, tod=(2, 10)),
        _mk("Pool Request Volume", "index=berlin_web sourcetype=casemgmt:access", "count", "count", "req", 0, 0),
    ]})

    for host, ci in CASEMGMT_DBS:
        svcs.append({"title": ci, "desc": "Case Management PostgreSQL node %s (streaming replication)." % host,
                     "rule": ("host", host), "depends_on": ["Proxmox Hypervisor"], "kpis": [
            _mk("Reachability", _probe(host), "up", "max", "%", 50, 90),
            _mk("Replication Lag (MB)", "index=berlin_db sourcetype=postgres:metrics host=%s | eval lag_mb=round(repl_lag_bytes/1048576,2)" % host,
                "lag_mb", "max", "MB", 16, 64),
            _mk("DB Connections", "index=berlin_db sourcetype=postgres:metrics host=%s" % host, "connections", "max", "conns", 80, 95),
            _mk("DB Errors", "index=berlin_db sourcetype=postgres:log host=%s (ERROR OR FATAL)" % host, "count", "count", "errors", 1, 10),
        ] + _host_kpis(host)})
    db_hosts = ",".join(h for h, _ in CASEMGMT_DBS)
    svcs.append({"title": "Case Management PostgreSQL Cluster", "desc": "Primary + streaming standby behind the listener.",
                 "rule": ("role", "casemgmt-db"), "depends_on": [ci for _, ci in CASEMGMT_DBS],
                 "dep_urgency": {ci: CASEMGMT_NODE_DEP_URGENCY for _, ci in CASEMGMT_DBS}, "kpis": [
        _mk("Nodes Up %", _nodes_up([h for h, _ in CASEMGMT_DBS]), "up", "max", "%", 0, 0, thr="ha", gating=True),
        # A cluster without an authoritative primary cannot take writes -> RED.
        _mk("Primary Available", "index=berlin_db sourcetype=postgres:metrics host IN (%s) | stats latest(role) as r by host "
            "| eval p=if(r==\"primary\",1,0) | stats max(p) as p | fillnull value=0 p | eval up=p*100" % db_hosts,
            "up", "max", "%", 0, 0, thr="up", gating=True),
        _mk("Replicas Streaming", "index=berlin_db sourcetype=postgres:metrics host IN (%s) role=primary" % db_hosts,
            "replicas", "max", "", 0, 0),
    ]})

    lh, lci = CASEMGMT_LISTENER
    svcs.append({"title": lci, "desc": "Case Management PostgreSQL listener (HAProxy :5432 on %s) - routes to the current primary." % lh,
                 "rule": ("host", lh), "depends_on": ["Proxmox Hypervisor"], "kpis": [
        _mk("Reachability", _probe(lh), "up", "max", "%", 50, 90),
        _mk("Active DB Sessions", "index=berlin_db sourcetype=haproxy:stats host=%s proxy=pg_primary server=BACKEND" % lh, "scur", "max", "sess", 0, 0),
        _mk("Session Volume", "index=berlin_db sourcetype=haproxy:tcp host=%s" % lh, "count", "count", "sess", 0, 0),
    ] + _host_kpis(lh)})

    svcs.append({"title": "Case Management", "desc": "Case Management business service: VIP -> 4 app servers -> listener -> PostgreSQL cluster.",
                 "rule": None, "depends_on": [vci, "Case Management App Server Pool", lci, "Case Management PostgreSQL Cluster"], "kpis": [
        # END-TO-END: Splunk server -> VIP /healthz, 200 only if the whole chain
        # (VIP, an app server, the listener and a writable primary) works.
        _mk("Reachability", "index=berlin_web sourcetype=casemgmt:probe | stats count as c latest(reachable) as r "
            "| eval up=if(c>0 AND r=1,100,0)", "up", "max", "%", 50, 90),
        _mk("End-to-End Latency", "index=berlin_web sourcetype=casemgmt:probe", "latency_ms", "avg", "ms", 500, 1500, tod=(250, 800)),
        _mk("Error Rate %", "index=berlin_web sourcetype=haproxy:http host=%s | eval err=if(status>=500,100,0)" % vh, "err", "avg", "%", 5, 20, tod=(2, 10)),
        _mk("Case Writes Failing %", "index=berlin_web sourcetype=casemgmt:access action=create_case "
            "| eval fail=if(ok=\"true\",0,100)", "fail", "avg", "%", 10, 50, tod=(5, 25)),
    ]})
    return svcs

# --- The service tree ------------------------------------------------------
# Each service is a dict:
#   title       - unique service name
#   desc        - description
#   rule        - (field, value) entity rule for the entity inventory view, or None
#   kpis        - list of KPI specs (may be empty for pure branch/rollup nodes)
#   depends_on  - list of child service TITLES whose health rolls up into this one
#
# KPI spec: (title, base_search, threshold_field, aggregate, unit, medium, critical)
#   The base_search is fully scoped (index + host filters), so KPI values do not
#   depend on entity-rule matching. medium/critical are ascending thresholds tuned
#   so normal lab activity reads green.
#
# Services are created in list order: every child appears BEFORE the parent that
# depends on it, so dependency keys resolve.
SERVICES = [
    # ---- shared infrastructure (created first: the app tiers depend on it) --
    # Both containers RUN ON Proxmox, so Web and DB each depend on the
    # hypervisor. Proxmox down -> both tiers degrade -> Directory App -> Berlin.
    {"title": "Proxmox Hypervisor", "desc": "Berlin Proxmox hypervisor - hosts the app containers.",
     "rule": ("role", "hypervisor"), "depends_on": [], "kpis": [
        # Reachability %: active TCP probe of the Proxmox management UI (8006) from
        # the Splunk server (probe_ports.sh) - always present, no agent needed.
        # Hypervisor up -> open=1 (GREEN); host down -> open=0 (RED). This is the
        # GATING health for the tier the containers run on.
        ("Reachability", "index=berlin_web sourcetype=port:probe host=proxmox-berlin | stats count as c latest(open) as o | eval up=if(c>0 AND o=1,100,0)", "up", "max", "%", 50, 90),
        # Enrichment (informational; does not gate - Reachability does):
        ("Proxmox Event Volume", "index=berlin_proxmox", "count", "count", "events", 0, 0),
        # Node resource KPIs from the API poll (poll_proxmox.py metrics -> proxmox:metrics,
        # already flowing). Subject is otype=node/oname, NOT host (host=the collector).
        # avg -> adaptive-thresholding candidates with --adaptive.
        ("Node CPU %",    "index=berlin_metrics sourcetype=proxmox:metrics otype=node", "cpu_pct",       "avg", "%", 70, 90),
        ("Node Memory %", "index=berlin_metrics sourcetype=proxmox:metrics otype=node", "mem_used_pct",  "avg", "%", 70, 90),
        ("Node Disk %",   "index=berlin_metrics sourcetype=proxmox:metrics otype=node", "disk_used_pct", "avg", "%", 80, 90),
        # Host-UF KPIs (install-uf-proxmox.sh -> linux:ps / linux:services on the Proxmox
        # host). These read null until that UF is installed; kept as enrichment (importance
        # 0, gap benign) so an absent host UF never drags the hypervisor's health.
        ("Host Process Count", "index=berlin_linux sourcetype=linux:ps host=proxmox-berlin event=process", "pid", "dc", "procs", 0, 0),
        ("PVE Services Down",  "index=berlin_linux sourcetype=linux:services host=proxmox-berlin unit IN (\"pveproxy.service\",\"pvedaemon.service\",\"pve-cluster.service\") | eval bad=if(sub==\"running\",0,100)", "bad", "max", "%", 50, 90),
        # Host load from the Proxmox host UF (install-uf-proxmox.sh); the API node
        # metrics have CPU/mem but not load average. Enrichment, reads null until the UF.
        ("Host Load (1m)",     "index=berlin_metrics sourcetype=linux:metrics host=proxmox-berlin", "load1", "avg", "", 4, 8),
        # SNMP stays on the SNMP dashboard, not a service KPI (optional add-on).
     ]},
    # ---- app tiers (carry KPIs; depend on the hypervisor they run on) ------
    {"title": "Web Service (Berlin)", "desc": "The Berlin web application container.",
     "rule": ("role", "webserver"), "depends_on": ["Proxmox Hypervisor"], "kpis": [
        # Reachability %: an ACTIVE TCP probe of the web port (8080), run FROM the
        # Splunk server every 60s (see infra_monitoring/bin/probe_ports.sh). It
        # emits a PRESENT open=1/0 on every tick - so a down container reads open=0
        # (RED), not a data gap that ITSI paints amber; an idle-but-up app reads
        # open=1 (GREEN); and a crashed app on a still-running container is caught
        # too (port stops answering). latest(open) = the most recent probe result.
        ("Reachability",        "index=berlin_web sourcetype=port:probe host=webapp-berlin | stats count as c latest(open) as o | eval up=if(c>0 AND o=1,100,0)", "up", "max", "%", 50, 90),
        # Enrichment (informational; Reachability gates). Response Latency is an
        # averaged metric -> good candidate for adaptive/ML thresholds (--adaptive).
        ("Response Latency",    "index=berlin_web sourcetype=webapp:probe",              "latency_ms", "avg", "ms", 500, 1500, {"tod": (250, 800)}),
        ("HTTP Request Volume", "index=berlin_web sourcetype=webapp:access",             "count", "count", "req",    0, 0),
        ("HTTP Errors (5xx)",   "index=berlin_web sourcetype=webapp:access status>=500", "count", "count", "errors", 5,     25),
        # Container resources (the webapp-berlin LXC's own view, from its in-container
        # UF -> linux:metrics host=webapp-berlin). Enrichment; avg -> adaptive-capable.
        ("CPU Utilization",    "index=berlin_metrics sourcetype=linux:metrics host=webapp-berlin", "cpu_pct",       "avg", "%", 70, 90),
        ("Memory Utilization", "index=berlin_metrics sourcetype=linux:metrics host=webapp-berlin", "mem_used_pct",  "avg", "%", 70, 90),
        ("Disk Usage",         "index=berlin_metrics sourcetype=linux:metrics host=webapp-berlin", "disk_used_pct", "avg", "%", 80, 90),
        ("Load Average (1m)",  "index=berlin_metrics sourcetype=linux:metrics host=webapp-berlin", "load1",         "avg", "",  4,  8),
     ]},
    {"title": "Database Service (Berlin)", "desc": "The Berlin PostgreSQL container.",
     "rule": ("role", "database"), "depends_on": ["Proxmox Hypervisor"], "kpis": [
        # Reachability %: an ACTIVE TCP probe of the Postgres port (5432), run FROM
        # the Splunk server every 60s (probe_ports.sh). Emits a PRESENT open=1/0 on
        # every tick: DB container/process down -> open=0 (decisive RED, not an
        # amber gap); idle-but-healthy DB -> open=1 (GREEN, the fix for "low just
        # because nothing is happening"); Postgres crashed on a live container is
        # caught too. This is a real service check, not an event-volume proxy.
        ("Reachability", "index=berlin_web sourcetype=port:probe host=db-berlin | stats count as c latest(open) as o | eval up=if(c>0 AND o=1,100,0)", "up", "max", "%", 50, 90),
        # Enrichment (informational; Reachability gates):
        ("DB Errors",       "index=berlin_db sourcetype=postgres:log (ERROR OR FATAL)", "count", "count", "errors", 1, 10),
        ("DB Connections",  "index=berlin_db sourcetype=postgres:log \"connection authorized\"", "count", "count", "conns", 0, 0),
        ("DB Log Volume",   "index=berlin_db sourcetype=postgres:log", "count", "count", "events", 0, 0),
        # Container resources (the db-berlin LXC's own view, from its in-container UF).
        ("CPU Utilization",    "index=berlin_metrics sourcetype=linux:metrics host=db-berlin", "cpu_pct",       "avg", "%", 70, 90),
        ("Memory Utilization", "index=berlin_metrics sourcetype=linux:metrics host=db-berlin", "mem_used_pct",  "avg", "%", 70, 90),
        ("Disk Usage",         "index=berlin_metrics sourcetype=linux:metrics host=db-berlin", "disk_used_pct", "avg", "%", 80, 90),
        ("Load Average (1m)",  "index=berlin_metrics sourcetype=linux:metrics host=db-berlin", "load1",         "avg", "",  4,  8),
     ]},
    {"title": "Ubuntu Berlin", "desc": "Ubuntu server host (Berlin).",
     "rule": ("host", "ubuntu-berlin"), "depends_on": [], "kpis": [
        # Reachability %: the UF ships linux:metrics every 60s, so recent data =
        # host up. Works on DHCP (no static IP / SSH needed - the host label is
        # fixed). stats count always returns a row, so host down -> up=0 (RED).
        ("Reachability",       "index=berlin_metrics sourcetype=linux:metrics host=ubuntu-berlin | stats count as c | eval up=if(c>0,100,0)", "up", "max", "%", 50, 90),
        # Enrichment (informational; Reachability gates). CPU/mem/disk are averaged
        # metrics -> adaptive/ML thresholds apply with --adaptive.
        ("CPU Utilization",    "index=berlin_metrics sourcetype=linux:metrics host=ubuntu-berlin", "cpu_pct",       "avg", "%", 70, 90),
        ("Memory Utilization", "index=berlin_metrics sourcetype=linux:metrics host=ubuntu-berlin", "mem_used_pct",  "avg", "%", 70, 90),
        ("Disk Usage",         "index=berlin_metrics sourcetype=linux:metrics host=ubuntu-berlin", "disk_used_pct", "avg", "%", 80, 90),
        ("Load Average (1m)",  "index=berlin_metrics sourcetype=linux:metrics host=ubuntu-berlin", "load1", "avg", "", 4, 8),
     ]},
    {"title": "Router Berlin", "desc": "Cisco Catalyst 8000v router (Berlin).",
     "rule": ("host", "cat8kv-berlin"), "depends_on": [], "kpis": [
        # Reachability %: active TCP probe of the router's SSH port from the Splunk
        # server - the gating health. Router down -> open=0 (RED), regardless of
        # whether the SSH poll or SNMP happen to have data.
        ("Reachability", "index=berlin_web sourcetype=port:probe host=cat8kv-berlin | stats count as c latest(open) as o | eval up=if(c>0 AND o=1,100,0)", "up", "max", "%", 50, 90),
        # Enrichment (informational; Reachability gates) - SSH poll health:
        ("Poll Errors", "index=berlin_network (\"Connection timed out\" OR \"Connection refused\" OR \"No route to host\" OR \"Unable to negotiate\" OR \"Permission denied\" OR \"Could not resolve\")", "count", "count", "errors", 1, 3),
        ("Poll Volume",  "index=berlin_network", "count", "count", "events", 0, 0),
     ]},
    {"title": "Ubuntu London", "desc": "Ubuntu server host (London).",
     "rule": ("host", "ubuntu-london"), "depends_on": [], "kpis": [
        # Reachability via the UF heartbeat (DHCP-safe; see Ubuntu Berlin note).
        ("Reachability",       "index=london_metrics sourcetype=linux:metrics host=ubuntu-london | stats count as c | eval up=if(c>0,100,0)", "up", "max", "%", 50, 90),
        # Enrichment (informational; Reachability gates). Adaptive on CPU/mem/disk.
        ("CPU Utilization",    "index=london_metrics sourcetype=linux:metrics host=ubuntu-london", "cpu_pct",       "avg", "%", 70, 90),
        ("Memory Utilization", "index=london_metrics sourcetype=linux:metrics host=ubuntu-london", "mem_used_pct",  "avg", "%", 70, 90),
        ("Disk Usage",         "index=london_metrics sourcetype=linux:metrics host=ubuntu-london", "disk_used_pct", "avg", "%", 80, 90),
        ("Load Average (1m)",  "index=london_metrics sourcetype=linux:metrics host=ubuntu-london", "load1", "avg", "", 4, 8),
     ]},
    {"title": "Router London", "desc": "Cisco Catalyst 8000v router (London).",
     "rule": ("host", "cat8kv-london"), "depends_on": [], "kpis": [
        # Reachability %: active TCP probe of the router's SSH port (gating).
        ("Reachability", "index=london_web sourcetype=port:probe host=cat8kv-london | stats count as c latest(open) as o | eval up=if(c>0 AND o=1,100,0)", "up", "max", "%", 50, 90),
        # Enrichment (informational; Reachability gates) - SSH poll health:
        ("Poll Errors", "index=london_network (\"Connection timed out\" OR \"Connection refused\" OR \"No route to host\" OR \"Unable to negotiate\" OR \"Permission denied\" OR \"Could not resolve\")", "count", "count", "errors", 1, 3),
        ("Poll Volume",  "index=london_network", "count", "count", "events", 0, 0),
     ]},
    {"title": "Splunk Core", "desc": "The Splunk server itself (Location 1).",
     "rule": ("role", "splunk"), "depends_on": [], "kpis": [
        # Gating: the Splunk box ships loc1_metrics every 30-60s; recent data = up.
        ("Reachability",          "index=loc1_metrics sourcetype=linux:metrics | stats count as c | eval up=if(c>0,100,0)", "up", "max", "%", 50, 90),
        ("CPU Utilization",       "index=loc1_metrics sourcetype=linux:metrics", "cpu_pct",       "avg",   "%",      70, 90),
        ("Memory Utilization",    "index=loc1_metrics sourcetype=linux:metrics", "mem_used_pct",  "avg",   "%",      70, 90),
        ("Disk Usage",            "index=loc1_metrics sourcetype=linux:metrics", "disk_used_pct", "avg",   "%",      80, 90),
        ("Load Average (1m)",     "index=loc1_metrics sourcetype=linux:metrics", "load1",         "avg",   "",       4,  8),
        ("Internal Event Volume", "index=_internal",                             "count",         "count", "events", 0, 0),
     ]},
    # ---- mid-level branches ----------------------------------------------
    # The Directory App is the SERVICE the business cares about; it summarises the
    # Web + DB tiers (which in turn depend on the Proxmox hypervisor below them).
    {"title": "Directory App", "desc": "The employee directory service (web tier + database tier).",
     "rule": None, "depends_on": ["Web Service (Berlin)", "Database Service (Berlin)"], "kpis": [
        # END-TO-END synthetic check (the business-service KPI): the ubuntu-berlin UF
        # hits the app's /healthz every 60s (check_webapp.sh -> webapp:probe). /healthz
        # returns 200 ONLY if the web app is up AND it can reach PostgreSQL, so this one
        # signal validates the WHOLE Directory App chain (web + DB) from the user's side.
        # GATING (title contains "reachab"): a down% metric, 0 = up/green, 100 = down/red.
        ("Reachability", "index=berlin_web sourcetype=webapp:probe | stats count as c latest(reachable) as r | eval up=if(c>0 AND r=1,100,0)", "up", "max", "%", 50, 90),
        # Business error rate: % of app requests returning 5xx (incl. /healthz 503 when
        # the DB is down). Continuous - /healthz alone gives a steady stream. Higher=worse.
        ("App Error Rate %", "index=berlin_web sourcetype=webapp:access | eval err=if(status>=500,100,0)", "err", "avg", "%", 5, 20, {"tod": (2, 10)}),
        # Business transaction: % of add-employee writes that FAILED (the web->DB write
        # path). Sparse (only when someone adds a person) so enrichment - and a great live
        # demo: add an employee while the DB is down and this jumps to 100%.
        ("Directory Writes Failing %", "index=berlin_web sourcetype=webapp:access action=add_employee | eval fail=if(ok=\"true\",0,100)", "fail", "avg", "%", 10, 50),
     ]},
    {"title": "Berlin Infrastructure", "desc": "Berlin site hosts and network.",
     "rule": None, "depends_on": ["Ubuntu Berlin", "Router Berlin"], "kpis": []},
] + casemgmt_services() + [
    {"title": "London Infrastructure", "desc": "London site hosts and network.",
     "rule": None, "depends_on": ["Ubuntu London", "Router London"], "kpis": []},
    # ---- location branches -----------------------------------------------
    {"title": "Berlin", "desc": "Berlin location.",
     "rule": None, "depends_on": ["Directory App", "Case Management", "Berlin Infrastructure"], "kpis": []},
    {"title": "London", "desc": "London location.",
     "rule": None, "depends_on": ["London Infrastructure"], "kpis": []},
    {"title": "Location 1", "desc": "Location 1 (the Splunk core site).",
     "rule": None, "depends_on": ["Splunk Core"], "kpis": []},
    # ---- top of the tree -------------------------------------------------
    {"title": "Global IT Operations", "desc": "Top-level rollup of all locations.",
     "rule": None, "depends_on": ["Berlin", "London", "Location 1"], "kpis": []},
]

# Services from earlier seeder versions that the tree renames/replaces - pruned
# on each run so re-seeding doesn't leave orphans in Service Analyzer.
DEPRECATED_SERVICES = [
    "Hypervisor (Proxmox)",   # -> "Proxmox Hypervisor"
    "Network & Routers",      # -> per-router services
    "Splunk Core (loc1)",     # -> "Splunk Core"
]

# ITSI severity palette (value/label/colors) used to build thresholds.
SEV = {
    "normal":   (2, "#99D18B", "#DCEFD7"),
    "medium":   (4, "#FCB64E", "#FEE6C1"),
    "high":     (5, "#F26A35", "#FBCBB9"),
    "critical": (6, "#B50101", "#E5A6A6"),
}


class ITSI:
    def __init__(self, base, user, password, verbose=False):
        self.base = base.rstrip("/")
        self.verbose = verbose
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self._auth = "Basic " + _b64("%s:%s" % (user, password))

    def _call(self, method, path, params=None, body=None):
        url = "%s/%s" % (self.base, path.lstrip("/"))
        data = None
        headers = {"Authorization": self._auth}
        if params:
            url += "?" + parse.urlencode(params)
        if body is not None:
            data = parse.urlencode(body).encode() if isinstance(body, dict) else body.encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = request.Request(url, data=data, headers=headers, method=method)
        try:
            with request.urlopen(req, timeout=30, context=self.ctx) as r:
                raw = r.read().decode()
                return r.status, (json.loads(raw) if raw.strip().startswith(("{", "[")) else raw)
        except error.HTTPError as exc:
            detail = exc.read().decode()[:600]
            if self.verbose:
                sys.stderr.write("  HTTP %s %s -> %s\n" % (exc.code, path, detail))
            return exc.code, detail

    # itoa_interface object helpers ----------------------------------------
    def find(self, obj, title):
        code, res = self._call("GET", "%s/itoa_interface/%s" % (APP_NS, obj),
                               params={"filter": json.dumps({"title": title}), "fields": "_key,title"})
        if code == 200 and isinstance(res, list) and res:
            return res[0].get("_key")
        return None

    def delete(self, obj, title):
        key = self.find(obj, title)
        if not key:
            return False
        code, _ = self._call("DELETE", "%s/itoa_interface/%s/%s" % (APP_NS, obj, key))
        ok = code in (200, 204)
        print("  %-9s %-8s %s %s" % ("deleted" if ok else "FAILED", obj, title,
                                     "" if ok else ("(HTTP %s)" % code)))
        return ok

    def upsert(self, obj, title, payload):
        key = self.find(obj, title)
        payload = dict(payload, title=title, sec_grp=SEC_GRP)
        if key:
            payload["_key"] = key
            code, res = self._call("POST", "%s/itoa_interface/%s/%s" % (APP_NS, obj, key),
                                   body={"data": json.dumps(payload)})
            action = "updated"
        else:
            code, res = self._call("POST", "%s/itoa_interface/%s" % (APP_NS, obj),
                                   body={"data": json.dumps(payload)})
            action = "created"
        ok = code in (200, 201)
        if ok and not key and isinstance(res, dict):
            key = res.get("_key")
        print("  %-9s %-8s %-28s %s" % (action if ok else "FAILED", obj, title,
                                        "" if ok else ("(HTTP %s)" % code)))
        return key if ok else None


def _b64(s):
    import base64
    return base64.b64encode(s.encode()).decode()


def entity_payload(host, site, role, desc):
    # ITSI entity: identifier/informational fields must ALSO be present as
    # top-level list keys (host, site, role).
    return {
        "description": desc,
        "identifier": {"fields": ["host"], "values": [host]},
        "informational": {"fields": ["site", "role"], "values": [site, role]},
        "host": [host],
        "site": [site],
        "role": [role],
        "entity_type_ids": [],
    }


def thresholds(field, medium, critical):
    n_v, n_c, n_cl = SEV["normal"]
    levels = []
    for label, val in (("medium", medium), ("critical", critical)):
        if val and val > 0:
            sv, sc, scl = SEV[label]
            levels.append({"dynamicParam": "", "severityColor": sc, "severityColorLight": scl,
                           "severityLabel": label, "severityValue": sv, "thresholdValue": val})
    gmax = max(100, (critical or 100) * 1.2)
    return {
        "baseSeverityColor": n_c, "baseSeverityColorLight": n_cl,
        "baseSeverityLabel": "normal", "baseSeverityValue": n_v,
        "gaugeMax": gmax, "gaugeMin": 0,
        "isMaxStatic": False, "isMinStatic": True,
        "metricField": field, "renderBoundaryMax": gmax, "renderBoundaryMin": 0,
        "search": "", "thresholdLevels": levels,
    }


def up_thresholds(field):
    # "Higher is better" metric (e.g. reachability %): 100 = green, 0 = red.
    # Base severity (values BELOW the first level) is critical; at/above 50 is
    # normal. So 100 -> green, 0 -> red, matching human intuition for "reachable".
    c_v, c_c, c_cl = SEV["critical"]
    n_v, n_c, n_cl = SEV["normal"]
    return {
        "baseSeverityColor": c_c, "baseSeverityColorLight": c_cl,
        "baseSeverityLabel": "critical", "baseSeverityValue": c_v,
        "gaugeMax": 100, "gaugeMin": 0,
        "isMaxStatic": True, "isMinStatic": True,
        "metricField": field, "renderBoundaryMax": 100, "renderBoundaryMin": 0,
        "search": "",
        "thresholdLevels": [
            {"dynamicParam": "", "severityColor": n_c, "severityColorLight": n_cl,
             "severityLabel": "normal", "severityValue": n_v, "thresholdValue": 50},
        ],
    }


def ha_thresholds(field):
    # Redundant pool, "% of nodes up": 100 = normal, 50-99 = medium (degraded,
    # still serving), 1-49 = high, 0 = critical. 4 app nodes: 75/50 amber, 25
    # orange, 0 red. 2 DB nodes: 50 amber, 0 red.
    levels = []
    for label, val in (("high", 1), ("medium", 50), ("normal", 100)):
        sv, sc, scl = SEV[label]
        levels.append({"dynamicParam": "", "severityColor": sc, "severityColorLight": scl,
                       "severityLabel": label, "severityValue": sv, "thresholdValue": val})
    c_v, c_c, c_cl = SEV["critical"]
    return {
        "baseSeverityColor": c_c, "baseSeverityColorLight": c_cl,
        "baseSeverityLabel": "critical", "baseSeverityValue": c_v,
        "gaugeMax": 100, "gaugeMin": 0,
        "isMaxStatic": True, "isMinStatic": True,
        "metricField": field, "renderBoundaryMax": 100, "renderBoundaryMin": 0,
        "search": "", "thresholdLevels": levels,
    }


def adaptive_thresholds(field):
    # ITSI ML/adaptive thresholding: severities are expressed in standard
    # deviations from the learned mean (dynamicParam = # of stdev) rather than
    # absolute values. High side only (spikes): +2 stdev warn, +3 stdev crit.
    n_v, n_c, n_cl = SEV["normal"]
    levels = []
    for label, stdev in (("medium", 2), ("critical", 3)):
        sv, sc, scl = SEV[label]
        levels.append({"dynamicParam": stdev, "severityColor": sc, "severityColorLight": scl,
                       "severityLabel": label, "severityValue": sv, "thresholdValue": stdev})
    return {
        "baseSeverityColor": n_c, "baseSeverityColorLight": n_cl,
        "baseSeverityLabel": "normal", "baseSeverityValue": n_v,
        "gaugeMax": 100, "gaugeMin": 0,
        "isMaxStatic": False, "isMinStatic": False,
        "metricField": field, "renderBoundaryMax": 100, "renderBoundaryMin": 0,
        "search": "", "thresholdLevels": levels,
    }


def time_policies(field, medium, critical, bh_medium, bh_critical):
    # ITSI time-based thresholds: the default policy (nights, weekends = Pikett
    # time) keeps the KPI's normal thresholds; the business-hours policy (Mon-Fri
    # 07:00-18:00, 660 min, in the ITSI time zone) is stricter, because a slow or
    # failing app hurts most while departments are working.
    off = thresholds(field, medium, critical)
    bh = thresholds(field, bh_medium, bh_critical)
    return {"policies": {
        "default_policy": {"title": "Default (nights, weekends - Pikett)", "policy_type": "static",
                           "time_blocks": [], "aggregate_thresholds": off, "entity_thresholds": off},
        "business_hours": {"title": "Business hours (Mon-Fri 07:00-18:00)", "policy_type": "static",
                           "time_blocks": [["0 7 * * %d" % d, 660] for d in range(1, 6)],
                           "aggregate_thresholds": bh, "entity_thresholds": bh},
    }}


def kpi_payload(title, base_search, field, agg, unit, medium, critical, opts=None, adaptive=False):
    # opts (optional, used by the Case Management services):
    #   thr="up"|"ha"  force up_thresholds / ha_thresholds
    #   gating=True    treat like Reachability (importance 11, gap=high, no backfill)
    #   set_urgency    write the importance into ITSI's `urgency` field
    #   tod=(m, c)     stricter medium/critical during business hours (time policies)
    opts = opts or {}
    # Adaptive (ML) thresholding only makes sense on continuous averaged metrics
    # (CPU/mem/disk/latency), not on event counts.
    use_adaptive = adaptive and agg == "avg" and "thr" not in opts
    is_reach = "reachab" in title.lower()
    gating = opts.get("gating", is_reach)
    if opts.get("thr") == "ha":
        thr = ha_thresholds(field)
    elif opts.get("thr") == "up":
        thr = up_thresholds(field)
    elif use_adaptive:
        thr = adaptive_thresholds(field)
    elif is_reach:
        # Reachability is a TRUE up% metric (100 = up, 0 = down). up_thresholds makes
        # it read intuitively: >=50 -> normal/GREEN, <50 -> critical/RED. So 100% is
        # green and 0% is red. ITSI's health score is driven by the KPI's SEVERITY
        # (not the raw value direction), so a down host (0% -> critical) still drags
        # the service red - the gating behaviour is unchanged, it just reads right.
        thr = up_thresholds(field)
    else:
        # Everything else (CPU/mem/disk, errors, latency, down%) uses standard
        # ascending thresholds - higher = worse, which ITSI scores correctly.
        thr = thresholds(field, medium, critical)
    # Importance drives the service health score:
    #   11 = GATING - the active Reachability probe. Down => service red,
    #        regardless of the other KPIs (a dead service has 0 traffic, which the
    #        volume KPIs would otherwise read as "green").
    #    5 = normal enrichment - latency, error counts, CPU/mem/disk.
    #    2 = informational - volume/count KPIs (visible, but must not dilute health).
    #    1 = OPTIONAL enrichment - SNMP / traps. SC4SNMP is a add-on agent that may
    #        never be stood up in a given lab; when it is absent these read 0/N/A,
    #        so they MUST NOT be able to drag the tree. Gating health always comes
    #        from the central probes/polls instead.
    if gating:
        # GATING (importance 11): Reachability is the SOLE driver of service health.
        # Down -> service critical; up -> healthy. Correct now that Reachability is a
        # down% metric (higher=worse) so a normal gating KPI no longer inverts.
        importance = 11
    else:
        # ENRICHMENT (importance 0): shows in Deep Dives / Glass Table and on the
        # service, but does NOT contribute to the health score - so an idle/no-data
        # KPI (latency, DB errors, poll, CPU when a host is quiet) can never drag the
        # tree. This is ITSI's built-in "informational only" weight.
        importance = 0
    kpi = {
        "_key": str(uuid.uuid4()),
        "title": title,
        "urgency": (importance if opts.get("set_urgency") else 5),
        "importance": importance,
        "search_type": "adhoc",
        "base_search": base_search,
        "threshold_field": field,
        "unit": unit,
        "search_aggregate": agg,
        "entity_statop": agg,
        "aggregate_statop": agg,
        # KPIs are self-scoped (index/host baked into base_search), so don't gate
        # them on the service's entity membership - more reliable across the tree.
        "is_service_entity_filter": False,
        "entity_breakdown_id_fields": "host",
        "entity_id_fields": "host",
        "is_entity_breakdown": False,
        # For the active Reachability probes a data gap means "we lost sight of the
        # service" -> high. But SNMP/trap KPIs are optional (SC4SNMP may be absent),
        # so their gap must be benign or they'd drag the tree when SNMP isn't set up.
        "fill_gaps": "null_value",
        "gap_severity": ("high" if gating else "unknown"),
        # Run every 1 min over a 2-min window so the service tree reacts to a
        # kill in ~1-2 min (ITSI is scheduled-search based - this is its floor;
        # the instant signal is the SNMP trap -> Webex, not the tree colour).
        "alert_period": "1",
        "alert_lag": "30",
        "search_alert_earliest": "2",
        # Backfill so KPI values (and health colours) appear immediately instead
        # of only after the scheduled searches have run for a while.
        # Backfill replays the base search over the last 24h to seed history. For
        # the enrichment KPIs (CPU, counts) that's harmless. But the Reachability
        # search FORCES down=100 (critical) when there's no data - and 24h ago the
        # probes didn't exist, so backfill writes a critical-heavy fake history that
        # drags the health score even when the service is up NOW. So: no backfill on
        # reachability (it's a live probe; health populates within a couple minutes).
        "backfill_enabled": (not gating),
        "backfill_earliest_time": "-24h",
        "time_variate_thresholds": use_adaptive,
        "adaptive_thresholds_is_enabled": use_adaptive,
        "adaptive_thresholding_training_window": "-7d",
        "kpi_threshold_template_id": "",
        "kpi_base_search": "",
        "source": "service_kpi",
        "aggregate_thresholds": thr,
        "entity_thresholds": thr,
    }
    if opts.get("tod") and not use_adaptive and "thr" not in opts and not is_reach:
        kpi["time_variate_thresholds"] = True
        kpi["time_variate_thresholds_specification"] = time_policies(field, medium, critical, *opts["tod"])
    return kpi


def service_payload(desc, rule, kpis, depends_on_keys, dep_urgency=None):
    # rule is (field, value) or None; field "host" matches the entity identifier
    # (alias), "site"/"role" match informational fields. depends_on_keys is a list
    # of child service _keys whose health scores roll up into this service.
    svc = {
        "description": desc,
        "enabled": 1,
        "entity_rules": [],
        "kpis": kpis,
    }
    if rule:
        field, value = rule
        field_type = "alias" if field == "host" else "info"
        svc["entity_rules"] = [{
            "rule_condition": "AND",
            "rule_items": [{"field": field, "field_type": field_type,
                            "rule_type": "matches", "value": value}],
        }]
    if depends_on_keys:
        # dep_urgency: {child_key: urgency} overrides how much a child's health
        # weighs in this service (ITSI overloaded_urgencies).
        dep_urgency = dep_urgency or {}
        svc["services_depends_on"] = []
        for k in depends_on_keys:
            dep = {"serviceid": k, "kpis_depending_on": ["SHKPI-%s" % k]}
            if k in dep_urgency:
                dep["overloaded_urgencies"] = {"SHKPI-%s" % k: dep_urgency[k]}
            svc["services_depends_on"].append(dep)
    return svc


def main():
    ap = argparse.ArgumentParser(description="Seed ITE-W / ITSI with demo entities, services and KPIs.")
    ap.add_argument("--host", default=os.environ.get("SPLUNK_MGMT", "https://localhost:8089"),
                    help="Splunk management URI (default https://localhost:8089)")
    ap.add_argument("--user", default=os.environ.get("SPLUNK_ADMIN_USER", "admin"))
    ap.add_argument("--password", default=os.environ.get("SPLUNK_ADMIN_PASSWORD", "C1sco12345"))
    ap.add_argument("--verbose", action="store_true", help="print server error bodies")
    ap.add_argument("--dry-run", action="store_true", help="print what would be created, call nothing")
    ap.add_argument("--adaptive", action="store_true",
                    help="enable ITSI adaptive/ML thresholding on CPU/mem/disk/latency KPIs "
                         "(premium; needs an ITSI license). Static thresholds otherwise.")
    ap.add_argument("--wipe", action="store_true",
                    help="DELETE every existing ITSI service (and its KPIs/scheduled searches) "
                         "before seeding, for a clean slate. Use after repeated re-seeds have "
                         "left orphaned KPIs that corrupt the health score.")
    ap.add_argument("--prune-prefix", action="append", default=[], metavar="PREFIX",
                    help="after seeding, DELETE services whose title starts with PREFIX and that "
                         "are not part of the tree (e.g. services left over from a rename). Repeatable.")
    args = ap.parse_args()

    if args.dry_run:
        print("DRY RUN - would create %d entities and %d services (tree):"
              % (len(ENTITIES), len(SERVICES)))
        for h, s, role, d in ENTITIES:
            print("  entity  %-16s site=%-7s role=%s" % (h, s, role))
        for svc in SERVICES:
            kpis = ", ".join(k[0] for k in svc["kpis"]) or "-"
            deps = ", ".join(svc["depends_on"]) or "-"
            print("  service %-24s KPIs: %-42s depends: %s" % (svc["title"], kpis, deps))
        return 0

    itsi = ITSI(args.host, args.user, args.password, verbose=args.verbose)

    # Preflight: is ITSI reachable?
    code, _ = itsi._call("GET", "%s/itoa_interface/service" % APP_NS, params={"count": "1"})
    if code != 200:
        sys.stderr.write("ERROR: ITSI REST not reachable (HTTP %s at %s). Is ITE-W installed and "
                         "Splunk restarted? Are the admin creds correct?\n" % (code, args.host))
        return 1

    if args.wipe:
        print("Wiping ALL existing ITSI services (clean slate) ...")
        code, res = itsi._call("GET", "%s/itoa_interface/service" % APP_NS,
                               params={"fields": "_key,title"})
        if code == 200 and isinstance(res, list):
            for s in res:
                k = s.get("_key"); t = s.get("title", "?")
                dc, _ = itsi._call("DELETE", "%s/itoa_interface/service/%s" % (APP_NS, k))
                print("  %s service %s" % ("deleted" if dc in (200, 204) else "FAILED", t))
            print("  wiped %d services. Recreating clean ..." % len(res))
        else:
            sys.stderr.write("  WARN: could not list services to wipe (HTTP %s)\n" % code)

    print("Seeding ITSI entities ...")
    for host, site, role, desc in ENTITIES:
        itsi.upsert("entity", host, entity_payload(host, site, role, desc))

    print("Seeding ITSI service tree ...")
    keys = {}   # title -> _key, filled as we go (children first)
    for svc in SERVICES:
        missing = [d for d in svc["depends_on"] if d not in keys]
        if missing:
            sys.stderr.write("  WARN %s: unresolved dependencies %s (order?) - creating without them.\n"
                             % (svc["title"], missing))
        dep_keys = [keys[d] for d in svc["depends_on"] if d in keys]
        kpi_objs = [kpi_payload(*k, adaptive=args.adaptive) for k in svc["kpis"]]
        dep_urg = {keys[t]: u for t, u in svc.get("dep_urgency", {}).items() if t in keys}
        key = itsi.upsert("service", svc["title"],
                          service_payload(svc["desc"], svc["rule"], kpi_objs, dep_keys, dep_urg))
        if not key and any(k.get("time_variate_thresholds") and not k.get("adaptive_thresholds_is_enabled")
                           for k in kpi_objs):
            # This ITSI version rejected the time-policy schema: keep the service (and
            # its place in the tree) with plain static thresholds instead.
            for k in kpi_objs:
                if not k.get("adaptive_thresholds_is_enabled"):
                    k.pop("time_variate_thresholds_specification", None)
                    k["time_variate_thresholds"] = False
            sys.stderr.write("  WARN %s: time-based thresholds rejected - retrying with static "
                             "thresholds (--verbose shows why).\n" % svc["title"])
            key = itsi.upsert("service", svc["title"],
                              service_payload(svc["desc"], svc["rule"], kpi_objs, dep_keys, dep_urg))
        if not key:
            # Never drop an existing service from its parents because one update failed.
            key = itsi.find("service", svc["title"])
            if key:
                sys.stderr.write("  WARN %s: update failed - keeping the existing service in the tree.\n"
                                 % svc["title"])
        if key:
            keys[svc["title"]] = key

    # Prune services from older seeder versions (renamed/replaced by the tree)
    # so Service Analyzer doesn't keep the orphans. Done last, after the new tree
    # (with rewritten dependencies) no longer references them.
    print("Pruning deprecated services ...")
    for title in DEPRECATED_SERVICES:
        itsi.delete("service", title)
    if args.prune_prefix:
        current = {s["title"] for s in SERVICES}
        code, res = itsi._call("GET", "%s/itoa_interface/service" % APP_NS, params={"fields": "_key,title"})
        for s in (res if code == 200 and isinstance(res, list) else []):
            t = s.get("title", "")
            if t not in current and any(t.startswith(p) for p in args.prune_prefix):
                itsi.delete("service", t)

    print("\nDone. Open IT Service Intelligence -> Service Analyzer -> Tree view to see the "
          "location hierarchy. KPIs need a few minutes of scheduled runs (backfill seeds recent "
          "values) before health colours settle.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
