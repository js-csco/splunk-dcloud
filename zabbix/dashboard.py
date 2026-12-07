#!/usr/bin/env python3
# ===========================================================================
# dashboard.py - the "Berlin Datacenter - Zabbix lens" dashboard, built through
# the Zabbix 7.0 API. Called by configure_zabbix.py (idempotent: matched by name
# and rewritten on every run).
#
# Same objects, same page order as the Splunk dashboard "Berlin Datacenter -
# Splunk lens" (splunk/apps/infra_monitoring/.../datacenter_splunk_lens.xml):
#
#   1 Overview          availability, problems by severity, reachability honeycomb,
#                       open problems
#   2 Proxmox           node CPU / iowait / memory, per-container CPU + memory
#   3 Case Management   web checks, VIP backends, 5xx, app server CPU/mem, DB
#                       replication lag + connections, problems
#   4 Network & Directory App   router CPU / traffic, Directory App hosts + checks
#   5 Business Services (ITSI)  health / status pushed from Splunk ITSI (host
#                       "ITSI Business Services"), and every open problem with
#                       the comments Splunk added to it (Actions column)
#
# Only pattern-based widgets (host/item NAME patterns, host groups) are used, so
# the dashboard needs no item ids: it works before low-level discovery has run
# and survives template re-discovery.
# ===========================================================================

NAME = "Berlin Datacenter - Zabbix lens"
RED, AMBER, GREEN, BLUE, TEAL, VIOLET = "E45959", "FFA059", "59DB8F", "4C9AFF", "4CC9F0", "9B7BFF"


def F(name, value, ftype=None):
    """Widget field; ftype 0=int 1=str 2=host group 3=host (inferred for int/str)."""
    if ftype is None:
        ftype = 0 if isinstance(value, int) else 1
    return {"type": ftype, "name": name, "value": value}


def W(wtype, name, x, y, w, h, fields=()):
    return {"type": wtype, "name": name, "x": x, "y": y, "width": w, "height": h,
            "view_mode": 0, "fields": list(fields)}


def groups(gids):
    return [F("groupids.%d" % i, g, 2) for i, g in enumerate(gids)]


def hosts(hids):
    return [F("hostids.%d" % i, h, 3) for i, h in enumerate(hids)]


def thresholds(prefix, steps):
    out = []
    for i, (value, color) in enumerate(steps):
        out += [F("%sthresholds.%d.threshold" % (prefix, i), str(value)),
                F("%sthresholds.%d.color" % (prefix, i), color)]
    return out


UP_DOWN = [(0, RED), (1, GREEN)]
PCT = [(0, GREEN), (70, AMBER), (90, RED)]


def honeycomb(name, x, y, w, h, scope, items, steps, label="{HOST.NAME}", units=None, decimals=None):
    f = scope + [F("items.%d" % i, it) for i, it in enumerate(items)]
    f += [F("primary_label", label), F("primary_label_type", 0)]
    if decimals is not None:
        f += [F("secondary_label_decimal_places", decimals)]
    if units is not None:
        f += [F("secondary_label_units_show", 1), F("secondary_label_units", units)]
    return W("honeycomb", name, x, y, w, h, f + thresholds("", steps))


def graph(name, x, y, w, h, datasets, units=None, ymax=None):
    """datasets: [(host pattern, item pattern, color)]"""
    f = []
    for i, (hp, ip, color) in enumerate(datasets):
        p = "ds.%d." % i
        f += [F(p + "hosts.0", hp), F(p + "items.0", ip), F(p + "color", color),
              F(p + "fill", 2), F(p + "width", 2), F(p + "transparency", 1)]
    if units is not None:
        f += [F("lefty_units", 1), F("lefty_static_units", units)]
    if ymax is not None:
        f += [F("lefty_min", "0"), F("lefty_max", str(ymax))]
    f += [F("legend_lines", 2)]
    return W("svggraph", name, x, y, w, h, f)


def tophosts(name, x, y, w, h, scope, columns, order_col=0, lines=12):
    """columns: (label, kind, item name or None, display, steps). kind: host|item."""
    f = list(scope)
    for i, (label, kind, item, display, steps) in enumerate(columns):
        p = "columns.%d." % i
        # Every column (host-name ones too) needs base_color, or the 7.0 frontend
        # raises "Undefined array key" when it renders the table.
        if kind == "host":
            f += [F(p + "name", label), F(p + "data", 2), F(p + "base_color", "")]
            continue
        f += [F(p + "name", label), F(p + "data", 1), F(p + "item", item),
              F(p + "display", display), F(p + "decimal_places", 1), F(p + "base_color", ""),
              F(p + "aggregate_function", 0), F(p + "history", 1)]
        if display != 1:
            f += [F(p + "min", "0"), F(p + "max", "100")]
        f += thresholds(p, steps or [])
    f += [F("column", order_col), F("order", 2), F("show_lines", lines)]
    return W("tophosts", name, x, y, w, h, f)


def problems(name, x, y, w, h, gids, lines=10):
    return W("problems", name, x, y, w, h, groups(gids) + [
        F("show", 3), F("show_tags", 3), F("tag_priority", "service,ci,site"),
        F("show_timeline", 1), F("show_lines", lines), F("sort_triggers", 4)])


def build_pages(g, pve_hostid):
    """g: {"net","dc","dir","cm"} -> groupid."""
    all_g = [g["net"], g["dc"], g["dir"], g["cm"]]
    pve = hosts([pve_hostid]) if pve_hostid else groups([g["dc"]])

    overview = [
        W("hostavail", "Host availability", 0, 0, 24, 3, groups(all_g) + [F("layout", 0)]),
        W("problemsbysv", "Problems by severity", 24, 0, 36, 3,
          groups(all_g) + [F("show_type", 1), F("layout", 0)]),
        W("clock", "Zurich", 60, 0, 12, 3, [F("clock_type", 1), F("show.0", 2), F("show.1", 3),
                                             F("tzone_timezone", "Europe/Zurich")]),
        honeycomb("Reachability - ICMP ping (every lab host)", 0, 3, 40, 6, groups(all_g),
                  ["ICMP ping"], UP_DOWN),
        honeycomb("CPU utilization (agent hosts)", 40, 3, 32, 6, groups(all_g),
                  ["CPU utilization", "Node [*]: CPU, usage", "#*: CPU utilization"], PCT, units="%"),
        problems("Open problems", 0, 9, 72, 7, all_g, lines=12),
    ]

    proxmox = [
        honeycomb("Proxmox API + node", 0, 0, 18, 4, pve,
                  ["API service status", "ICMP ping"], UP_DOWN, label="{ITEM.NAME}"),
        graph("Node CPU usage / iowait", 18, 0, 27, 4,
              [("proxmox-berlin*", "Node [*]: CPU, usage", BLUE),
               ("proxmox-berlin*", "Node [*]: CPU, iowait", AMBER)], units="%"),
        graph("Node memory used vs total", 45, 0, 27, 4,
              [("proxmox-berlin*", "Node [*]: Memory, used", VIOLET),
               ("proxmox-berlin*", "Node [*]: Memory, total", "5A6B85")]),
        honeycomb("Containers - CPU usage", 0, 4, 36, 6, pve,
                  ["LXC [*]: CPU usage"], PCT, label="{ITEM.NAME}", units="%"),
        honeycomb("VMs - CPU usage", 36, 4, 36, 6, pve,
                  ["VM [*]: CPU usage"], PCT, label="{ITEM.NAME}", units="%"),
        graph("Container CPU usage over time", 0, 10, 36, 5,
              [("proxmox-berlin*", "LXC [*]: CPU usage", TEAL)], units="%"),
        graph("Container memory usage over time", 36, 10, 36, 5,
              [("proxmox-berlin*", "LXC [*]: Memory usage", VIOLET)]),
        problems("Proxmox problems", 0, 15, 72, 4, [g["dc"]], lines=6),
    ]

    cm = groups([g["cm"]])
    case_mgmt = [
        W("web", "Web checks (end-to-end + every app server)", 0, 0, 24, 4, cm),
        honeycomb("Reachability", 24, 0, 24, 4, cm, ["ICMP ping"], UP_DOWN),
        graph("VIP - active backends (of 4)", 48, 0, 24, 4,
              [("CaseMgmt-VIPGB-*", "Backend casemgmt_app: Number of active servers", GREEN)], ymax=4),
        graph("VIP - responses per second (2xx vs 5xx)", 0, 4, 36, 5,
              [("CaseMgmt-VIPGB-*", "Frontend casemgmt_vip: Number of responses with codes 2xx per second", GREEN),
               ("CaseMgmt-VIPGB-*", "Frontend casemgmt_vip: Number of responses with codes 5xx per second", RED)]),
        tophosts("Hosts - CPU / memory / ping", 36, 4, 36, 5, cm, [
            ("Host", "host", None, 1, None),
            ("CPU %", "item", "CPU utilization", 2, PCT),
            ("Memory %", "item", "Memory utilization", 2, PCT),
            ("Ping ms", "item", "ICMP response time", 1, None)], order_col=1),
        graph("PostgreSQL - replication lag (s)", 0, 9, 24, 5,
              [("Postgre-PGSSQL-*", "Replication: Lag in seconds", AMBER)], units="s"),
        graph("PostgreSQL - active connections", 24, 9, 24, 5,
              [("Postgre-PGSSQL-*", "Connections sum: Active", BLUE)]),
        graph("Listener - backend status (1 = primary up)", 48, 9, 24, 5,
              [("Postgre-CLGRP-*", "Backend pg_primary: Number of active servers", TEAL)], ymax=2),
        problems("Case Management problems", 0, 14, 72, 5, [g["cm"]], lines=8),
    ]

    net_dir = [
        honeycomb("Routers - SNMP + ping", 0, 0, 24, 4, groups([g["net"]]),
                  ["SNMP agent availability", "ICMP ping"], UP_DOWN, label="{HOST.NAME}"),
        graph("Router CPU", 24, 0, 24, 4, [("cat8kv-*", "#*: CPU utilization", BLUE)], units="%"),
        graph("Router traffic (bits received / sent)", 48, 0, 24, 4,
              [("cat8kv-*", "Interface Gi*Bits received", TEAL),
               ("cat8kv-*", "Interface Gi*Bits sent", VIOLET)]),
        W("web", "Directory App web checks", 0, 4, 24, 4, groups([g["dir"]])),
        tophosts("Directory App hosts", 24, 4, 48, 4, groups([g["dir"]]), [
            ("Host", "host", None, 1, None),
            ("CPU %", "item", "CPU utilization", 2, PCT),
            ("Memory %", "item", "Memory utilization", 2, PCT),
            ("Ping", "item", "ICMP ping", 1, [(0, RED), (1, GREEN)])], order_col=1),
        problems("Network + Directory App problems", 0, 8, 72, 6, [g["net"], g["dir"]], lines=8),
    ]

    pages = [{"name": "Overview", "widgets": overview},
             {"name": "Proxmox", "widgets": proxmox},
             {"name": "Case Management", "widgets": case_mgmt},
             {"name": "Network & Directory App", "widgets": net_dir}]
    if g.get("biz"):
        biz = groups([g["biz"]])
        pages.append({"name": "Business Services (ITSI)", "widgets": [
            honeycomb("ITSI health score (pushed by Splunk)", 0, 0, 40, 5, biz, ["* - ITSI health"],
                      [(0, RED), (40, AMBER), (70, GREEN)], label="{ITEM.NAME}", decimals=0),
            honeycomb("ITSI status (0 operational .. 3 major outage)", 40, 0, 32, 5, biz, ["* - ITSI status"],
                      [(0, GREEN), (1, AMBER), (2, "FF7F50"), (3, RED), (4, BLUE), (5, "5A6B85")],
                      label="{ITEM.NAME}"),
            graph("ITSI health over time", 0, 5, 40, 5,
                  [("ITSI Business Services", "* - ITSI health", BLUE)], ymax=100),
            problems("Business service problems (from ITSI)", 40, 5, 32, 5, [g["biz"]], lines=8),
            problems("All open problems - Splunk comments in the Actions column", 0, 10, 72, 8,
                     [g["net"], g["dc"], g["dir"], g["cm"]], lines=12),
        ]})
    return pages


def ensure_dashboard(z, gids, pve_hostid=None):
    d = {"name": NAME, "display_period": 60, "auto_start": 0, "private": 0,
         "pages": build_pages(gids, pve_hostid)}
    got = z.call("dashboard.get", {"filter": {"name": [NAME]}, "output": ["dashboardid"]})
    if got:
        z.call("dashboard.update", dict(d, dashboardid=got[0]["dashboardid"]))
    else:
        z.call("dashboard.create", d)
    print("Dashboard '%s' (%s)." % (NAME, ", ".join(p["name"] for p in d["pages"])))
