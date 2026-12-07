#!/usr/bin/env python3
# ===========================================================================
# itsi_maintenance.py - put a business service into maintenance (or end it).
#
#   start  creates an ITSI maintenance window for EVERY ITSI service of the
#          business service (service_ops lookup dcloud_service_catalog), so its
#          KPIs show "maintenance" instead of red, and records the window in the
#          KV store (dcloud_maintenance): the Episode router suppresses its
#          notifications and the status page shows "Maintenance".
#   stop   deletes the ITSI window and ends the KV record.
#   list   shows the KV windows.
#
# Run on the Splunk server:
#   sudo -u splunk /opt/splunk/bin/splunk cmd python3 /opt/dcloud-splunk/itsi/itsi_maintenance.py \
#     start --service "Case Management" --minutes 30 --reason "Patch app servers"
#   ... stop --service "Case Management"
#
# The maintenance REST schema is ITSI-version-sensitive; --verbose prints any
# rejection. The KV record (suppression + status page) is written either way.
# ===========================================================================
import argparse
import base64
import csv
import json
import os
import ssl
import sys
import time
from urllib import request, parse, error

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG = os.path.join(HERE, "..", "splunk", "apps", "service_ops", "lookups", "dcloud_service_catalog.csv")
SERVICES = "servicesNS/nobody/itsi/itoa_interface/service"
CALENDAR = "servicesNS/nobody/SA-ITOA/maintenance_services_interface/maintenance_calendar"
KV = "servicesNS/nobody/service_ops/storage/collections/data/dcloud_maintenance"


class Splunk:
    def __init__(self, base, user, password, verbose=False):
        self.base, self.verbose = base.rstrip("/"), verbose
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self.auth = "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode()

    def call(self, method, path, params=None, json_body=None, form=None):
        url = "%s/%s" % (self.base, path)
        if params:
            url += "?" + parse.urlencode(params)
        headers, data = {"Authorization": self.auth}, None
        if json_body is not None:
            data, headers["Content-Type"] = json.dumps(json_body).encode(), "application/json"
        elif form is not None:
            data, headers["Content-Type"] = parse.urlencode(form).encode(), "application/x-www-form-urlencoded"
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


def catalog_services(business_service):
    with open(CATALOG) as fh:
        return [r["itsi_service"] for r in csv.DictReader(fh) if r["business_service"] == business_service]


def window_title(business_service):
    return "dCloud maintenance - %s" % business_service


def find_calendars(sp, title):
    code, res = sp.call("GET", CALENDAR, params={"filter": json.dumps({"title": title}), "fields": "_key,title"})
    return [c["_key"] for c in res] if code == 200 and isinstance(res, list) else []


def start(sp, args):
    titles = catalog_services(args.service)
    if not titles:
        sys.exit("ERROR: '%s' is not a business service in %s" % (args.service, CATALOG))
    code, res = sp.call("GET", SERVICES, params={"fields": "_key,title"})
    keys = [s["_key"] for s in res if s.get("title") in titles] if code == 200 and isinstance(res, list) else []
    now = int(time.time())
    end = now + args.minutes * 60
    for k in find_calendars(sp, window_title(args.service)):
        sp.call("DELETE", "%s/%s" % (CALENDAR, k))
    if keys:
        cal = {"title": window_title(args.service), "start_time": now, "end_time": end,
               "objects": [{"object_type": "service", "_key": k} for k in keys], "comment": args.reason}
        code, res = sp.call("POST", CALENDAR, json_body=cal)
        if code not in (200, 201):
            code, res = sp.call("POST", CALENDAR, form={"data": json.dumps(cal)})
        print("  ITSI maintenance window for %d services: %s" % (
            len(keys), "created" if code in (200, 201) else "FAILED (HTTP %s) %s" % (code, str(res)[:200])))
    else:
        print("  WARN: no ITSI services found for %s (seeded?) - KV record only." % args.service)
    rec = {"_key": args.service, "business_service": args.service, "start_time": now, "end_time": end,
           "reason": args.reason, "created_by": "itsi_maintenance.py"}
    code, res = sp.call("POST", KV + "/batch_save", json_body=[rec])
    print("  maintenance record: %s (until %s UTC)" % (
        "saved" if code in (200, 201) else "FAILED (HTTP %s) %s" % (code, str(res)[:200]),
        time.strftime("%H:%M", time.gmtime(end))))


def stop(sp, args):
    n = 0
    for k in find_calendars(sp, window_title(args.service)):
        code, _ = sp.call("DELETE", "%s/%s" % (CALENDAR, k))
        n += code in (200, 204)
    print("  ITSI maintenance windows deleted: %d" % n)
    code, _ = sp.call("DELETE", "%s/%s" % (KV, parse.quote(args.service, safe="")))
    print("  maintenance record: %s" % ("removed" if code in (200, 204) else "none (HTTP %s)" % code))


def show(sp, _args):
    code, res = sp.call("GET", KV)
    if code != 200 or not isinstance(res, list) or not res:
        print("  no maintenance windows")
        return
    now = time.time()
    for r in res:
        state = "ACTIVE" if r.get("start_time", 0) <= now < r.get("end_time", 0) else "ended"
        print("  %-20s %-6s until %s UTC  %s" % (r.get("business_service"), state,
              time.strftime("%Y-%m-%d %H:%M", time.gmtime(r.get("end_time", 0))), r.get("reason", "")))


def main():
    ap = argparse.ArgumentParser(description="Business service maintenance windows (ITSI + routing suppression).")
    ap.add_argument("action", choices=["start", "stop", "list"])
    ap.add_argument("--service", help="business service, e.g. Case Management, 'Directory App', 'Network Berlin'")
    ap.add_argument("--minutes", type=int, default=60)
    ap.add_argument("--reason", default="Planned maintenance")
    ap.add_argument("--host", default=os.environ.get("SPLUNK_MGMT", "https://localhost:8089"))
    ap.add_argument("--user", default=os.environ.get("SPLUNK_ADMIN_USER", "admin"))
    ap.add_argument("--password", default=os.environ.get("SPLUNK_ADMIN_PASSWORD", "C1sco12345"))
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    if args.action != "list" and not args.service:
        ap.error("--service is required for %s" % args.action)
    sp = Splunk(args.host, args.user, args.password, args.verbose)
    {"start": start, "stop": stop, "list": show}[args.action](sp, args)


if __name__ == "__main__":
    main()
