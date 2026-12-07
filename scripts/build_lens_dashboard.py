#!/usr/bin/env python3
# ===========================================================================
# build_lens_dashboard.py - generate the Dashboard Studio view
#   "Berlin Datacenter - Splunk lens"
#   -> splunk/apps/infra_monitoring/default/data/ui/views/datacenter_splunk_lens.xml
#
# Mirrors the Zabbix dashboard "Berlin Datacenter - Zabbix lens"
# (zabbix/dashboard.py) tab for tab - Overview, Proxmox, Case Management,
# Network & Directory App - over Splunk's own data (port/HTTP probes, UF host
# metrics, Proxmox API poll, HAProxy + PostgreSQL logs). A fifth tab,
# "Two lenses", puts both tools side by side per host: agreement, disagreement
# and which tool detected an outage first (Zabbix events arrive via HEC).
#
#   python3 scripts/build_lens_dashboard.py      (edit here, not the XML)
# ===========================================================================
import json
import os

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "splunk", "apps", "infra_monitoring",
                   "default", "data", "ui", "views", "datacenter_splunk_lens.xml")
ZABBIX_URL = "http://198.18.3.70/zabbix.php?action=dashboard.list"

GREEN, AMBER, RED, GREY, BLUE, TEAL, VIOLET = "#3ddc97", "#ffb547", "#ff5d6c", "#5a6b85", "#4c9aff", "#4cc9f0", "#9b7bff"
W = 1440

# Hosts both tools watch (Zabbix: configure_zabbix.py HOSTS).
CM_APPS = ["kpsg-nnv-40401", "kpsg-nnv-40402", "kpsg-nnv-40403", "kpsg-nnv-40404"]
CM_DBS = ["kpsg-nnv-40451", "kpsg-nnv-40452"]
CM_HOSTS = ["kpsg-nnv-40165"] + CM_APPS + ["kpsg-sdv-40453"] + CM_DBS
LENS_HOSTS = ["proxmox-berlin", "cat8kv-berlin", "cat8kv-london", "webapp-berlin", "db-berlin"] + CM_HOSTS
IN = lambda hs: "(%s)" % ",".join(hs)

WEB = "(index=berlin_web OR index=london_web)"
MET = "(index=berlin_metrics OR index=london_metrics)"
ZBX = "index=*_zabbix sourcetype=zabbix:event"

# --- searches ---------------------------------------------------------------
HOST_STATE = (
    "| inputlookup dcloud_host_service | search host IN %s\n"
    "| join type=left max=1 host [ search %s sourcetype=port:probe earliest=-5m | stats latest(open) as probe_open by host ]\n"
    "| join type=left max=1 host [ search %s sourcetype=linux:metrics earliest=-5m "
    "| stats latest(cpu_pct) as cpu latest(mem_used_pct) as mem by host ]\n"
    "| join type=left max=1 host [ search %s earliest=-7d | stats latest(status) as st max(nseverity) as sev "
    "latest(problem) as problem by host event_id | where st!=\"RESOLVED\" "
    "| stats count as zbx_open max(sev) as zbx_sev values(problem) as zbx_problems by host ]\n"
    "| eval splunk_status=case(probe_open=1,\"UP\", probe_open=0,\"DOWN\", isnotnull(cpu),\"UP\", true(),\"NO DATA\"), "
    "zbx_open=coalesce(zbx_open,0), zabbix_status=if(zbx_open>0,\"PROBLEM\",\"OK\"), "
    "verdict=case(splunk_status=\"DOWN\" AND zbx_open>0,\"Both see a problem\", "
    "splunk_status=\"UP\" AND zbx_open=0,\"Both OK\", splunk_status=\"DOWN\",\"Only Splunk\", "
    "zbx_open>0,\"Only Zabbix\", true(),\"No data\")"
) % (IN(LENS_HOSTS), WEB, MET, ZBX)

PVE_NODE = "index=berlin_metrics sourcetype=proxmox:metrics otype=node"
PVE_GUEST = "index=berlin_metrics sourcetype=proxmox:metrics otype=guest"
VIP = "index=berlin_web sourcetype=haproxy:http host=kpsg-nnv-40165"


def ds(query, earliest="$global_time.earliest$", latest="$global_time.latest$", refresh="60s"):
    return {"type": "ds.search", "options": {"query": query, "refresh": refresh, "refreshType": "delay",
                                              "queryParameters": {"earliest": earliest, "latest": latest}}}


def chain(base, query):
    return {"type": "ds.chain", "options": {"extend": base, "query": query}}


LIVE = {"earliest": "-15m", "latest": "now"}


def live(query):
    return ds(query, LIVE["earliest"], LIVE["latest"], "30s")


# --- visualizations -----------------------------------------------------------
def sv(title, dsid, unit=None, ranges=None, matches=None, under=None):
    o = {"majorFontSize": 44, "sparklineDisplay": "off", "trendDisplay": "off", "backgroundColor": "transparent"}
    ctx = {}
    if unit:
        o["unit"] = unit
    if under:
        o["underLabel"] = under
    if ranges:
        o["majorColor"] = "> majorValue | rangeValue(c)"
        ctx["c"] = [dict(value=c, **({"from": f} if f is not None else {}), **({"to": t} if t is not None else {}))
                    for f, t, c in ranges]
    if matches:
        o["majorColor"] = "> majorValue | matchValue(c)"
        ctx["c"] = [{"match": m, "value": c} for m, c in matches] + [{"value": GREY}]
    return {"type": "splunk.singlevalue", "title": title, "dataSources": {"primary": dsid},
            "options": o, "context": ctx}


def chart(kind, title, dsid, ytitle=None, colors=None, stack=False, ymax=None):
    o = {"legendDisplay": "bottom", "xAxisTitleVisibility": "hide"}
    if ytitle:
        o["yAxisTitleText"] = ytitle
    if colors:
        o["seriesColorsByField"] = colors
    if stack:
        o["stackMode"] = "stacked"
    if ymax is not None:
        o["yAxisMax"] = ymax
        o["yAxisMin"] = 0
    return {"type": kind, "title": title, "dataSources": {"primary": dsid}, "options": o}


STATUS = [("UP", "#1f7a4d"), ("OK", "#1f7a4d"), ("Both OK", "#1f7a4d"), ("running", "#1f7a4d"),
          ("primary", "#1f7a4d"), ("standby", "#1d5f7a"), ("DOWN", "#a33a45"), ("PROBLEM", "#a33a45"),
          ("Both see a problem", "#a33a45"), ("stopped", "#a33a45"), ("Only Splunk", "#9a6a14"),
          ("Only Zabbix", "#9a6a14"), ("NO DATA", "#3d4657"), ("No data", "#3d4657")]


def table(title, dsid, status_cols=(), pct_cols=()):
    fmt, ctx = {}, {}
    for i, col in enumerate(status_cols):
        fmt[col] = {"rowBackgroundColors": "> table | seriesByName(\"%s\") | matchValue(s%d)" % (col, i)}
        ctx["s%d" % i] = [{"match": m, "value": c} for m, c in STATUS] + [{"value": "transparent"}]
    for i, col in enumerate(pct_cols):
        fmt[col] = {"rowColors": "> table | seriesByName(\"%s\") | rangeValue(p%d)" % (col, i)}
        ctx["p%d" % i] = [{"to": 70, "value": GREEN}, {"from": 70, "to": 90, "value": AMBER}, {"from": 90, "value": RED}]
    return {"type": "splunk.table", "title": title, "dataSources": {"primary": dsid},
            "options": {"count": 20, "columnFormat": fmt, "headerVisibility": "fixed"}, "context": ctx}


def md(text):
    return {"type": "splunk.markdown", "options": {"markdown": text, "fontColor": "#c9d4e5", "fontSize": "small"}}


PCT_RANGE = [(None, 70, GREEN), (70, 90, AMBER), (90, None, RED)]
UPDOWN = [("UP", GREEN), ("DOWN", RED)]


class Tab:
    def __init__(self, label):
        self.label, self.items, self.y = label, [], 0

    def row(self, h, *cells):
        """cells: (viz id, width fraction). Widths are fractions of the row."""
        x = 0
        total = sum(w for _, w in cells)
        for i, (vid, w) in enumerate(cells):
            pw = int(W * w / total) if i < len(cells) - 1 else W - x
            self.items.append({"item": vid, "type": "block", "position": {"x": x, "y": self.y, "w": pw, "h": h}})
            x += pw
        self.y += h


def build():
    D, V = {}, {}
    tabs = []

    # ---------------------------------------------------------------- Overview
    D["ds_hosts"] = live(HOST_STATE)
    D["ds_hosts_up"] = chain("ds_hosts", "| stats count(eval(splunk_status=\"UP\")) as up count as n "
                                         "| eval v=up.\" / \".n | table v")
    D["ds_hosts_down"] = chain("ds_hosts", "| stats count(eval(splunk_status=\"DOWN\")) as v")
    D["ds_zbx_open"] = chain("ds_hosts", "| stats sum(zbx_open) as v")
    D["ds_agree"] = chain("ds_hosts", "| stats count(eval(like(verdict,\"Both%\"))) as a count(eval(verdict!=\"No data\")) as n "
                                      "| eval v=if(n>0,round(100*a/n),0) | table v")
    D["ds_host_table"] = chain("ds_hosts", "| eval cpu=round(cpu,1), mem=round(mem,1) "
                                           "| table host itsi_service splunk_status cpu mem "
                                           "| rename host as Host itsi_service as Service splunk_status as Status "
                                           "cpu as \"CPU %\" mem as \"Memory %\" | sort Status Host")
    D["ds_cpu_by_host"] = live("%s sourcetype=linux:metrics host IN %s | stats latest(cpu_pct) as \"CPU %%\" by host "
                               "| sort - \"CPU %%\"" % (MET, IN(LENS_HOSTS + ["ubuntu-berlin", "ubuntu-london"])))
    D["ds_down_over_time"] = ds("%s sourcetype=port:probe host IN %s | eval down=if(open=0,host,null()) "
                                "| timechart span=1m dc(down) as \"Hosts down (Splunk probes)\"" % (WEB, IN(LENS_HOSTS)))
    D["ds_open_problems"] = live(
        "%s earliest=-7d | stats latest(status) as st latest(_time) as t latest(severity) as Severity "
        "latest(problem) as Problem latest(host_name) as CI by host event_id | where st!=\"RESOLVED\" "
        "| eval Source=\"Zabbix\" "
        "| append [ search %s sourcetype=port:probe host IN %s earliest=-5m | stats latest(open) as o "
        "latest(_time) as t latest(target) as target by host | where o=0 | eval Source=\"Splunk probe\", "
        "Severity=\"High\", Problem=\"Port \".target.\" not answering\", CI=host ] "
        "| eval When=strftime(t,\"%%H:%%M:%%S\") | sort - t | table When Source Severity host CI Problem "
        "| rename host as Host" % (ZBX, WEB, IN(LENS_HOSTS)))

    V["ov_hdr"] = md("## Berlin Datacenter — Splunk lens\nSame hosts, same pages as the "
                     "[Zabbix lens](%s). Status here comes from Splunk's own probes, forwarders and API polls; "
                     "the **Two lenses** tab compares both." % ZABBIX_URL)
    V["ov_up"] = sv("Hosts up", "ds_hosts_up", under="reachable by Splunk probes / UF")
    V["ov_down"] = sv("Hosts down", "ds_hosts_down", ranges=[(None, 1, GREEN), (1, None, RED)])
    V["ov_zbx"] = sv("Open Zabbix problems", "ds_zbx_open", ranges=[(None, 1, GREEN), (1, 3, AMBER), (3, None, RED)])
    V["ov_agree"] = sv("Lenses agree", "ds_agree", unit="%", ranges=[(None, 80, AMBER), (80, None, GREEN)])
    V["ov_hosts"] = table("Host status (Splunk)", "ds_host_table", ["Status"], ["CPU %", "Memory %"])
    V["ov_cpu"] = chart("splunk.bar", "CPU utilization by host (UF)", "ds_cpu_by_host", colors={"CPU %": BLUE})
    V["ov_down_t"] = chart("splunk.area", "Hosts down over time", "ds_down_over_time",
                           colors={"Hosts down (Splunk probes)": RED})
    V["ov_problems"] = table("Open problems (Zabbix + Splunk probes)", "ds_open_problems", ["Source"])
    t = Tab("Overview")
    t.row(90, ("ov_hdr", 1))
    t.row(130, ("ov_up", 1), ("ov_down", 1), ("ov_zbx", 1), ("ov_agree", 1))
    t.row(420, ("ov_hosts", 3), ("ov_cpu", 2))
    t.row(220, ("ov_down_t", 1))
    t.row(320, ("ov_problems", 1))
    tabs.append(t)

    # ----------------------------------------------------------------- Proxmox
    D["ds_pve_node"] = live("%s | stats latest(cpu_pct) as cpu latest(mem_used_pct) as mem latest(disk_used_pct) as disk "
                            "latest(uptime_s) as up latest(running) as online" % PVE_NODE)
    D["ds_pve_cpu"] = chain("ds_pve_node", "| eval v=round(cpu,1) | table v")
    D["ds_pve_mem"] = chain("ds_pve_node", "| eval v=round(mem,1) | table v")
    D["ds_pve_disk"] = chain("ds_pve_node", "| eval v=round(disk,1) | table v")
    D["ds_pve_up"] = chain("ds_pve_node", "| eval v=round(up/86400,1) | table v")
    D["ds_pve_guests"] = live("%s | stats latest(running) as r by oname | stats sum(r) as r count as n "
                              "| eval v=r.\" / \".n | table v" % PVE_GUEST)
    D["ds_pve_api"] = live("index=berlin_proxmox sourcetype=proxmox:api | stats count as c "
                           "count(eval(status=\"error\" OR status=\"not_configured\")) as e "
                           "| eval v=if(c>e,\"UP\",\"DOWN\") | table v")
    D["ds_pve_trend"] = ds("%s | timechart span=1m avg(cpu_pct) as \"CPU %%\" avg(mem_used_pct) as \"Memory %%\"" % PVE_NODE)
    D["ds_pve_os"] = ds("index=berlin_metrics sourcetype=linux:metrics host=proxmox-berlin "
                        "| timechart span=1m avg(iowait_pct) as \"iowait %\" avg(cpu_pct) as \"CPU % (UF)\"")
    D["ds_pve_ct"] = live("%s | stats latest(vmid) as VMID latest(gtype) as Type latest(running) as r latest(cpu_pct) as cpu "
                          "latest(mem_used_pct) as mem latest(disk_used_pct) as disk latest(uptime_s) as up by oname "
                          "| eval Status=if(r=1,\"running\",\"stopped\"), \"CPU %%\"=round(cpu,1), \"Memory %%\"=round(mem,1), "
                          "\"Disk %%\"=round(disk,1), Uptime=tostring(up,\"duration\") "
                          "| rename oname as Name | table VMID Type Name Status \"CPU %%\" \"Memory %%\" \"Disk %%\" Uptime "
                          "| sort num(VMID)" % PVE_GUEST)
    D["ds_pve_ct_cpu"] = ds("%s | timechart span=1m limit=12 useother=f avg(cpu_pct) by oname" % PVE_GUEST)
    D["ds_pve_ct_mem"] = ds("%s | timechart span=1m limit=12 useother=f avg(mem_used_pct) by oname" % PVE_GUEST)

    V["pve_api"] = sv("Proxmox API", "ds_pve_api", matches=UPDOWN)
    V["pve_cpu"] = sv("Node CPU", "ds_pve_cpu", unit="%", ranges=PCT_RANGE)
    V["pve_mem"] = sv("Node memory", "ds_pve_mem", unit="%", ranges=PCT_RANGE)
    V["pve_disk"] = sv("Root disk", "ds_pve_disk", unit="%", ranges=PCT_RANGE)
    V["pve_up"] = sv("Uptime", "ds_pve_up", unit="days")
    V["pve_guests"] = sv("Guests running", "ds_pve_guests")
    V["pve_trend"] = chart("splunk.line", "Node CPU / memory (Proxmox API)", "ds_pve_trend", "%",
                           {"CPU %": BLUE, "Memory %": VIOLET}, ymax=100)
    V["pve_os"] = chart("splunk.line", "Host OS — iowait / CPU (UF on the hypervisor)", "ds_pve_os", "%",
                        {"iowait %": AMBER, "CPU % (UF)": TEAL})
    V["pve_ct"] = table("Containers + VMs", "ds_pve_ct", ["Status"], ["CPU %", "Memory %", "Disk %"])
    V["pve_ct_cpu"] = chart("splunk.line", "Container CPU %", "ds_pve_ct_cpu", "%")
    V["pve_ct_mem"] = chart("splunk.line", "Container memory %", "ds_pve_ct_mem", "%")
    t = Tab("Proxmox")
    t.row(130, ("pve_api", 1), ("pve_cpu", 1), ("pve_mem", 1), ("pve_disk", 1), ("pve_up", 1), ("pve_guests", 1))
    t.row(260, ("pve_trend", 1), ("pve_os", 1))
    t.row(400, ("pve_ct", 1))
    t.row(280, ("pve_ct_cpu", 1), ("pve_ct_mem", 1))
    tabs.append(t)

    # --------------------------------------------------------- Case Management
    D["ds_cm_e2e"] = live("index=berlin_web sourcetype=casemgmt:probe earliest=-2m | stats count as c latest(reachable) as r "
                          "| eval v=if(c>0 AND r=1,\"UP\",\"DOWN\") | table v")
    D["ds_cm_lat"] = live("index=berlin_web sourcetype=casemgmt:probe reachable=1 | stats avg(latency_ms) as v "
                          "| eval v=round(coalesce(v,0))")
    D["ds_cm_backends"] = live("index=berlin_web sourcetype=haproxy:stats host=kpsg-nnv-40165 proxy=casemgmt_app "
                               "server!=BACKEND earliest=-2m | stats latest(status) as st by server "
                               "| stats count(eval(match(st,\"^UP\"))) as up | eval v=up.\" / %d\" | table v" % len(CM_APPS))
    D["ds_cm_5xx"] = live("%s | stats count as n count(eval(status>=500)) as e | eval v=if(n>0,round(100*e/n,1),0) "
                          "| table v" % VIP)
    D["ds_cm_writes"] = live("index=berlin_web sourcetype=casemgmt:access action=create_case | stats count as n "
                             "count(eval(ok!=\"true\")) as f | eval v=if(n>0,round(100*f/n,1),0) | table v")
    D["ds_cm_lag"] = live("index=berlin_db sourcetype=postgres:metrics role=primary | stats latest(repl_lag_bytes) as b "
                          "| eval v=round(coalesce(b,0)/1048576,2) | table v")
    D["ds_cm_resp"] = ds("%s | timechart span=1m count(eval(status<500)) as \"2xx-4xx\" count(eval(status>=500)) as \"5xx\"" % VIP)
    D["ds_cm_applat"] = ds("index=berlin_web sourcetype=casemgmt:access host IN %s "
                           "| timechart span=1m avg(latency_ms) by host" % IN(CM_APPS))
    D["ds_cm_hosts"] = live(
        "| inputlookup dcloud_host_service | search host IN %s "
        "| join type=left max=1 host [ search index=berlin_web sourcetype=port:probe earliest=-5m "
        "| stats latest(open) as o by host ] "
        "| join type=left max=1 host [ search index=berlin_metrics sourcetype=linux:metrics earliest=-5m "
        "| stats latest(cpu_pct) as cpu latest(mem_used_pct) as mem by host ] "
        "| join type=left max=1 host [ search index=berlin_db sourcetype=postgres:metrics earliest=-2m "
        "| stats latest(role) as role latest(connections) as conns by host ] "
        "| eval Status=case(o=1,\"UP\",o=0,\"DOWN\",true(),\"NO DATA\"), \"CPU %%\"=round(cpu,1), "
        "\"Memory %%\"=round(mem,1), Role=coalesce(role,\"-\"), Connections=coalesce(conns,\"-\") "
        "| table itsi_service host Status Role \"CPU %%\" \"Memory %%\" Connections "
        "| rename itsi_service as CI host as Host" % IN(CM_HOSTS))
    D["ds_cm_lag_t"] = ds("index=berlin_db sourcetype=postgres:metrics role=primary "
                          "| eval lag_mb=round(repl_lag_bytes/1048576,2) | timechart span=1m max(lag_mb) as \"Lag MB\"")
    D["ds_cm_conn_t"] = ds("index=berlin_db sourcetype=postgres:metrics host IN %s "
                           "| timechart span=1m max(connections) by host" % IN(CM_DBS))

    V["cm_e2e"] = sv("End-to-end /healthz", "ds_cm_e2e", matches=UPDOWN)
    V["cm_lat"] = sv("Latency", "ds_cm_lat", unit="ms", ranges=[(None, 500, GREEN), (500, 1500, AMBER), (1500, None, RED)])
    V["cm_backends"] = sv("VIP backends up", "ds_cm_backends")
    V["cm_5xx"] = sv("5xx rate", "ds_cm_5xx", unit="%", ranges=[(None, 5, GREEN), (5, 20, AMBER), (20, None, RED)])
    V["cm_writes"] = sv("Failed case writes", "ds_cm_writes", unit="%",
                        ranges=[(None, 10, GREEN), (10, 50, AMBER), (50, None, RED)])
    V["cm_lag"] = sv("Replication lag", "ds_cm_lag", unit="MB", ranges=[(None, 16, GREEN), (16, 64, AMBER), (64, None, RED)])
    V["cm_resp"] = chart("splunk.column", "VIP responses per minute", "ds_cm_resp", colors={"2xx-4xx": GREEN, "5xx": RED},
                         stack=True)
    V["cm_applat"] = chart("splunk.line", "Latency by app server (ms)", "ds_cm_applat", "ms")
    V["cm_hosts"] = table("Case Management hosts", "ds_cm_hosts", ["Status", "Role"], ["CPU %", "Memory %"])
    V["cm_lag_t"] = chart("splunk.area", "Replication lag (MB)", "ds_cm_lag_t", "MB", {"Lag MB": AMBER})
    V["cm_conn_t"] = chart("splunk.line", "PostgreSQL connections", "ds_cm_conn_t")
    t = Tab("Case Management")
    t.row(130, ("cm_e2e", 1), ("cm_lat", 1), ("cm_backends", 1), ("cm_5xx", 1), ("cm_writes", 1), ("cm_lag", 1))
    t.row(260, ("cm_resp", 1), ("cm_applat", 1))
    t.row(340, ("cm_hosts", 1))
    t.row(260, ("cm_lag_t", 1), ("cm_conn_t", 1))
    tabs.append(t)

    # ---------------------------------------------- Network & Directory App
    def probe_sv(host):
        return live("%s sourcetype=port:probe host=%s earliest=-5m | stats count as c latest(open) as o "
                    "| eval v=if(c>0 AND o=1,\"UP\",\"DOWN\") | table v" % (WEB, host))
    D["ds_rb"] = probe_sv("cat8kv-berlin")
    D["ds_rl"] = probe_sv("cat8kv-london")
    D["ds_dir"] = live("index=berlin_web sourcetype=webapp:probe earliest=-5m | stats count as c latest(reachable) as r "
                       "| eval v=if(c>0 AND r=1,\"UP\",\"DOWN\") | table v")
    D["ds_dir_lat"] = live("index=berlin_web sourcetype=webapp:probe reachable=1 | stats avg(latency_ms) as v "
                           "| eval v=round(coalesce(v,0))")
    D["ds_dir_db"] = probe_sv("db-berlin")
    D["ds_net_t"] = ds("%s sourcetype=port:probe host IN (cat8kv-berlin,cat8kv-london) "
                       "| timechart span=1m min(open) by host" % WEB)
    D["ds_dir_t"] = ds("index=berlin_web sourcetype=webapp:probe | timechart span=1m avg(latency_ms) as \"Latency ms\" "
                       "min(reachable) as Reachable")
    D["ds_dir_hosts"] = live("%s sourcetype=linux:metrics host IN (webapp-berlin,db-berlin) earliest=-5m "
                             "| stats latest(cpu_pct) as c latest(mem_used_pct) as m by host "
                             "| eval \"CPU %%\"=round(c,1), \"Memory %%\"=round(m,1) | table host \"CPU %%\" \"Memory %%\" "
                             "| rename host as Host" % MET)

    V["net_rb"] = sv("Router Berlin", "ds_rb", matches=UPDOWN)
    V["net_rl"] = sv("Router London", "ds_rl", matches=UPDOWN)
    V["net_dir"] = sv("Directory App", "ds_dir", matches=UPDOWN)
    V["net_dir_lat"] = sv("Directory App latency", "ds_dir_lat", unit="ms",
                          ranges=[(None, 500, GREEN), (500, 1500, AMBER), (1500, None, RED)])
    V["net_dir_db"] = sv("Directory DB", "ds_dir_db", matches=UPDOWN)
    V["net_t"] = chart("splunk.line", "Router reachability (1 = up)", "ds_net_t", ymax=1)
    V["net_dir_t"] = chart("splunk.line", "Directory App latency + reachability", "ds_dir_t",
                           colors={"Latency ms": BLUE, "Reachable": GREEN})
    V["net_dir_hosts"] = table("Directory App hosts", "ds_dir_hosts", (), ["CPU %", "Memory %"])
    t = Tab("Network & Directory App")
    t.row(130, ("net_rb", 1), ("net_rl", 1), ("net_dir", 1), ("net_dir_lat", 1), ("net_dir_db", 1))
    t.row(260, ("net_t", 1), ("net_dir_t", 1))
    t.row(220, ("net_dir_hosts", 1))
    tabs.append(t)

    # -------------------------------------------------------------- Two lenses
    D["ds_lens"] = chain("ds_hosts", "| eval \"Zabbix problems\"=if(zbx_open>0, mvjoin(zbx_problems,\"; \"), \"-\") "
                                     "| table host itsi_service splunk_status zabbix_status verdict \"Zabbix problems\" "
                                     "| rename host as Host itsi_service as CI splunk_status as Splunk "
                                     "zabbix_status as Zabbix verdict as Verdict "
                                     "| eval r=case(Verdict=\"Both see a problem\",0, Verdict=\"Only Splunk\",1, "
                                     "Verdict=\"Only Zabbix\",2, Verdict=\"No data\",3, true(),4) "
                                     "| sort r Host | fields - r")
    D["ds_lens_t"] = ds(
        "%s sourcetype=port:probe host IN %s | eval down=if(open=0,host,null()) "
        "| timechart span=5m dc(down) as \"Splunk: hosts down\" "
        "| appendcols [ search %s status=PROBLEM | timechart span=5m dc(host) as \"Zabbix: hosts with new problems\" ]"
        % (WEB, IN(LENS_HOSTS), ZBX))
    D["ds_first"] = ds(
        "%s sourcetype=port:probe open=0 host IN %s | stats min(_time) as s by host "
        "| append [ search %s status=PROBLEM host IN %s | stats min(_time) as z by host ] "
        "| stats min(s) as s min(z) as z by host "
        "| eval lead=round(z-s), \"Detected first\"=case(isnull(z),\"Only Splunk\", isnull(s),\"Only Zabbix\", "
        "lead>0,\"Splunk\", lead<0,\"Zabbix\", true(),\"Same time\"), "
        "\"Splunk saw it\"=strftime(s,\"%%F %%T\"), \"Zabbix saw it\"=strftime(z,\"%%F %%T\"), "
        "\"Lead (s)\"=abs(lead) | table host \"Splunk saw it\" \"Zabbix saw it\" \"Detected first\" \"Lead (s)\" "
        "| rename host as Host" % (WEB, IN(LENS_HOSTS), ZBX, IN(LENS_HOSTS)))
    D["ds_first_sum"] = chain("ds_first", "| stats count by \"Detected first\"")

    V["lens_hdr"] = md(
        "## Two lenses, one datacenter\n"
        "**Splunk** measures from the outside and from the data (port/HTTP probes, forwarder metrics, logs, "
        "Proxmox API). **Zabbix** measures with agents, SNMP and templates and pushes every problem to Splunk via HEC. "
        "*Only Zabbix* usually means a threshold problem (CPU, memory, replication) on a host that is still reachable; "
        "*Only Splunk* means a probe fails while Zabbix has not (yet) raised a problem.")
    V["lens_table"] = table("Per host: what each tool sees right now", "ds_lens", ["Splunk", "Zabbix", "Verdict"])
    V["lens_t"] = chart("splunk.line", "Problems over time — both tools", "ds_lens_t",
                        colors={"Splunk: hosts down": TEAL, "Zabbix: hosts with new problems": AMBER})
    V["lens_first"] = table("Who detected it first (time range)", "ds_first", ["Detected first"])
    V["lens_first_sum"] = chart("splunk.pie", "First detections", "ds_first_sum")
    t = Tab("Two lenses")
    t.row(110, ("lens_hdr", 1))
    t.row(420, ("lens_table", 1))
    t.row(260, ("lens_t", 1))
    t.row(300, ("lens_first", 3), ("lens_first_sum", 1))
    tabs.append(t)

    layout_defs = {}
    for i, tab in enumerate(tabs):
        layout_defs["layout_%d" % i] = {"type": "absolute", "options": {"width": W, "height": tab.y + 20,
                                                                         "backgroundColor": "#0b0e13"},
                                        "structure": tab.items}
    return {
        "title": "Berlin Datacenter - Splunk lens",
        "description": "Proxmox, Case Management, Directory App and network through Splunk's lens - "
                       "the same pages as the Zabbix dashboard, plus a side-by-side comparison.",
        "dataSources": D,
        "visualizations": V,
        "inputs": {"input_time": {"type": "input.timerange", "title": "Time range",
                                  "options": {"token": "global_time", "defaultValue": "-4h@m,now"}}},
        "defaults": {"dataSources": {"ds.search": {"options": {"queryParameters": {
            "earliest": "$global_time.earliest$", "latest": "$global_time.latest$"}}}}},
        "layout": {"globalInputs": ["input_time"],
                   "tabs": {"items": [{"layoutId": "layout_%d" % i, "label": tb.label} for i, tb in enumerate(tabs)]},
                   "layoutDefinitions": layout_defs},
    }


def main():
    d = build()
    xml = ('<dashboard version="2" theme="dark">\n  <label>%s</label>\n  <description>%s</description>\n'
           '  <definition><![CDATA[\n%s\n]]></definition>\n  <meta type="hiddenElements"><![CDATA[\n'
           '{"hideEdit": false, "hideOpenInSearch": false, "hideExport": false}\n]]></meta>\n</dashboard>\n'
           % (d["title"], d["description"], json.dumps(d, indent=2)))
    with open(OUT, "w") as fh:
        fh.write(xml)
    print("wrote %s (%d searches, %d panels, %d tabs)" % (os.path.normpath(OUT), len(d["dataSources"]),
                                                           len(d["visualizations"]), len(d["layout"]["tabs"]["items"])))


if __name__ == "__main__":
    main()
