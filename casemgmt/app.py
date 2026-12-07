#!/usr/bin/env python3
# ===========================================================================
# app.py - Case Management application server (runs on each of the four LOAS containers,
# kpsg-nnv-40401..40404). Pure stdlib HTTP server; psycopg2 for the DB.
#
# Request path:  client -> VIP (HAProxy, kpsg-nnv-40165:80)
#                       -> one of 4 app servers (this process, :8080)
#                       -> PostgreSQL listener (HAProxy, kpsg-sdv-40453:5432)
#                       -> whichever PostgreSQL node is currently PRIMARY.
#
# Endpoints:
#   GET  /               case list + "new case" form; shows which app node served
#                        the page and which DB node answered (inet_server_addr).
#   POST /case           insert a case (write path through the listener).
#   GET  /healthz        200 only if the WHOLE chain works: listener reachable
#                        AND it routes to a writable primary. Else 503.
#   GET  /healthz/local  200 while this process is alive. The VIP health-checks
#                        this, so a DB outage doesn't eject every app node.
#
# Every request is one JSON line in /var/log/casemgmt/access.log -> Splunk
# (index=berlin_web, sourcetype=casemgmt:access).
#
# Env: CASEMGMT_PORT (8080), CASEMGMT_LOG, DB_HOST (listener, 198.18.3.65), DB_PORT,
#      DB_NAME (casemgmt), DB_USER (casemgmt), DB_PASS, CASEMGMT_NODE (CI name label).
# ===========================================================================
import html
import json
import os
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = int(os.environ.get("CASEMGMT_PORT", "8080"))
LOG = os.environ.get("CASEMGMT_LOG", "/var/log/casemgmt/access.log")
DB_HOST = os.environ.get("DB_HOST", "198.18.3.65")
DB_PORT = int(os.environ.get("DB_PORT", "5432"))
DB_NAME = os.environ.get("DB_NAME", "casemgmt")
DB_USER = os.environ.get("DB_USER", "casemgmt")
DB_PASS = os.environ.get("DB_PASS", "C1sco12345")
HOSTNAME = socket.gethostname()
NODE = os.environ.get("CASEMGMT_NODE", HOSTNAME)

# Map DB node IPs to their names so the page / logs say which DB answered.
DB_NODES = dict(p.split("=", 1) for p in os.environ.get(
    "CASEMGMT_DB_NAMES", "198.18.3.66=Postgre-PGSSQL-40451-PRD,198.18.3.67=Postgre-PGSSQL-40452-PRD").split(",") if "=" in p)

CSS = """
body{font-family:system-ui,sans-serif;background:#0b1320;color:#e6edf3;margin:0;padding:0 16px 40px}
.wrap{max-width:1100px;margin:0 auto}
h1{color:#4aa3ff;margin:24px 0 2px} .sub{color:#8b949e;margin:0 0 18px}
.card{background:#121c2c;border:1px solid #26354d;border-radius:10px;padding:16px 18px;margin-bottom:18px}
.chain{display:flex;gap:10px;flex-wrap:wrap;align-items:center;font-size:13px}
.hop{background:#0b1320;border:1px solid #26354d;border-radius:8px;padding:8px 10px}
.hop b{display:block;color:#e6edf3} .hop span{color:#8b949e}
.arrow{color:#4aa3ff}
input,select,button{font-size:14px;padding:8px 10px;border-radius:6px;border:1px solid #26354d;background:#0b1320;color:#e6edf3}
button{background:#1f6feb;border:0;cursor:pointer;font-weight:600}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:end}
.field{display:flex;flex-direction:column;gap:4px} .field label{font-size:12px;color:#8b949e}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid #26354d} th{color:#8b949e;font-weight:500}
.ok{color:#3fb950} .bad{color:#f85149} .msg{color:#8b949e;font-size:13px}
.foot{color:#6e7681;font-size:12px;margin-top:8px}
"""


def db_connect():
    import psycopg2  # lazy import so the app (and /healthz/local) still start without it
    return psycopg2.connect(host=DB_HOST, port=DB_PORT, dbname=DB_NAME, user=DB_USER,
                            password=DB_PASS, connect_timeout=3,
                            application_name="casemgmt@%s" % HOSTNAME)


def db_status():
    """(ok, db_node, err) - ok means the listener routed us to a writable primary."""
    try:
        c = db_connect()
        cur = c.cursor()
        cur.execute("SELECT host(inet_server_addr()), pg_is_in_recovery()")
        ip, in_recovery = cur.fetchone()
        c.close()
        node = DB_NODES.get(ip or "", ip or "?")
        return (not in_recovery), node, ("listener routed to a read-only standby" if in_recovery else "")
    except Exception as exc:  # noqa: BLE001
        return False, "", str(exc).strip()


def recent_cases(limit=15):
    c = db_connect()
    cur = c.cursor()
    cur.execute("""SELECT ref, customer, subject, status, app_node,
                          to_char(created_at, 'YYYY-MM-DD HH24:MI:SS')
                   FROM cases ORDER BY id DESC LIMIT %s""", (limit,))
    rows = cur.fetchall()
    cur.execute("SELECT count(*) FROM cases")
    total = cur.fetchone()[0]
    c.close()
    return rows, total


def create_case(customer, subject, src_ip):
    c = db_connect()
    cur = c.cursor()
    cur.execute("""INSERT INTO cases(ref, customer, subject, status, app_node, src_ip)
                   VALUES ('CM-' || to_char(now(), 'YYMMDD') || '-' || lpad(nextval('cases_ref_seq')::text, 5, '0'),
                           %s, %s, 'open', %s, %s)
                   RETURNING ref""", (customer, subject, NODE, src_ip))
    ref = cur.fetchone()[0]
    c.commit()
    c.close()
    return ref


def render(msg=""):
    ok, db_node, err = db_status()
    p = ['<!doctype html><html><head><meta charset="utf-8"><title>Case Management</title>',
         "<style>%s</style></head><body><div class='wrap'>" % CSS,
         "<h1>Case Management</h1><p class='sub'>Case management &middot; PRD &middot; Berlin</p>",
         "<div class='card'><div class='chain'>"
         "<div class='hop'><b>NetScaler VIP</b><span>CaseMgmt-VIPGB-40165-PRD</span></div><span class='arrow'>&rarr;</span>"
         "<div class='hop'><b>App server</b><span>%s</span></div><span class='arrow'>&rarr;</span>"
         "<div class='hop'><b>PostgreSQL listener</b><span>Postgre-CLGRP-40453-PRD</span></div><span class='arrow'>&rarr;</span>"
         "<div class='hop'><b>PostgreSQL primary</b><span class='%s'>%s</span></div>"
         "</div></div>" % (html.escape(NODE), "ok" if ok else "bad",
                           html.escape(db_node or "unavailable"))]
    if ok:
        rows, total = recent_cases()
        p.append("<div class='card'><form method='POST' action='/case'><div class='row'>"
                 "<div class='field'><label>Customer</label><input name='customer' required placeholder='Muster AG'/></div>"
                 "<div class='field'><label>Subject</label><input name='subject' required placeholder='Address change'/></div>"
                 "<button type='submit'>Create case</button></div></form>"
                 "<p class='msg'>%s</p></div>" % html.escape(msg or "New cases are written to the PostgreSQL primary via the listener."))
        p.append("<div class='card'><table><tr><th>Ref</th><th>Customer</th><th>Subject</th>"
                 "<th>Status</th><th>Created by</th><th>Created</th></tr>")
        for r in rows:
            p.append("<tr>%s</tr>" % "".join("<td>%s</td>" % html.escape(str(v)) for v in r))
        p.append("</table><p class='foot'>%d cases total</p></div>" % total)
    else:
        p.append("<div class='card'><b class='bad'>Database unavailable</b> &mdash; the listener "
                 "(Postgre-CLGRP-40453-PRD) has no writable primary. "
                 "<span class='msg'>%s</span></div>" % html.escape(err[:200]))
    p.append("<p class='foot'>Served by <b>%s</b> (%s) &middot; %s</p></div></body></html>"
             % (html.escape(NODE), html.escape(HOSTNAME), time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())))
    return "".join(p).encode(), ok, db_node


class Handler(BaseHTTPRequestHandler):
    server_version = "casemgmt-loas/1.0"

    def _src_ip(self):
        xff = self.headers.get("X-Forwarded-For", "")
        return xff.split(",")[0].strip() if xff else self.client_address[0]

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-App-Node", NODE)
        self.end_headers()
        self.wfile.write(body)
        return len(body)

    def _log(self, status, length, t0, extra=None):
        ev = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "src_ip": self._src_ip(),
            "client_ip": self.client_address[0],
            "method": self.command,
            "path": urlparse(self.path).path,
            "status": status,
            "bytes": length,
            "latency_ms": int((time.time() - t0) * 1000),
            "user_agent": self.headers.get("User-Agent", ""),
            "app_node": NODE,
            "host": HOSTNAME,
        }
        if extra:
            ev.update(extra)
        line = json.dumps(ev)
        try:
            with open(LOG, "a") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    def do_GET(self):
        t0 = time.time()
        path = urlparse(self.path).path
        if path == "/healthz/local":
            # Not logged: the VIP checks this every 2s per node, which would swamp
            # the access log and the Request Volume KPIs.
            self._send(200, b"ok", "text/plain")
            return
        if path == "/healthz":
            ok, db_node, err = db_status()
            code = 200 if ok else 503
            body = ("ok app=%s db=%s" % (NODE, db_node) if ok else "db_unavailable: %s" % err).encode()
            n = self._send(code, body, "text/plain")
            self._log(code, n, t0, {"action": "healthz", "db_ok": ok, "db_node": db_node})
            return
        body, ok, db_node = render()
        n = self._send(200, body)
        self._log(200, n, t0, {"action": "view_cases", "db_ok": ok, "db_node": db_node})

    def do_POST(self):
        t0 = time.time()
        length = int(self.headers.get("Content-Length", "0") or "0")
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace") if length else "")
        if urlparse(self.path).path != "/case":
            n = self._send(404, b"not found", "text/plain")
            self._log(404, n, t0, {"action": "post_other"})
            return
        customer = form.get("customer", [""])[0].strip()[:120]
        subject = form.get("subject", [""])[0].strip()[:200]
        if not customer or not subject:
            n = self._send(400, render("Customer and subject are required.")[0])
            self._log(400, n, t0, {"action": "create_case", "ok": False, "reason": "missing fields"})
            return
        try:
            ref = create_case(customer, subject, self._src_ip())
            n = self._send(200, render("Created %s." % ref)[0])
            self._log(200, n, t0, {"action": "create_case", "ok": True, "case_ref": ref})
        except Exception as exc:  # noqa: BLE001
            n = self._send(503, render("Create failed: %s" % exc)[0])
            self._log(503, n, t0, {"action": "create_case", "ok": False, "error": str(exc).strip()[:300]})

    def log_message(self, *args):
        return


if __name__ == "__main__":
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    print("casemgmt app %s listening on :%d, db via %s:%d/%s" % (NODE, PORT, DB_HOST, DB_PORT, DB_NAME), flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
