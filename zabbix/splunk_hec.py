#!/usr/bin/env python3
# ===========================================================================
# splunk_hec.py - Zabbix alert script: push one problem / recovery / update
# event to Splunk HEC as JSON (sourcetype zabbix:event).
#
# Installed to /usr/lib/zabbix/alertscripts/ by zabbix/deploy-zabbix.sh and
# wired up as the "Splunk HEC" media type by configure_zabbix.py. A script media
# type (not a JavaScript webhook) because Zabbix's webhook HttpRequest cannot
# skip TLS verification and the lab's HEC uses Splunk's self-signed cert.
#
# Arguments (order = media type parameters in configure_zabbix.py):
#   hec_url hec_token zabbix_url event_id event_value update_status nseverity
#   severity event_name host host_name host_ip trigger_id tags_json opdata
#   event_datetime duration ack_status update_action update_user hostgroups
#   update_message
# The index is picked from the event's `site` tag (berlin|london -> <site>_zabbix)
# so the lab's per-location RBAC applies to Zabbix problems too.
# ===========================================================================
import json
import ssl
import sys
import time
from urllib import request, error

FIELDS = ["hec_url", "hec_token", "zabbix_url", "event_id", "event_value", "update_status",
          "nseverity", "severity", "event_name", "host", "host_name", "host_ip", "trigger_id",
          "tags_json", "opdata", "event_datetime", "duration", "ack_status", "update_action",
          "update_user", "hostgroups", "update_message"]


def clean(v):
    # Zabbix leaves a macro it cannot resolve in this context as literal text.
    v = (v or "").strip()
    return "" if (v.startswith("{") and v.endswith("}") and " " not in v) else v


def main(argv):
    a = dict(zip(FIELDS, [clean(x) for x in argv] + [""] * (len(FIELDS) - len(argv))))
    try:
        tags = {t["tag"]: t.get("value", "") for t in json.loads(a["tags_json"] or "[]")}
    except (ValueError, TypeError, KeyError):
        tags = {}

    if a["update_status"] == "1":
        status = "UPDATE"
    elif a["event_value"] == "0":
        status = "RESOLVED"
    else:
        status = "PROBLEM"
    site = tags.get("site", "berlin")
    index = "%s_zabbix" % (site if site in ("berlin", "london") else "berlin")

    event = {
        "source_tool": "zabbix",
        "status": status,
        "event_id": a["event_id"],
        "trigger_id": a["trigger_id"],
        "problem": a["event_name"],
        "severity": a["severity"],
        "nseverity": int(a["nseverity"]) if a["nseverity"].isdigit() else None,
        "host": a["host"],
        "host_name": a["host_name"],
        "host_ip": a["host_ip"],
        "hostgroups": [g.strip() for g in a["hostgroups"].split(",") if g.strip()],
        "opdata": a["opdata"],
        "event_started": a["event_datetime"],
        "duration": a["duration"],
        "acknowledged": a["ack_status"] == "Yes",
        "update_action": a["update_action"],
        "update_user": a["update_user"],
        "update_message": a["update_message"],
        "tags": tags,
        "site": site,
        "service": tags.get("service", ""),
        "ci": tags.get("ci", ""),
        "zabbix_url": "%s/tr_events.php?triggerid=%s&eventid=%s" % (a["zabbix_url"], a["trigger_id"], a["event_id"])
                      if a["zabbix_url"] and a["trigger_id"] else "",
    }
    payload = {"time": round(time.time(), 3), "host": a["host"] or "zabbix", "source": "zabbix",
               "sourcetype": "zabbix:event", "index": index, "event": event}

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = request.Request(a["hec_url"], data=json.dumps(payload).encode(),
                          headers={"Authorization": "Splunk %s" % a["hec_token"],
                                   "Content-Type": "application/json"}, method="POST")
    try:
        with request.urlopen(req, timeout=10, context=ctx) as r:
            r.read()
    except error.HTTPError as exc:
        sys.stderr.write("HEC HTTP %s: %s\n" % (exc.code, exc.read().decode()[:300]))
        return 1
    except (error.URLError, OSError) as exc:
        sys.stderr.write("HEC unreachable (%s): %s\n" % (a["hec_url"], exc))
        return 1
    print("sent %s %s %s -> %s" % (status, a["host"], a["event_id"], index))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
