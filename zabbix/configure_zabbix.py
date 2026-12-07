#!/usr/bin/env python3
# ===========================================================================
# configure_zabbix.py - configure the lab's Zabbix through its JSON-RPC API.
# Runs inside the Zabbix container (zabbix/deploy-zabbix.sh calls it) and is
# idempotent: every object is matched by name and created or updated.
#
#   * Admin password -> lab password
#   * host groups      dCloud/Network, dCloud/Datacenter, dCloud/Directory App, dCloud/Case Management
#   * hosts            routers (SNMP), Proxmox (API), webapp/db + the 8 Case Management LXCs
#                      (Zabbix agent 2 + agentless ICMP / HTTP checks). Technical host
#                      name = the Splunk host label, visible name = CI name, so events
#                      line up with every other Splunk source.
#   * "Splunk HEC" media type + user + action: every problem, recovery and
#     update is pushed to Splunk HEC (zabbix/splunk_hec.py).
#   * "ITSI Business Services" host (dCloud/Business Services): trapper items
#     itsi.health[...] / itsi.status[...] per business service, fed by Splunk
#     (zabbix_bridge app, "dCloud - ITSI health to Zabbix"), with triggers.
#
# Environment: ZBX_ADMIN_PW, ZBX_URL, HEC_URL, HEC_TOKEN, SNMP_COMMUNITY,
#   PVE_HOST, PVE_TOKEN_ID, PVE_TOKEN_SECRET, PG_MON_USER, PG_MON_PW,
#   ZBX_PRESENT (space-separated container host labels that exist; unset = all).
# ===========================================================================
import json
import os
import sys
import time
from urllib import request, error

from dashboard import ensure_dashboard

API = os.environ.get("ZBX_API", "http://127.0.0.1/api_jsonrpc.php")
ADMIN_PW = os.environ.get("ZBX_ADMIN_PW", "C1sco12345")
ZBX_URL = os.environ.get("ZBX_URL", "http://198.18.3.70")
HEC_URL = os.environ.get("HEC_URL", "https://198.18.1.124:8088/services/collector/event")
HEC_TOKEN = os.environ.get("HEC_TOKEN", "d1c0feed-5abc-4a1b-9c2d-000000000002")
SNMP_COMMUNITY = os.environ.get("SNMP_COMMUNITY", "dcloud")
PVE_HOST = os.environ.get("PVE_HOST", "198.18.3.11")
PVE_TOKEN_ID = os.environ.get("PVE_TOKEN_ID", "")
PVE_TOKEN_SECRET = os.environ.get("PVE_TOKEN_SECRET", "")
PG_MON_USER = os.environ.get("PG_MON_USER", "zbx_monitor")
PG_MON_PW = os.environ.get("PG_MON_PW", "C1sco12345")
PRESENT = set(os.environ.get("ZBX_PRESENT", "").split()) if os.environ.get("ZBX_PRESENT") else None

T_CISCO, T_PVE, T_LINUX = "Cisco IOS by SNMP", "Proxmox VE by HTTP", "Linux by Zabbix agent"
T_PG, T_HAPROXY, T_ICMP = "PostgreSQL by Zabbix agent 2", "HAProxy by HTTP", "ICMP Ping"

G_NET, G_DC, G_DIR, G_CASEMGMT = "dCloud/Network", "dCloud/Datacenter", "dCloud/Directory App", "dCloud/Case Management"
G_BIZ = "dCloud/Business Services"

# Same names as splunk/apps/service_ops/lookups/dcloud_business_services.csv.
BUSINESS_SERVICES = [("Case Management", 1), ("Directory App", 1), ("Network Berlin", 1),
                     ("Datacenter Berlin", 1), ("Network London", 2), ("Splunk Platform", 2),
                     ("Servers Berlin", 2), ("Servers London", 2)]
ITSI_HOST = "itsi-business-services"
ITSI_STATUS = ["Operational", "Degraded performance", "Partial outage", "Major outage", "Maintenance", "No data"]

PG_MACROS = {"{$PG.CONNSTRING.AGENT2}": "tcp://localhost:5432", "{$PG.URI}": "tcp://localhost:5432",
             "{$PG.USER}": PG_MON_USER, "{$PG.PASSWORD}": PG_MON_PW,
             "{$PG.DATABASE}": "postgres", "{$PG.DB}": "postgres"}
HAPROXY_MACROS = {"{$HAPROXY.STATS.SCHEME}": "http", "{$HAPROXY.STATS.PORT}": "8404",
                  "{$HAPROXY.STATS.PATH}": "stats"}


def H(host, name, ip, group, site, service, templates, iface="agent", macros=None, web=None, container=False):
    return dict(host=host, name=name, ip=ip, group=group, site=site, service=service,
                templates=templates, iface=iface, macros=macros or {}, web=web or [], container=container)


HOSTS = [
    H("cat8kv-berlin", "cat8kv-berlin (Router Berlin)", "198.18.3.32", G_NET, "berlin", "Network",
      [T_CISCO], iface="snmp"),
    H("cat8kv-london", "cat8kv-london (Router London)", "198.18.2.32", G_NET, "london", "Network",
      [T_CISCO], iface="snmp"),
    H("proxmox-berlin", "proxmox-berlin (Proxmox VE)", PVE_HOST, G_DC, "berlin", "Datacenter",
      [T_PVE, T_ICMP],
      macros={"{$PVE.URL.HOST}": PVE_HOST, "{$PVE.URL.PORT}": "8006",
              "{$PVE.TOKEN.ID}": PVE_TOKEN_ID, "{$PVE.TOKEN.SECRET}": PVE_TOKEN_SECRET}),
    H("webapp-berlin", "webapp-berlin (Directory App web)", "198.18.3.50", G_DIR, "berlin", "Directory App",
      [T_LINUX, T_ICMP], web=[("Directory App healthz", "http://198.18.3.50:8080/healthz", 4)], container=True),
    H("db-berlin", "db-berlin (Directory App DB)", "198.18.3.51", G_DIR, "berlin", "Directory App",
      [T_LINUX, T_PG, T_ICMP], macros=PG_MACROS, container=True),
    H("kpsg-nnv-40165", "CaseMgmt-VIPGB-40165-PRD", "198.18.3.60", G_CASEMGMT, "berlin", "Case Management",
      [T_LINUX, T_HAPROXY, T_ICMP], macros=HAPROXY_MACROS,
      web=[("Case Management end-to-end", "http://198.18.3.60/healthz", 5)], container=True),
] + [
    H("kpsg-nnv-4040%d" % n, "CaseMgmt-LOAS-4040%d-PRD" % n, "198.18.3.6%d" % n, G_CASEMGMT, "berlin", "Case Management",
      [T_LINUX, T_ICMP], web=[("App server healthz", "http://198.18.3.6%d:8080/healthz/local" % n, 3)],
      container=True)
    for n in (1, 2, 3, 4)
] + [
    H("kpsg-sdv-40453", "Postgre-CLGRP-40453-PRD", "198.18.3.65", G_CASEMGMT, "berlin", "Case Management",
      [T_LINUX, T_HAPROXY, T_ICMP], macros=HAPROXY_MACROS, container=True),
    H("kpsg-nnv-40451", "Postgre-PGSSQL-40451-PRD", "198.18.3.66", G_CASEMGMT, "berlin", "Case Management",
      [T_LINUX, T_PG, T_ICMP], macros=PG_MACROS, container=True),
    H("kpsg-nnv-40452", "Postgre-PGSSQL-40452-PRD", "198.18.3.67", G_CASEMGMT, "berlin", "Case Management",
      [T_LINUX, T_PG, T_ICMP], macros=PG_MACROS, container=True),
]

# Media type parameters, in the argument order zabbix/splunk_hec.py expects.
HEC_PARAMS = ["{ALERT.SENDTO}", HEC_TOKEN, ZBX_URL, "{EVENT.ID}", "{EVENT.VALUE}", "{EVENT.UPDATE.STATUS}",
              "{EVENT.NSEVERITY}", "{EVENT.SEVERITY}", "{EVENT.NAME}", "{HOST.HOST}", "{HOST.NAME}",
              "{HOST.IP}", "{TRIGGER.ID}", "{EVENT.TAGSJSON}", "{EVENT.OPDATA}", "{EVENT.DATE} {EVENT.TIME}",
              "{EVENT.DURATION}", "{EVENT.ACK.STATUS}", "{EVENT.UPDATE.ACTION}", "{USER.FULLNAME}",
              "{TRIGGER.HOSTGROUP.NAME}", "{EVENT.UPDATE.MESSAGE}"]


class ZabbixError(Exception):
    pass


class Zabbix:
    def __init__(self, url):
        self.url, self.token, self.n = url, None, 0

    def call(self, method, params=None):
        self.n += 1
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": self.n}
        hdrs = {"Content-Type": "application/json-rpc"}
        if self.token and method not in ("user.login", "apiinfo.version"):
            hdrs["Authorization"] = "Bearer %s" % self.token
        req = request.Request(self.url, data=json.dumps(body).encode(), headers=hdrs, method="POST")
        with request.urlopen(req, timeout=300) as r:
            res = json.loads(r.read().decode())
        if "error" in res:
            raise ZabbixError("%s: %s %s" % (method, res["error"].get("message"), res["error"].get("data")))
        return res["result"]

    def login(self, user, pw):
        self.token = self.call("user.login", {"username": user, "password": pw})


def wait_for_api(z):
    for _ in range(60):
        try:
            return z.call("apiinfo.version")
        except (error.URLError, OSError, ValueError, ZabbixError):
            time.sleep(3)
    sys.exit("ERROR: Zabbix API at %s did not come up." % API)


def admin_login(z):
    try:
        z.login("Admin", ADMIN_PW)
        return
    except ZabbixError:
        pass
    z.login("Admin", "zabbix")
    uid = z.call("user.get", {"filter": {"username": "Admin"}, "output": ["userid"]})[0]["userid"]
    z.call("user.update", {"userid": uid, "current_passwd": "zabbix", "passwd": ADMIN_PW})
    print("Admin password set to the lab password.")
    z.login("Admin", ADMIN_PW)


def ensure_group(z, name):
    got = z.call("hostgroup.get", {"filter": {"name": [name]}, "output": ["groupid"]})
    if got:
        return got[0]["groupid"]
    return z.call("hostgroup.create", {"name": name})["groupids"][0]


def interfaces(spec):
    if spec["iface"] == "snmp":
        return [{"type": 2, "main": 1, "useip": 1, "ip": spec["ip"], "dns": "", "port": "161",
                 "details": {"version": 2, "bulk": 1, "community": "{$SNMP_COMMUNITY}"}}]
    # Agent interface also serves the agentless ICMP / simple checks.
    return [{"type": 1, "main": 1, "useip": 1, "ip": spec["ip"], "dns": "", "port": "10050"}]


def ensure_host(z, spec, gid, tmpl_ids):
    templates = [n for n in spec["templates"] if n in tmpl_ids]
    macros = dict(spec["macros"])
    if spec["iface"] == "snmp":
        macros["{$SNMP_COMMUNITY}"] = SNMP_COMMUNITY
    tags = [{"tag": "site", "value": spec["site"]}, {"tag": "service", "value": spec["service"]},
            {"tag": "ci", "value": spec["name"].split(" (")[0]}, {"tag": "source", "value": "dcloud-lab"}]
    base = {"name": spec["name"], "groups": [{"groupid": gid}], "tags": tags,
            "macros": [{"macro": k, "value": v} for k, v in macros.items() if v != ""]}
    got = z.call("host.get", {"filter": {"host": [spec["host"]]}, "output": ["hostid"]})

    def attempt(names):
        p = dict(base, templates=[{"templateid": tmpl_ids[n]} for n in names])
        if got:
            z.call("host.update", dict(p, hostid=got[0]["hostid"]))
            return got[0]["hostid"]
        return z.call("host.create", dict(p, host=spec["host"], interfaces=interfaces(spec)))["hostids"][0]

    try:
        hid = attempt(templates)
    except ZabbixError as exc:
        # Some network templates already carry ICMP items; link without ICMP Ping then.
        if T_ICMP not in templates:
            raise
        print("  note: %s - retrying without '%s' (%s)" % (spec["host"], T_ICMP, str(exc)[:120]))
        hid = attempt([n for n in templates if n != T_ICMP])
    for wname, url, prio in spec["web"]:
        ensure_web(z, hid, spec["host"], wname, url, prio)
    return hid


def ensure_web(z, hid, host, name, url, prio):
    if not z.call("httptest.get", {"hostids": [hid], "filter": {"name": [name]}, "output": ["httptestid"]}):
        z.call("httptest.create", {"name": name, "hostid": hid, "delay": "1m", "retries": 1,
                                   "steps": [{"name": "GET", "url": url, "status_codes": "200",
                                              "no": 1, "timeout": "10s", "follow_redirects": 0}]})
    desc = "HTTP check failed: %s on {HOST.NAME}" % name
    if not z.call("trigger.get", {"hostids": [hid], "filter": {"description": [desc]}, "output": ["triggerid"]}):
        z.call("trigger.create", {"description": desc, "priority": prio,
                                  "expression": "last(/%s/web.test.fail[%s])<>0" % (host, name),
                                  "opdata": "Failed step: {ITEM.LASTVALUE1}",
                                  "tags": [{"tag": "check", "value": "http"}]})


def ensure_splunk_forwarding(z):
    mt = {"name": "Splunk HEC", "type": 1, "exec_path": "splunk_hec.py", "status": 0,
          "description": "Pushes every Zabbix problem, recovery and update to Splunk HEC (dCloud lab).",
          "parameters": [{"sortorder": i, "value": v} for i, v in enumerate(HEC_PARAMS)],
          "message_templates": [
              {"eventsource": 0, "recovery": r, "subject": s, "message": "{EVENT.NAME} on {HOST.NAME}"}
              for r, s in ((0, "Problem: {EVENT.NAME}"), (1, "Resolved: {EVENT.NAME}"), (2, "Updated: {EVENT.NAME}"))]}
    got = z.call("mediatype.get", {"filter": {"name": ["Splunk HEC"]}, "output": ["mediatypeid"]})
    if got:
        mtid = got[0]["mediatypeid"]
        z.call("mediatype.update", dict(mt, mediatypeid=mtid))
    else:
        mtid = z.call("mediatype.create", mt)["mediatypeids"][0]

    media = [{"mediatypeid": mtid, "sendto": HEC_URL, "active": 0, "severity": 63,
              "period": "1-7,00:00-24:00"}]
    gid = z.call("usergroup.get", {"filter": {"name": ["Zabbix administrators"]}, "output": ["usrgrpid"]})[0]["usrgrpid"]
    got = z.call("user.get", {"filter": {"username": ["splunk-hec"]}, "output": ["userid"]})
    if got:
        uid = got[0]["userid"]
        z.call("user.update", {"userid": uid, "medias": media})
    else:
        uid = z.call("user.create", {"username": "splunk-hec", "name": "Splunk", "surname": "Forwarder",
                                     "passwd": ADMIN_PW + "!Fwd", "roleid": "3",
                                     "usrgrps": [{"usrgrpid": gid}], "medias": media})["userids"][0]

    if not z.call("action.get", {"filter": {"name": ["Forward to Splunk"]}, "output": ["actionid"]}):
        z.call("action.create", {
            "name": "Forward to Splunk", "eventsource": 0, "status": 0, "esc_period": "1h",
            "filter": {"evaltype": 0, "conditions": []},
            "operations": [{"operationtype": 0, "esc_step_from": 1, "esc_step_to": 1,
                            "opmessage": {"default_msg": 1, "mediatypeid": mtid},
                            "opmessage_usr": [{"userid": uid}]}],
            "recovery_operations": [{"operationtype": 11, "opmessage": {"default_msg": 1}}],
            "update_operations": [{"operationtype": 12, "opmessage": {"default_msg": 1}}]})
    print("Splunk forwarding: media type 'Splunk HEC' -> %s, action 'Forward to Splunk'." % HEC_URL)


def ensure_itsi_host(z, gid):
    # Tag source=itsi: the Splunk side skips these problems (they come from ITSI).
    tags = [{"tag": "site", "value": "berlin"}, {"tag": "source", "value": "itsi"},
            {"tag": "ci", "value": "ITSI"}]
    got = z.call("host.get", {"filter": {"host": [ITSI_HOST]}, "output": ["hostid"]})
    base = {"name": "ITSI Business Services", "groups": [{"groupid": gid}], "tags": tags,
            "description": "Pushed by Splunk ITSI (zabbix_bridge app) every minute - not polled."}
    if got:
        hid = got[0]["hostid"]
        z.call("host.update", dict(base, hostid=hid))
    else:
        hid = z.call("host.create", dict(base, host=ITSI_HOST))["hostids"][0]

    vm = z.call("valuemap.get", {"hostids": [hid], "filter": {"name": ["ITSI status"]}, "output": ["valuemapid"]})
    maps = [{"value": str(i), "newvalue": t} for i, t in enumerate(ITSI_STATUS)]
    if vm:
        vmid = vm[0]["valuemapid"]
        z.call("valuemap.update", {"valuemapid": vmid, "mappings": maps})
    else:
        vmid = z.call("valuemap.create", {"hostid": hid, "name": "ITSI status", "mappings": maps})["valuemapids"][0]

    def item(key, name, vtype, svc=None, units="", valuemap=None):
        p = {"name": name, "key_": key, "type": 2, "value_type": vtype, "units": units,
             "history": "31d", "trends": "365d" if vtype in (0, 3) else "0",
             "tags": [{"tag": "service", "value": svc}] if svc else [{"tag": "component", "value": "bridge"}],
             "valuemapid": valuemap or "0"}
        got = z.call("item.get", {"hostids": [hid], "filter": {"key_": [key]}, "output": ["itemid"]})
        if got:
            z.call("item.update", dict(p, itemid=got[0]["itemid"]))
        else:
            z.call("item.create", dict(p, hostid=hid))

    def trigger(desc, expr, prio, svc=None, opdata=""):
        tags = [{"tag": "service", "value": svc}] if svc else []
        p = {"description": desc, "expression": expr, "priority": prio, "manual_close": 1,
             "opdata": opdata, "tags": tags + [{"tag": "check", "value": "itsi"}]}
        got = z.call("trigger.get", {"hostids": [hid], "filter": {"description": [desc]}, "output": ["triggerid"]})
        if got:
            z.call("trigger.update", dict({k: v for k, v in p.items() if k != "expression"},
                                          triggerid=got[0]["triggerid"], expression=expr))
        else:
            z.call("trigger.create", p)

    item("itsi.bridge.services", "ITSI bridge: business services pushed", 3)
    trigger("Splunk ITSI bridge: no health data for 10m",
            "nodata(/%s/itsi.bridge.services,10m)=1" % ITSI_HOST, 2)
    for svc, tier in BUSINESS_SERVICES:
        hk, sk = 'itsi.health["%s"]' % svc, 'itsi.status["%s"]' % svc
        item(hk, "%s - ITSI health" % svc, 3, svc)
        item(sk, "%s - ITSI status" % svc, 3, svc, valuemap=vmid)
        st = "last(/%s/%s)" % (ITSI_HOST, sk)
        od = "Health {ITEM.LASTVALUE2}"
        hl = "last(/%s/%s)" % (ITSI_HOST, hk)
        # Tier 1 outages page as Disaster / High, Tier 2 one level lower.
        trigger("ITSI: %s - major outage" % svc, "%s=3 and %s>=0" % (st, hl), 5 if tier == 1 else 4, svc, od)
        trigger("ITSI: %s - partial outage" % svc, "%s=2 and %s>=0" % (st, hl), 4 if tier == 1 else 3, svc, od)
        trigger("ITSI: %s - degraded" % svc, "%s=1 and %s>=0" % (st, hl), 2, svc, od)
    print("ITSI host '%s': %d business services (health + status items, triggers)." % (ITSI_HOST, len(BUSINESS_SERVICES)))
    return hid


def main():
    z = Zabbix(API)
    print("Zabbix API %s" % wait_for_api(z))
    admin_login(z)

    names = sorted({n for h in HOSTS for n in h["templates"]})
    found = z.call("template.get", {"filter": {"host": names}, "output": ["templateid", "host"]})
    tmpl_ids = {t["host"]: t["templateid"] for t in found}
    for n in names:
        if n not in tmpl_ids:
            print("WARN: template '%s' not found - hosts are linked without it." % n)

    groups = {}
    done, skipped = 0, []
    for spec in HOSTS:
        if spec["container"] and PRESENT is not None and spec["host"] not in PRESENT:
            skipped.append(spec["host"])
            continue
        if spec["host"] == "proxmox-berlin" and not PVE_TOKEN_SECRET:
            print("WARN: no Proxmox API token - proxmox-berlin gets ICMP only.")
            spec = dict(spec, templates=[T_ICMP])
        gid = groups.get(spec["group"]) or groups.setdefault(spec["group"], ensure_group(z, spec["group"]))
        ensure_host(z, spec, gid, tmpl_ids)
        done += 1
        print("  host %-16s %-34s %s" % (spec["host"], spec["name"], ", ".join(spec["templates"])))
    if skipped:
        print("Skipped (container not created): %s" % " ".join(skipped))
    ensure_splunk_forwarding(z)

    gids = {k: groups.get(name) or ensure_group(z, name)
            for k, name in (("net", G_NET), ("dc", G_DC), ("dir", G_DIR), ("cm", G_CASEMGMT),
                            ("biz", G_BIZ))}
    try:
        ensure_itsi_host(z, gids["biz"])
    except ZabbixError as exc:
        print("WARN: ITSI host not configured (%s)" % str(exc)[:300])
    pve = z.call("host.get", {"filter": {"host": ["proxmox-berlin"]}, "output": ["hostid"]})
    try:
        ensure_dashboard(z, gids, pve[0]["hostid"] if pve else None)
    except ZabbixError as exc:
        print("WARN: dashboard not created (%s)" % str(exc)[:300])
    print("Zabbix configured: %d hosts." % done)


if __name__ == "__main__":
    main()
