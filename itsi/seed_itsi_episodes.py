#!/usr/bin/env python3
# ===========================================================================
# seed_itsi_episodes.py - create the ITSI Notable Event Aggregation Policy that
# groups the "Service degraded (ITSI notable)" and "Zabbix problem (ITSI notable)"
# correlation-search notables into ONE Episode per business service, and publish
# the ITSI service key -> title map (KV dcloud_itsi_service_keys) that those
# searches and the service_ops status page use. Re-run after seed_itsi_demo.py,
# since re-seeding services changes their keys.
#
# Notification is done by the service_ops "Episode router" search (severity x
# business hours / Pikett x maintenance), not by policy action rules.
#
# Why a seeder (not conf): aggregation policies live in the KV store, which the
# dCloud lab wipes on every rebuild - so they must be re-created programmatically
# each session, alongside seed_itsi_demo.py. The correlation search itself is
# config-as-code (splunk/apps/itsi_episodes) and needs no seeding.
#
# Run on the Splunk server (ITSI search head):
#   sudo -u splunk /opt/splunk/bin/splunk cmd python3 \
#     /opt/dcloud-splunk/itsi/seed_itsi_episodes.py --verbose
#
# NOTE: the aggregation-policy REST schema is version-sensitive. Run with
# --verbose; if the POST is rejected, the server's error body is printed so the
# payload can be adjusted for your ITSI version. Even with NO custom policy,
# ITSI's built-in default policy already groups these notables into Episodes -
# this seeder only adds per-service splitting + the Webex action.
# ===========================================================================
import argparse
import base64
import json
import os
import ssl
import sys
from urllib import request, parse, error

# Aggregation policies are managed by the event_management_interface, served by
# SA-ITOA under the nobody context.
POLICY_NS = "servicesNS/nobody/SA-ITOA/event_management_interface"
POLICY_OBJ = "notable_event_aggregation_policy"

CORRELATION_SOURCES = ["dcloud - Service degraded (ITSI notable)", "dcloud - Zabbix problem (ITSI notable)"]
POLICY_TITLE = "dCloud - Business Service Episodes"
OLD_POLICY_TITLES = ["dCloud - Service Episodes"]
KEYS_COLLECTION = "servicesNS/nobody/service_ops/storage/collections/data/dcloud_itsi_service_keys"

WEBEX_MSG = ("\U0001F534 ITSI Episode opened - a dCloud service is degraded "
             "(%source_field%). Open Episode Review / Root Cause Analysis.")


def b64(s):
    return base64.b64encode(s.encode()).decode()


class ITSI:
    def __init__(self, base, user, password, verbose=False):
        self.base = base.rstrip("/")
        self.verbose = verbose
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self._auth = "Basic " + b64("%s:%s" % (user, password))

    def call(self, method, path, params=None, body=None, json_body=None):
        url = "%s/%s" % (self.base, path.lstrip("/"))
        headers = {"Authorization": self._auth}
        if params:
            url += "?" + parse.urlencode(params)
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode()
            headers["Content-Type"] = "application/json"
        elif body is not None:
            data = parse.urlencode(body).encode() if isinstance(body, dict) else body.encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = request.Request(url, data=data, headers=headers, method=method)
        try:
            with request.urlopen(req, timeout=30, context=self.ctx) as r:
                raw = r.read().decode()
                return r.status, (json.loads(raw) if raw.strip().startswith(("{", "[")) else raw)
        except error.HTTPError as exc:
            detail = exc.read().decode()[:800]
            if self.verbose:
                sys.stderr.write("  HTTP %s %s -> %s\n" % (exc.code, path, detail))
            return exc.code, detail

    def find_policy(self, title):
        code, res = self.call("GET", "%s/%s" % (POLICY_NS, POLICY_OBJ),
                              params={"filter": json.dumps({"title": title}), "fields": "_key,title"})
        if code == 200 and isinstance(res, list) and res:
            return res[0].get("_key")
        return None


def policy_payload():
    """Aggregation policy: notables from both correlation searches, one Episode
    per business service (ITSI health + Zabbix for the same outage together)."""
    filter_criteria = {
        "condition": "AND",
        "items": [
            {"type": "clause", "config": {
                "condition": "OR",
                "items": [
                    {"type": "notable_event_field", "config": {
                        "field": "source", "operator": "=", "value": src}}
                    for src in CORRELATION_SOURCES
                ],
            }},
        ],
    }
    # Start a fresh Episode after 30 min without new events for the service.
    breaking_criteria = {
        "condition": "OR",
        "items": [
            {"type": "pause", "config": {"limit": 1800}},
        ],
    }
    rules = []

    return {
        "title": POLICY_TITLE,
        "description": ("One Episode per business service: ITSI health notables and Zabbix "
                        "problems for the same outage. Routed by the service_ops Episode router."),
        "disabled": 0,
        "priority": 6,
        "split_by_field": "business_service",
        "filter_criteria": filter_criteria,
        "breaking_criteria": breaking_criteria,
        "rules": rules,
        "group_severity": "highest",
        "group_status": "highest",
        "group_assignee": "unassigned",
        "group_title": "%business_service% incident",
        "group_description": "ITSI service health and Zabbix problems for %business_service%.",
    }


def publish_service_keys(itsi):
    """Replace KV dcloud_itsi_service_keys with the current ITSI service _key -> title."""
    code, res = itsi.call("GET", "servicesNS/nobody/itsi/itoa_interface/service",
                          params={"fields": "_key,title"})
    if code != 200 or not isinstance(res, list):
        print("  WARN: could not list ITSI services (HTTP %s) - service key map not updated." % code)
        return False
    rows = [{"_key": s["_key"], "itsi_service_id": s["_key"], "itsi_service": s.get("title", "")}
            for s in res if s.get("_key")]
    itsi.call("DELETE", KEYS_COLLECTION)
    code, res = itsi.call("POST", KEYS_COLLECTION + "/batch_save", json_body=rows)
    if code not in (200, 201):
        print("  WARN: could not write the service key map (HTTP %s): %s" % (code, str(res)[:300]))
        print("  Is the service_ops app deployed (apply.sh) and Splunk restarted?")
        return False
    print("  published %d ITSI service keys -> KV dcloud_itsi_service_keys" % len(rows))
    return True


def main():
    ap = argparse.ArgumentParser(description="Seed the ITSI Business Service Episodes aggregation policy.")
    ap.add_argument("--host", default=os.environ.get("SPLUNK_MGMT", "https://localhost:8089"))
    ap.add_argument("--user", default=os.environ.get("SPLUNK_ADMIN_USER", "admin"))
    ap.add_argument("--password", default=os.environ.get("SPLUNK_ADMIN_PASSWORD", "C1sco12345"))
    ap.add_argument("--verbose", action="store_true", help="print server error bodies")
    ap.add_argument("--delete", action="store_true", help="delete the policy instead of creating it")
    args = ap.parse_args()

    itsi = ITSI(args.host, args.user, args.password, verbose=args.verbose)

    existing = itsi.find_policy(POLICY_TITLE)

    if args.delete:
        if not existing:
            print("  nothing to delete (%s not found)" % POLICY_TITLE)
            return 0
        code, _ = itsi.call("DELETE", "%s/%s/%s" % (POLICY_NS, POLICY_OBJ, existing))
        print("  %s policy '%s'" % ("deleted" if code in (200, 204) else "FAILED to delete", POLICY_TITLE))
        return 0 if code in (200, 204) else 1

    publish_service_keys(itsi)

    for old in OLD_POLICY_TITLES:
        key = itsi.find_policy(old)
        if key:
            code, _ = itsi.call("DELETE", "%s/%s/%s" % (POLICY_NS, POLICY_OBJ, key))
            print("  %s old policy '%s'" % ("deleted" if code in (200, 204) else "FAILED to delete", old))

    payload = policy_payload()
    body = {"data": json.dumps(payload)}
    if existing:
        payload["_key"] = existing
        body = {"data": json.dumps(payload)}
        code, res = itsi.call("POST", "%s/%s/%s" % (POLICY_NS, POLICY_OBJ, existing), body=body)
        action = "updated"
    else:
        code, res = itsi.call("POST", "%s/%s" % (POLICY_NS, POLICY_OBJ), body=body)
        action = "created"

    if code in (200, 201):
        print("  %s aggregation policy '%s'" % (action, POLICY_TITLE))
        print("  -> ITSI > Configuration > Notable Event Aggregation Policies to review.")
        return 0

    print("  FAILED to %s policy (HTTP %s)." % (action, code))
    print("  ERROR BODY: %s" % (res,))     # always show it, so we can fix the schema
    print("  Note: ITSI's built-in DEFAULT policy still groups the notables into Episodes;")
    print("  this custom policy adds the per-business-service grouping (ITSI + Zabbix).")
    return 1


if __name__ == "__main__":
    sys.exit(main())
