#!/usr/bin/env python3
# ===========================================================================
# seed_glass_table.py - generate (and optionally seed) FOUR native ITSI
# Glass Tables (GTv2 / Dashboard-Studio schema) for the dCloud lab:
#
#   1) dCloud - NOC Ops Wall      glass_tables/glass_table_noc.json
#   2) dCloud - Service Topology  glass_tables/glass_table_topology.json
#   3) dCloud - Business Services glass_tables/glass_table_exec.json
#   4) dCloud - Case Management Application glass_tables/glass_table_casemgmt.json
#
# All of them read the SAME host-keyed live signals the ITSI KPIs use
# (index=berlin_web sourcetype=port:probe ... / index=*_metrics
# sourcetype=linux:metrics ...), so they render correctly with no service
# _keys and survive every re-seed.
#
# ---------------------------------------------------------------------------
# TWO WAYS TO USE
#
#   A) IMPORT (recommended, proven path):
#        sudo -u splunk /opt/splunk/bin/splunk cmd python3 \
#          /opt/dcloud-splunk/itsi/seed_glass_table.py --write
#      then in ITSI: Dashboards/Glass Tables -> Create Glass Table ->
#      (Source / </>) -> paste the contents of the matching JSON file.
#      --write always runs; the files are the source of truth.
#
#   B) SEED via API (best-effort, reset-proof) - also POST them:
#        sudo -u splunk /opt/splunk/bin/splunk cmd python3 \
#          /opt/dcloud-splunk/itsi/seed_glass_table.py \
#          --user admin --password C1sco12345 --seed --verbose
#      Idempotent per title. The GTv2 API schema shifts between ITSI
#      versions; if a POST is rejected, --write still gave you the files to
#      import by hand (path A), which always works.
# ===========================================================================
import argparse
import base64
import json
import os
import ssl
import sys
from urllib import request, parse, error

APP_NS = "servicesNS/nobody/itsi"
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "glass_tables")

# --- palette --------------------------------------------------------------
GREEN, RED, AMBER = "#2E8B4F", "#B23B3B", "#C9821B"
DARK = "#0b0e13"          # canvas
PANEL = "#151d2c"         # tile / card
PANEL_2 = "#1b2536"
LINE = "#33445e"          # topology connectors
LIME = "#65a637"          # splunk chevron
CYAN = "#6bd1ff"
INK = "#e8edf5"
DIM = "#9fb0c6"

# color contexts (v is the numeric driver; higher=better for reachability)
REACH_BG = [{"to": 50, "value": RED}, {"from": 50, "value": GREEN}]      # 0 down -> red, 100 up -> green
CPU_BG = [{"to": 70, "value": GREEN}, {"from": 70, "to": 90, "value": AMBER}, {"from": 90, "value": RED}]

E = "earliest=-15m"

# --- device-type icons (emoji render fine in singlevalue/markdown) --------
IC = {"global": "\U0001F310", "site": "\U0001F4CD", "app": "\U0001F310",
      "db": "\U0001F5C4️", "hv": "\U0001F9F1", "srv": "\U0001F5A5️",
      "net": "\U0001F500", "splunk": "▸"}

# Wordmark URL shown on each table, rendered as a Markdown image (see mark_img).
# A styled <div> gets sanitized (style stripped) and a splunk.image viz is rejected
# by the glass_table endpoint (HTTP 500); ![](url) inside splunk.markdown works.
# raw.githubusercontent.com serves .svg as image/svg+xml with CORS *, so the SVG
# in itsi/glass_tables/assets/ loads directly. Override with GLASS_MARK_URL.
MARK_URL = os.environ.get(
    "GLASS_MARK_URL",
    "https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/itsi/glass_tables/assets/splunk_mark.svg")


# ---------------------------------------------------------------------------
# Shared data sources - the live signal behind every tile / node / card.
# ---------------------------------------------------------------------------
def _ds(query, name):
    return {"type": "ds.search",
            "options": {"query": query,
                        "queryParameters": {"earliest": "-15m", "latest": "now"}},
            "name": name}


def _reach_host(idx, host):
    return ("index=%s sourcetype=port:probe host=%s | stats count as c latest(open) as o "
            "| eval v=if(c>0 AND o=1,100,0), status=if(v>=50,\"UP\",\"DOWN\") | table status v"
            % (idx, host))


def _hb_host(idx, host):
    return ("index=%s sourcetype=linux:metrics host=%s | stats count as c "
            "| eval v=if(c>0,100,0), status=if(v>=50,\"UP\",\"DOWN\") | table status v"
            % (idx, host))


def _rollup(parts):
    # parts: list of (fieldname, subsearch producing that 0/1 field). ANDs them.
    cols = "".join(" \n| appendcols [ %s ]" % s for _, s in parts)
    ands = " AND ".join("%s=1" % f for f, _ in parts)
    return ("| makeresults%s \n| eval v=if(%s,100,0), status=if(v>=50,\"UP\",\"DOWN\") "
            "| table status v" % (cols, ands))


def _reach_flag(f, idx, host):
    return (f, "search index=%s sourcetype=port:probe host=%s %s | stats count as c latest(open) as o "
               "| eval %s=if(c>0 AND o=1,1,0) | fields %s" % (idx, host, E, f, f))


def _hb_flag(f, idx, host):
    return (f, "search index=%s sourcetype=linux:metrics host=%s %s | stats count as c "
               "| eval %s=if(c>0,1,0) | fields %s" % (idx, host, E, f, f))


def _cpu(idx, host):
    return ("index=%s sourcetype=linux:metrics host=%s | stats count as n latest(cpu_pct) as raw "
            "| eval v=coalesce(raw,0), status=round(v).\"%%\" | table status v" % (idx, host))


def data_sources():
    ds = {}
    # leaves
    ds["ds_web"] = _ds(_reach_host("berlin_web", "webapp-berlin"), "Web Service")
    ds["ds_db"] = _ds(_reach_host("berlin_web", "db-berlin"), "Database Service")
    ds["ds_proxmox"] = _ds(_reach_host("berlin_web", "proxmox-berlin"), "Proxmox Hypervisor")
    ds["ds_ubuntu_b"] = _ds(_hb_host("berlin_metrics", "ubuntu-berlin"), "Ubuntu Berlin")
    ds["ds_router_b"] = _ds(_reach_host("berlin_web", "cat8kv-berlin"), "Router Berlin")
    ds["ds_ubuntu_l"] = _ds(_hb_host("london_metrics", "ubuntu-london"), "Ubuntu London")
    ds["ds_router_l"] = _ds(_reach_host("london_web", "cat8kv-london"), "Router London")
    ds["ds_splunk"] = _ds("index=loc1_metrics sourcetype=linux:metrics | stats count as c "
                          "| eval v=if(c>0,100,0), status=if(v>=50,\"UP\",\"DOWN\") | table status v",
                          "Splunk Core")
    # cpu (for exec KPI rows)
    ds["ds_cpu_ub_b"] = _ds(_cpu("berlin_metrics", "ubuntu-berlin"), "Ubuntu Berlin CPU")
    ds["ds_cpu_ub_l"] = _ds(_cpu("london_metrics", "ubuntu-london"), "Ubuntu London CPU")
    # rollups
    ds["ds_dirapp"] = _ds(_rollup([_reach_flag("f0", "berlin_web", "webapp-berlin"),
                                   _reach_flag("f1", "berlin_web", "db-berlin")]), "Directory App")
    ds["ds_berlin_infra"] = _ds(_rollup([_reach_flag("f0", "berlin_web", "proxmox-berlin"),
                                         _hb_flag("f1", "berlin_metrics", "ubuntu-berlin"),
                                         _reach_flag("f2", "berlin_web", "cat8kv-berlin")]),
                                "Berlin Infrastructure")
    ds["ds_berlin"] = _ds(_rollup([_reach_flag("f0", "berlin_web", "webapp-berlin"),
                                   _reach_flag("f1", "berlin_web", "db-berlin"),
                                   _reach_flag("f2", "berlin_web", "proxmox-berlin"),
                                   _hb_flag("f3", "berlin_metrics", "ubuntu-berlin"),
                                   _reach_flag("f4", "berlin_web", "cat8kv-berlin")]), "Berlin")
    ds["ds_london"] = _ds(_rollup([_hb_flag("f0", "london_metrics", "ubuntu-london"),
                                   _reach_flag("f1", "london_web", "cat8kv-london")]), "London")
    ds["ds_loc1"] = _ds("index=loc1_metrics sourcetype=linux:metrics | stats count as c "
                        "| eval v=if(c>0,100,0), status=if(v>=50,\"UP\",\"DOWN\") | table status v",
                        "Location 1")
    ds["ds_global"] = _ds(_rollup([_reach_flag("f0", "berlin_web", "webapp-berlin"),
                                   _reach_flag("f1", "berlin_web", "db-berlin"),
                                   _reach_flag("f2", "berlin_web", "proxmox-berlin"),
                                   _hb_flag("f3", "berlin_metrics", "ubuntu-berlin"),
                                   _hb_flag("f4", "london_metrics", "ubuntu-london")]),
                          "Global IT Operations")
    return ds


# ---------------------------------------------------------------------------
# viz helpers
# ---------------------------------------------------------------------------
def sv(under, ds_id, ctx_vals, series="status", font=40, ctx="bg", unit=None):
    o = {"majorValue": "> primary | seriesByName('%s')" % series,
         "backgroundColor": "> primary | seriesByName('v') | lastPoint() | rangeValue(%s)" % ctx,
         "majorColor": "#ffffff", "majorFontSize": font, "sparklineDisplay": "off",
         "numberPrecision": 0, "underLabel": under, "unitPosition": "after"}
    if unit:
        o["unit"] = unit
    return {"type": "splunk.singlevalue", "options": o,
            "context": {ctx: ctx_vals}, "dataSources": {"primary": ds_id}, "title": under}


def md(text):
    return {"type": "splunk.markdown", "options": {"markdown": text}}


def mark_img(src):
    # Wordmark as a Markdown image inside a splunk.markdown viz. The ITSI
    # glass_table endpoint rejects a splunk.image viz (HTTP 500), but the
    # markdown viz round-trips fine and renders ![](url) as an <img>.
    return md("![splunk](%s)" % src)


def rect(fill=PANEL, opacity=1.0, stroke=None, sw=0, rounding=0):
    o = {"fillColor": fill, "fillOpacity": opacity,
         "strokeColor": stroke or fill, "strokeWidth": sw}
    if rounding:
        o["rounding"] = rounding
    return {"type": "splunk.rectangle", "options": o}


def pos(item, x, y, w, h):
    return {"item": item, "type": "block", "position": {"x": x, "y": y, "w": w, "h": h}}


INPUTS = {
    "input_global_trp": {"options": {"defaultValue": "-60m@m, now", "token": "global_time"},
                         "type": "input.timerange", "title": "Global Time Range"},
    "input_global_refresh_rate": {
        "options": {"items": [{"value": "60s", "label": "1 Minute"},
                              {"value": "300s", "label": "5 Minutes"},
                              {"value": "1800s", "label": "30 Minutes"}],
                    "defaultValue": "60s", "token": "global_refresh_rate"},
        "type": "input.dropdown", "title": "Global Refresh Rate"},
}

DEFAULTS = {"dataSources": {"global": {"options": {
    "queryParameters": {"earliest": "$global_time.earliest$", "latest": "$global_time.latest$"},
    "refreshType": "delay", "refresh": "$global_refresh_rate$"}}}}


def wrap(title, description, width, height, structure, viz, ds, label="View"):
    return {
        "title": title, "description": description, "defaults": DEFAULTS,
        "layout": {
            "options": {"showTitleAndDescription": True},
            "globalInputs": ["input_global_trp", "input_global_refresh_rate"],
            "tabs": {"items": [{"layoutId": "layout_1", "label": label}]},
            "layoutDefinitions": {"layout_1": {"type": "absolute",
                                               "options": {"width": width, "height": height},
                                               "structure": structure}},
        },
        "dataSources": ds, "visualizations": viz, "inputs": INPUTS,
    }


# ===========================================================================
# STYLE 1 - NOC OPS WALL
# ===========================================================================
def build_noc():
    ds = data_sources()
    viz, st = {}, []
    W, H = 1920, 1000

    viz["bg_canvas"] = rect(DARK, 1.0)
    st.append(pos("bg_canvas", 0, 0, W, H))

    viz["hdr"] = md("<div style='font:800 26px Inter,sans-serif;color:%s'>GLOBAL IT OPERATIONS</div>"
                    "<div style='font:600 13px monospace;color:%s;letter-spacing:.14em'>SERVICE HEALTH WALL &middot; refresh 60s</div>" % (INK, DIM))
    st.append(pos("hdr", 60, 40, 900, 90))
    viz["mark"] = mark_img(MARK_URL)
    st.append(pos("mark", 1420, 55, 440, 60))

    # hero global score
    viz["viz_global"] = sv("GLOBAL SERVICE HEALTH", "ds_global", REACH_BG, font=56)
    st.append(pos("viz_global", 640, 150, 640, 150))

    # zones + tiles
    zones = [
        ("Berlin", "BERLIN — Location 3", "#12303a", "#1f6f8b", 60, 340, 900, 600,
         [("Directory App", "ds_dirapp", IC["app"], REACH_BG),
          ("Web Service", "ds_web", IC["app"], REACH_BG),
          ("Database Service", "ds_db", IC["db"], REACH_BG),
          ("Proxmox Hypervisor", "ds_proxmox", IC["hv"], REACH_BG),
          ("Ubuntu Berlin", "ds_ubuntu_b", IC["srv"], REACH_BG),
          ("Router Berlin", "ds_router_b", IC["net"], REACH_BG)], 2),
        ("London", "LONDON — Location 2", "#0e2f33", "#1f8b7a", 1000, 340, 430, 600,
         [("Ubuntu London", "ds_ubuntu_l", IC["srv"], REACH_BG),
          ("Router London", "ds_router_l", IC["net"], REACH_BG)], 1),
        ("Loc1", "LOCATION 1 — Core", "#2a2438", "#7a5cff", 1470, 340, 390, 600,
         [("Splunk Core", "ds_splunk", IC["splunk"], REACH_BG)], 1),
    ]
    for zid, zlabel, zfill, zstroke, zx, zy, zw, zh, tiles, cols in zones:
        viz["zone_%s" % zid] = rect(zfill, 0.35, zstroke, 2, 14)
        st.append(pos("zone_%s" % zid, zx, zy, zw, zh))
        viz["lbl_%s" % zid] = md("<div style='font:700 15px monospace;color:%s;letter-spacing:.12em'>%s</div>" % (DIM, zlabel))
        st.append(pos("lbl_%s" % zid, zx + 20, zy + 14, zw - 40, 30))
        pad, gap, ty0 = 24, 20, zy + 60
        tw = (zw - 2 * pad - (cols - 1) * gap) // cols
        thh = 150
        for i, (name, dsid, icon, ctx) in enumerate(tiles):
            r, c = divmod(i, cols)
            tx = zx + pad + c * (tw + gap)
            ty = ty0 + r * (thh + gap)
            vid = "viz_noc_%s" % dsid
            viz[vid] = sv("%s %s" % (icon, name), dsid, ctx, font=34)
            st.append(pos(vid, tx, ty, tw, thh))

    return wrap("dCloud - NOC Ops Wall",
                "Live NOC wall - green = reachable, red = down. Same signals as the ITSI service tree.",
                W, H, st, viz, ds, label="Ops Wall")


# ===========================================================================
# STYLE 2 - NETWORK TOPOLOGY (draw.io style)
# ===========================================================================
def _connect(viz, st, cid, p, c, midy):
    """Orthogonal L-connector from parent-bottom-center p=(cx,by) to
    child-top-center c=(cx,ty), routed through horizontal band midy."""
    pcx, pby = p
    ccx, cty = c
    segs = [(pcx - 1, pby, 3, midy - pby),
            (min(pcx, ccx) - 1, midy - 1, abs(ccx - pcx) + 3, 3),
            (ccx - 1, midy, 3, cty - midy)]
    for i, (x, y, w, h) in enumerate(segs):
        if w <= 0 or h <= 0:
            continue
        vid = "%s_%d" % (cid, i)
        viz[vid] = rect(LINE, 1.0, LINE, 0)
        st.append(pos(vid, x, y, w, h))


def _node(viz, st, nid, label, dsid, ctx, x, y, w, h, font=22):
    viz[nid] = sv(label, dsid, ctx, font=font)
    st.append(pos(nid, x, y, w, h))


def build_topology():
    ds = data_sources()
    viz, st = {}, []
    W, H = 1920, 820

    # dark canvas + a couple of faint band rects for depth (image-free, reset-proof)
    viz["bg_canvas"] = rect("#0a0e16", 1.0)
    st.append(pos("bg_canvas", 0, 0, W, H))
    # tier bands (very subtle) to read as a layered diagram
    for i, (by, bh) in enumerate([(230, 110), (460, 110)]):
        vid = "band_%d" % i
        viz[vid] = rect("#10192a", 0.45, "#10192a", 0)
        st.append(pos(vid, 0, by, W, bh))

    # node geometry: id, label(with icon), ds, ctx, cx, y, w, h
    NW, NH = 210, 84
    def N(cx, y, w=NW, h=NH):
        return dict(cx=cx, y=y, w=w, h=h)

    nodes = {
        "global":  ("%s Global IT Ops" % IC["global"], "ds_global", REACH_BG, N(960, 40, 300, 92)),
        "berlin":  ("%s Berlin" % IC["site"], "ds_berlin", REACH_BG, N(467, 240, 260)),
        "london":  ("%s London" % IC["site"], "ds_london", REACH_BG, N(1100, 240, 240)),
        "loc1":    ("%s Location 1" % IC["site"], "ds_loc1", REACH_BG, N(1590, 240, 260)),
        "dirapp":  ("%s Directory App" % IC["app"], "ds_dirapp", REACH_BG, N(165, 470, 180)),
        "proxmox": ("%s Proxmox" % IC["hv"], "ds_proxmox", REACH_BG, N(380, 470, 175)),
        "ubuntu_b":("%s Ubuntu Berlin" % IC["srv"], "ds_ubuntu_b", REACH_BG, N(575, 470, 185)),
        "router_b":("%s Router Berlin" % IC["net"], "ds_router_b", REACH_BG, N(770, 470, 175)),
        "web":     ("%s Web" % IC["app"], "ds_web", REACH_BG, N(80, 660, 150, 76)),
        "db":      ("%s Database" % IC["db"], "ds_db", REACH_BG, N(250, 660, 150, 76)),
        "ubuntu_l":("%s Ubuntu London" % IC["srv"], "ds_ubuntu_l", REACH_BG, N(1000, 470, 180)),
        "router_l":("%s Router London" % IC["net"], "ds_router_l", REACH_BG, N(1200, 470, 180)),
        "splunk":  ("%s Splunk Core" % IC["splunk"], "ds_splunk", REACH_BG, N(1590, 470, 220)),
    }
    edges = [  # (parent, child, midy)
        ("global", "berlin", 190), ("global", "london", 190), ("global", "loc1", 190),
        ("berlin", "dirapp", 420), ("berlin", "proxmox", 420),
        ("berlin", "ubuntu_b", 420), ("berlin", "router_b", 420),
        ("dirapp", "web", 620), ("dirapp", "db", 620),
        ("london", "ubuntu_l", 420), ("london", "router_l", 420),
        ("loc1", "splunk", 420),
    ]

    def geom(k):
        g = nodes[k][3]
        return g["cx"], g["y"], g["w"], g["h"]

    # connectors first (drawn under nodes)
    for i, (pk, ck, midy) in enumerate(edges):
        pcx, py, pw, ph = geom(pk)
        ccx, cy, cw, ch = geom(ck)
        _connect(viz, st, "conn_%d" % i, (pcx, py + ph), (ccx, cy), midy)

    # nodes on top
    for k, (label, dsid, ctx, g) in nodes.items():
        font = 26 if k == "global" else (20 if g["w"] < 170 else 22)
        _node(viz, st, "viz_%s" % k, label, dsid, ctx,
              g["cx"] - g["w"] // 2, g["y"], g["w"], g["h"], font=font)

    # splunk watermark (image, not markdown - see MARK_URL note)
    viz["mark"] = mark_img(MARK_URL)
    st.append(pos("mark", 40, 760, 300, 40))

    return wrap("dCloud - Service Topology",
                "Service dependency map - node color is live reachability; edges show blast radius.",
                W, H, st, viz, ds, label="Topology")


# ===========================================================================
# STYLE 3 - EXECUTIVE / BUSINESS SERVICE CARDS
# ===========================================================================
def build_exec():
    ds = data_sources()
    viz, st = {}, []
    W, H = 1920, 900

    viz["bg_canvas"] = rect("#0e1420", 1.0)
    st.append(pos("bg_canvas", 0, 0, W, H))

    viz["hdr"] = md("<div style='font:800 24px Inter,sans-serif;color:%s'>Business Service Overview</div>"
                    "<div style='font:500 14px Inter,sans-serif;color:%s;margin-top:6px'>Berlin &middot; London &middot; Location 1 &mdash; live KPI rollup</div>" % (INK, DIM))
    st.append(pos("hdr", 60, 44, 1000, 100))
    viz["mark"] = mark_img(MARK_URL)
    st.append(pos("mark", 1420, 55, 440, 60))

    # global health hero (ring-like rounded tile)
    viz["hero_ring"] = rect(PANEL_2, 1.0, "#2ec26a", 3, 999)
    st.append(pos("hero_ring", 1600, 130, 240, 150))
    viz["viz_hero"] = sv("GLOBAL HEALTH", "ds_global", REACH_BG, font=52)
    st.append(pos("viz_hero", 1610, 140, 220, 130))

    # cards: (title, icon, sublabel, status_ds, [ (kpi_label, ds, ctx) ... ])
    cards = [
        ("Directory App", IC["app"], "Berlin · customer-facing", "ds_dirapp",
         [("Web reachability", "ds_web", REACH_BG),
          ("Database reachability", "ds_db", REACH_BG)]),
        ("Berlin Infrastructure", IC["hv"], "Location 3", "ds_berlin_infra",
         [("Proxmox", "ds_proxmox", REACH_BG),
          ("Ubuntu Berlin", "ds_ubuntu_b", REACH_BG),
          ("CPU load", "ds_cpu_ub_b", CPU_BG)]),
        ("London Infrastructure", IC["srv"], "Location 2", "ds_london",
         [("Ubuntu London", "ds_ubuntu_l", REACH_BG),
          ("Router London", "ds_router_l", REACH_BG),
          ("CPU load", "ds_cpu_ub_l", CPU_BG)]),
        ("Splunk Core", IC["splunk"], "Location 1", "ds_loc1",
         [("Reachability", "ds_splunk", REACH_BG)]),
    ]

    n = len(cards)
    margin, gap = 60, 30
    cw = (W - 2 * margin - (n - 1) * gap) // n
    cy, chh = 320, 500
    for i, (title, icon, sub, sds, kpis) in enumerate(cards):
        cx = margin + i * (cw + gap)
        cid = "card_%d" % i
        viz[cid] = rect(PANEL, 1.0, LINE, 1, 16)
        st.append(pos(cid, cx, cy, cw, chh))
        # header (icon + title + sub)
        viz["%s_h" % cid] = md(
            "<div style='font:800 26px Inter,sans-serif;color:%s'>%s</div>"
            "<div style='font:700 17px Inter,sans-serif;color:%s;margin-top:6px'>%s</div>"
            "<div style='font:500 12px monospace;color:%s;margin-top:2px'>%s</div>"
            % (INK, icon, INK, title, DIM, sub))
        st.append(pos("%s_h" % cid, cx + 22, cy + 20, cw - 44, 110))
        # status badge (big)
        viz["%s_badge" % cid] = sv("STATUS", sds, REACH_BG, font=30)
        st.append(pos("%s_badge" % cid, cx + 22, cy + 140, cw - 44, 110))
        # kpi rows
        ky = cy + 270
        kh = 66
        for j, (klabel, kds, kctx) in enumerate(kpis):
            vid = "%s_kpi_%d" % (cid, j)
            viz[vid] = sv(klabel, kds, kctx, font=22)
            st.append(pos(vid, cx + 22, ky + j * (kh + 8), cw - 44, kh))

    return wrap("dCloud - Business Services",
                "Executive view - branded service cards with live KPI breakdown per business service.",
                W, H, st, viz, ds, label="Services")


# ===========================================================================
# STYLE 4 - Case Management APPLICATION (front-to-back architecture view)
# ===========================================================================
# Same signals as the Case Management ITSI services (itsi/seed_itsi_demo.py). Node tiles
# key on the port probe the Splunk server runs, because a stopped container
# sends nothing - its own metrics would just go stale, not turn red.
MY_VIP = ("kpsg-nnv-40165", "CaseMgmt-VIPGB-40165-PRD", "198.18.3.60")
MY_APPS = [("kpsg-nnv-40401", "CaseMgmt-LOAS-40401-PRD", "198.18.3.61"),
           ("kpsg-nnv-40402", "CaseMgmt-LOAS-40402-PRD", "198.18.3.62"),
           ("kpsg-nnv-40403", "CaseMgmt-LOAS-40403-PRD", "198.18.3.63"),
           ("kpsg-nnv-40404", "CaseMgmt-LOAS-40404-PRD", "198.18.3.64")]
MY_LISTENER = ("kpsg-sdv-40453", "Postgre-CLGRP-40453-PRD", "198.18.3.65")
MY_DBS = [("kpsg-nnv-40451", "Postgre-PGSSQL-40451-PRD", "198.18.3.66"),
          ("kpsg-nnv-40452", "Postgre-PGSSQL-40452-PRD", "198.18.3.67")]
# status text colors for the Case Management table (status is colored text / borders on dark cards)
S_GREEN, S_AMBER, S_RED, S_TEAL = "#3ddc97", "#ffb547", "#ff5d6c", "#4cc9f0"
M_BG, M_CARD, M_ZONE, M_EDGE, M_LINK = "#060a13", "#0e1626", "#0b1220", "#1c2840", "#2c3d5c"
M_SUB = "#7f93b2"
NEUTRAL_C = [{"from": -1e12, "value": "#9db8ff"}]
# 0 = all down (red), partial = degraded (amber), 100 = all up (green)
HA_C = [{"to": 1, "value": S_RED}, {"from": 1, "to": 100, "value": S_AMBER}, {"from": 100, "value": S_GREEN}]
UP_C = [{"to": 50, "value": S_RED}, {"from": 50, "value": S_GREEN}]
# down 0, stale primary / unknown 50, standby 80, primary 100
DB_C = [{"to": 30, "value": S_RED}, {"from": 30, "to": 70, "value": S_AMBER},
        {"from": 70, "to": 100, "value": S_TEAL}, {"from": 100, "value": S_GREEN}]
LAT_C = [{"to": 500, "value": S_GREEN}, {"from": 500, "to": 1500, "value": S_AMBER}, {"from": 1500, "value": S_RED}]
ERR_C = [{"to": 5, "value": S_GREEN}, {"from": 5, "to": 20, "value": S_AMBER}, {"from": 20, "value": S_RED}]
LAG_C = [{"to": 16, "value": S_GREEN}, {"from": 16, "to": 64, "value": S_AMBER}, {"from": 64, "value": S_RED}]


def _probe_stats(host):
    return ("index=berlin_web sourcetype=port:probe host=%s | stats count as c latest(open) as o" % host)


def casemgmt_data_sources():
    ds = {}
    ds["ds_m_e2e"] = _ds(
        "index=berlin_web sourcetype=casemgmt:probe | where _time >= relative_time(now(), \"-2m\") "
        "| stats count as c latest(reachable) as r | eval v=if(c>0 AND r=1,100,0), "
        "status=if(v>=50,\"UP\",\"DOWN\") | table status v", "Case Management end-to-end")
    ds["ds_m_lat"] = _ds(
        "index=berlin_web sourcetype=casemgmt:probe reachable=1 | stats count as n avg(latency_ms) as raw "
        "| eval v=round(coalesce(raw,0)), status=v | table status v", "End-to-end latency")
    ds["ds_m_req"] = _ds(
        "index=berlin_web sourcetype=haproxy:http host=%s | stats count as v | eval status=v | table status v"
        % MY_VIP[0], "VIP requests")
    ds["ds_m_err"] = _ds(
        "index=berlin_web sourcetype=haproxy:http host=%s | stats count as n count(eval(status>=500)) as e "
        "| eval v=if(n>0, round(100*e/n,1), 0), status=v | table status v" % MY_VIP[0], "VIP 5xx rate")
    ds["ds_m_writes"] = _ds(
        "index=berlin_web sourcetype=casemgmt:access action=create_case | stats count as n "
        "count(eval(ok!=\"true\")) as f | eval v=if(n>0, round(100*f/n,1), 0), status=v | table status v",
        "Case writes failing")
    ds["ds_m_lag"] = _ds(
        "index=berlin_db sourcetype=postgres:metrics role=primary | stats count as n latest(repl_lag_bytes) as b "
        "| eval v=round(coalesce(b,0)/1048576,2), status=v | table status v", "Replication lag")

    vh = MY_VIP[0]
    ds["ds_m_vip"] = _ds(
        _probe_stats(vh) +
        " | appendcols [ search index=berlin_web sourcetype=haproxy:stats host=%s proxy=casemgmt_app "
        "server!=BACKEND earliest=-2m | stats latest(status) as st by server "
        "| stats count(eval(match(st,\"^UP\"))) as up ]"
        " | eval up=coalesce(up,0), v=case(c=0 OR o!=1, 0, up=%d, 100, true(), 50), "
        "status=if(v=0, \"DOWN\", \"UP · \".up.\"/%d backends\") | table status v"
        % (vh, len(MY_APPS), len(MY_APPS)), "VIP")
    for i, (h, _, _) in enumerate(MY_APPS):
        ds["ds_m_app%d" % i] = _ds(
            _probe_stats(h) + " | eval v=if(c>0 AND o=1,100,0), status=if(v>=50,\"UP\",\"DOWN\") "
            "| table status v", h)
        ds["ds_m_app%d_req" % i] = _ds(
            "index=berlin_web sourcetype=casemgmt:access host=%s earliest=-5m | stats count as v "
            "| eval status=v | table status v" % h, "%s requests" % h)
    hosts = ",".join(h for h, _, _ in MY_APPS)
    ds["ds_m_pool"] = _ds(
        "index=berlin_web sourcetype=port:probe host IN (%s) | stats latest(open) as o by host "
        "| stats count as k sum(o) as n | fillnull value=0 n | eval v=round(100*n/%d), "
        "status=n.\"/%d NODES UP\" | table status v" % (hosts, len(MY_APPS), len(MY_APPS)),
        "App Server Pool")

    lh = MY_LISTENER[0]
    ds["ds_m_listener"] = _ds(
        _probe_stats(lh) +
        " | appendcols [ search index=berlin_db sourcetype=haproxy:stats host=%s proxy=pg_primary "
        "server!=BACKEND earliest=-2m | stats latest(status) as st by server | where match(st,\"^UP\") "
        "| stats values(server) as to | eval to=mvjoin(to,\", \") ]"
        " | eval v=case(c=0 OR o!=1, 0, isnull(to), 50, true(), 100), "
        "status=case(v=0, \"DOWN\", v=50, \"UP · no primary\", true(), \"UP → \".to) | table status v" % lh,
        "Listener")
    for i, (h, _, _) in enumerate(MY_DBS):
        ds["ds_m_db%d" % i] = _ds(
            _probe_stats(h) +
            " | appendcols [ search index=berlin_db sourcetype=postgres:metrics host=%s earliest=-2m "
            "| stats latest(role) as r ]"
            " | eval r=if(c>0 AND o=1, coalesce(r,\"no_data\"), \"down\"), "
            "v=case(r=\"primary\",100, r=\"standby\",80, r=\"stale_primary\" OR r=\"no_data\",50, true(),0), "
            "status=upper(replace(r,\"_\",\" \")) | table status v" % h, h)
        ds["ds_m_db%d_conn" % i] = _ds(
            "index=berlin_db sourcetype=postgres:metrics host=%s earliest=-2m | stats count as n latest(connections) as v "
            "| eval v=coalesce(v,0), status=v | table status v" % h, "%s connections" % h)
    dbh = ",".join(h for h, _, _ in MY_DBS)
    ds["ds_m_cluster"] = _ds(
        "index=berlin_db sourcetype=postgres:metrics host IN (%s) earliest=-2m | stats latest(role) as r by host "
        "| stats count(eval(r=\"primary\")) as p count(eval(r=\"standby\")) as s "
        "| fillnull value=0 p s | eval v=case(p=0, 0, s=0, 50, true(), 100), "
        "status=case(p=0, \"NO PRIMARY\", s=0, \"NO STANDBY\", true(), \"PRIMARY + STANDBY\") "
        "| table status v" % dbh, "PostgreSQL Cluster")
    ds["ds_m_proxmox"] = _ds(_reach_host("berlin_web", "proxmox-berlin"), "Proxmox Hypervisor")
    return ds


# Colors must reduce the column to one value (lastPoint) before rangeValue,
# otherwise Dashboard Studio falls back to the default color.
_DYN = "> primary | seriesByName('v') | lastPoint() | rangeValue(c)"


def dyn_rect(dsid, ctx, fill=None, stroke=None, sw=0, opacity=1.0, rounding=0):
    """Rectangle whose fill and/or stroke follows the status of data source dsid.
    Pass fill/stroke="dyn" for the data-driven color, a hex for a static one."""
    o = {"fillOpacity": opacity, "strokeWidth": sw}
    o["fillColor"] = _DYN if fill == "dyn" else (fill or M_CARD)
    o["strokeColor"] = _DYN if stroke == "dyn" else (stroke or o["fillColor"])
    if rounding:
        o["rounding"] = rounding
    return {"type": "splunk.rectangle", "options": o,
            "context": {"c": ctx}, "dataSources": {"primary": dsid}}


def text(t, color=DIM, size="small"):
    return {"type": "splunk.markdown", "options": {"markdown": t, "fontColor": color, "fontSize": size}}


def sv_text(dsid, ctx, font, unit=None):
    """Value only, no fill, no title or under-label (they collide in small cards):
    the status drives the text color; card() draws the labels as markdown."""
    o = {"majorValue": "> primary | seriesByName('status') | lastPoint()",
         "majorColor": _DYN, "backgroundColor": "transparent",
         "majorFontSize": font, "sparklineDisplay": "off", "trendDisplay": "off",
         "numberPrecision": 0, "unitPosition": "after"}
    if unit:
        o["unit"] = unit
    return {"type": "splunk.singlevalue", "options": o,
            "context": {"c": ctx}, "dataSources": {"primary": dsid}}


def card(viz, st, cid, box, dsid, ctx, kicker, sub, font, unit=None, side=None):
    """Glass card: soft status glow, status-colored border + accent bar, a kicker
    line, a static sub-line and the live value below them.
    side=(label, dsid, ctx) adds a right-hand column with its own value."""
    x, y, w, h = box
    viz[cid + "_glow"] = dyn_rect(dsid, ctx, fill="dyn", opacity=0.12, rounding=24)
    st.append(pos(cid + "_glow", x - 8, y - 8, w + 16, h + 16))
    viz[cid + "_base"] = dyn_rect(dsid, ctx, fill=M_CARD, stroke="dyn", sw=2, rounding=16)
    st.append(pos(cid + "_base", x, y, w, h))
    viz[cid + "_bar"] = dyn_rect(dsid, ctx, fill="dyn", rounding=2)
    st.append(pos(cid + "_bar", x + 10, y + 16, 4, h - 32))
    main_w = w - 40 if not side else w - 156
    viz[cid + "_k"] = text(kicker, INK, "small")
    st.append(pos(cid + "_k", x + 24, y + 8, main_w, 24))
    viz[cid + "_s"] = text(sub, M_SUB, "extraSmall")
    st.append(pos(cid + "_s", x + 24, y + 30, main_w, 22))
    viz[cid] = sv_text(dsid, ctx, font, unit=unit)
    st.append(pos(cid, x + 20, y + 52, main_w, h - 58))
    if side:
        slabel, sds, sctx = side
        viz[cid + "_div"] = rect(M_EDGE, 1.0)
        st.append(pos(cid + "_div", x + w - 126, y + 16, 1, h - 32))
        viz[cid + "_sl"] = text(slabel, M_SUB, "extraSmall")
        st.append(pos(cid + "_sl", x + w - 114, y + 8, 104, 22))
        viz[cid + "_side"] = sv_text(sds, sctx, 26)
        st.append(pos(cid + "_side", x + w - 120, y + 34, 108, h - 40))


def _hconnect(viz, st, cid, p, c, midx, color=M_LINK):
    """Orthogonal 2px connector from parent right-middle p=(rx,cy) to child
    left-middle c=(lx,cy), routed through vertical band midx."""
    px, py = p
    cx, cy = c
    segs = [(px, py - 1, midx - px, 2),
            (midx - 1, min(py, cy) - 1, 2, abs(cy - py) + 2),
            (midx, cy - 1, cx - midx, 2)]
    for i, (x, y, w, h) in enumerate(segs):
        if w <= 0 or h <= 0:
            continue
        vid = "%s_%d" % (cid, i)
        viz[vid] = rect(color, 1.0, color, 0)
        st.append(pos(vid, x, y, w, h))


def _chip(viz, st, cid, label, x, y, w=86):
    viz[cid + "_bg"] = rect(M_BG, 1.0, M_LINK, 1, 10)
    st.append(pos(cid + "_bg", x, y, w, 24))
    viz[cid] = text(label, S_TEAL, "extraSmall")
    st.append(pos(cid, x + 10, y + 2, w - 14, 22))


def build_casemgmt():
    ds = casemgmt_data_sources()
    viz, st = {}, []
    W, H = 1920, 1080

    viz["bg_canvas"] = rect(M_BG, 1.0)
    st.append(pos("bg_canvas", 0, 0, W, H))
    # faint blueprint grid
    for i, gx in enumerate(range(60, W, 60)):
        viz["grid_v%d" % i] = rect("#5b7bb0", 0.04)
        st.append(pos("grid_v%d" % i, gx, 0, 1, H))
    for i, gy in enumerate(range(60, H, 60)):
        viz["grid_h%d" % i] = rect("#5b7bb0", 0.04)
        st.append(pos("grid_h%d" % i, 0, gy, W, 1))
    # tri-color top rule
    for i, (c, x0, x1) in enumerate([(LIME, 0, 640), (S_TEAL, 640, 1280), ("#8b6cff", 1280, W)]):
        viz["rule_%d" % i] = rect(c, 1.0)
        st.append(pos("rule_%d" % i, x0, 0, x1 - x0, 4))

    viz["hdr_k"] = text("BERLIN  ·  BUSINESS SERVICE  ·  LIVE", S_TEAL, "small")
    st.append(pos("hdr_k", 64, 30, 700, 26))
    viz["hdr_t"] = text("# Case Management Application Health", INK, "extraLarge")
    st.append(pos("hdr_t", 64, 54, 1000, 64))
    viz["hdr_s"] = text("NetScaler VIP  →  4 application servers  →  PostgreSQL listener  →  primary + streaming standby",
                        DIM, "default")
    st.append(pos("hdr_s", 64, 118, 1200, 30))
    viz["mark"] = mark_img(MARK_URL)
    st.append(pos("mark", 1500, 40, 360, 80))

    # KPI strip
    card(viz, st, "m_e2e", (64, 172, 400, 124), "ds_m_e2e", UP_C, "END-TO-END  ·  /healthz via VIP",
         "VIP → app → listener → writable primary", 44)
    strip = [("LATENCY", "ds_m_lat", LAT_C, "ms", "avg end-to-end"),
             ("REQUESTS", "ds_m_req", NEUTRAL_C, None, "through the VIP"),
             ("5XX RATE", "ds_m_err", ERR_C, "%", "VIP responses"),
             ("FAILED WRITES", "ds_m_writes", ERR_C, "%", "case creates"),
             ("REPLICATION LAG", "ds_m_lag", LAG_C, "MB", "primary → standby")]
    kx, kw, kgap = 492, 256, 18
    for i, (k, dsid, ctx, unit, under) in enumerate(strip):
        card(viz, st, "m_kpi%d" % i, (kx + i * (kw + kgap), 172, kw, 124), dsid, ctx, k, under, 36, unit=unit)

    # tier zones; the zone border follows the tier's own health
    viz["zone_pool"] = dyn_rect("ds_m_pool", HA_C, fill=M_ZONE, stroke="dyn", sw=1, opacity=0.85, rounding=22)
    st.append(pos("zone_pool", 500, 340, 440, 600))
    viz["zone_pool_k"] = text("APPLIKATIONS-SERVER", DIM)
    st.append(pos("zone_pool_k", 522, 352, 200, 26))
    viz["viz_m_pool"] = sv_text("ds_m_pool", HA_C, 20)
    st.append(pos("viz_m_pool", 740, 346, 190, 50))

    viz["zone_cluster"] = dyn_rect("ds_m_cluster", HA_C, fill=M_ZONE, stroke="dyn", sw=1, opacity=0.85, rounding=22)
    st.append(pos("zone_cluster", 1440, 340, 416, 600))
    viz["zone_cluster_k"] = text("POSTGRESQL DATENBANK", DIM)
    st.append(pos("zone_cluster_k", 1462, 352, 200, 26))
    viz["viz_m_cluster"] = sv_text("ds_m_cluster", HA_C, 16)
    st.append(pos("viz_m_cluster", 1660, 346, 186, 50))

    vip_box = (64, 560, 330, 150)
    lst_box = (1030, 560, 330, 150)
    app_y = [410 + i * 128 for i in range(len(MY_APPS))]
    db_y = [420, 720]
    mid = 635

    # connectors + port chips (drawn under the cards)
    for i, y in enumerate(app_y):
        _hconnect(viz, st, "c_vip_app%d" % i, (vip_box[0] + vip_box[2], mid), (520, y + 55), 457)
    _hconnect(viz, st, "c_pool_lst", (940, mid), (lst_box[0], mid), 985)
    for i, y in enumerate(db_y):
        _hconnect(viz, st, "c_lst_db%d" % i, (lst_box[0] + lst_box[2], mid), (1460, y + 90), 1410)
    _chip(viz, st, "chip_80", "users :80", 120, 520, 96)
    _chip(viz, st, "chip_8080", ":8080", 410, 600, 70)
    _chip(viz, st, "chip_5432", ":5432", 950, 600, 70)
    _chip(viz, st, "chip_prim", "→ primary", 1364, 600, 92)
    # WAL streaming link between the two DB nodes
    viz["wal_link"] = rect(S_TEAL, 0.5)
    st.append(pos("wal_link", 1647, db_y[0] + 180, 2, db_y[1] - db_y[0] - 180))
    _chip(viz, st, "chip_wal", "WAL streaming", 1660, db_y[0] + 228, 126)

    vh, vci, vip = MY_VIP
    card(viz, st, "m_vip", vip_box, "ds_m_vip", HA_C, "NETSCALER VIP  ·  HAProxy", "%s · %s" % (vci, vip), 28)
    for i, ((h, ci, ip), y) in enumerate(zip(MY_APPS, app_y)):
        card(viz, st, "m_app%d" % i, (520, y, 400, 110), "ds_m_app%d" % i, UP_C,
             "APP SERVER %d  ·  %s" % (i + 1, ip), ci, 30,
             side=("req · 5m", "ds_m_app%d_req" % i, NEUTRAL_C))
    lh, lci, lip = MY_LISTENER
    card(viz, st, "m_listener", lst_box, "ds_m_listener", HA_C, "POSTGRESQL LISTENER  ·  HAProxy",
         "%s · %s" % (lci, lip), 22)
    for i, ((h, ci, ip), y) in enumerate(zip(MY_DBS, db_y)):
        card(viz, st, "m_db%d" % i, (1460, y, 376, 180), "ds_m_db%d" % i, DB_C,
             "DB NODE %d  ·  %s" % (i + 1, ip), ci, 34,
             side=("connections", "ds_m_db%d_conn" % i, NEUTRAL_C))

    # footer: hypervisor + legend
    card(viz, st, "m_proxmox", (64, 962, 460, 100), "ds_m_proxmox", UP_C,
         "HYPERVISOR  ·  ALL 8 LXCs", "proxmox-berlin · 198.18.3.11", 22)
    lx = 1240
    for i, (c, label) in enumerate([(S_GREEN, "up / primary"), (S_TEAL, "standby"),
                                    (S_AMBER, "degraded / stale"), (S_RED, "down")]):
        viz["lg_dot%d" % i] = rect(c, 1.0, c, 0, 99)
        st.append(pos("lg_dot%d" % i, lx, 1008, 12, 12))
        viz["lg_txt%d" % i] = text(label, DIM, "small")
        st.append(pos("lg_txt%d" % i, lx + 20, 1000, 140, 26))
        lx += 40 + 9 * len(label)

    return wrap("dCloud - Case Management Application",
                "Case Management front to back: VIP -> 4 app servers -> PostgreSQL listener -> primary + standby. "
                "Cards are live; DB cards show the current replication role.",
                W, H, st, viz, ds, label="Case Management")


BUILDERS = {
    "glass_table_noc.json": build_noc,
    "glass_table_topology.json": build_topology,
    "glass_table_exec.json": build_exec,
    "glass_table_casemgmt.json": build_casemgmt,
}


# ---------------------------------------------------------------------------
# ITSI API client (best-effort seeding)
# ---------------------------------------------------------------------------
class ITSI:
    def __init__(self, base, user, password, verbose=False):
        self.base, self.verbose = base.rstrip("/"), verbose
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self.auth = "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode()

    def call(self, method, path, body=None, params=None):
        url = "%s/%s" % (self.base, path.lstrip("/"))
        if params:
            url += "?" + parse.urlencode(params)
        data = parse.urlencode(body).encode() if body else None
        hdrs = {"Authorization": self.auth}
        if data:
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            with request.urlopen(request.Request(url, data=data, headers=hdrs, method=method),
                                 timeout=30, context=self.ctx) as r:
                raw = r.read().decode()
                return r.status, (json.loads(raw) if raw.strip().startswith(("{", "[")) else raw)
        except error.HTTPError as exc:
            detail = exc.read().decode()[:800]
            if self.verbose:
                sys.stderr.write("  HTTP %s %s -> %s\n" % (exc.code, path, detail))
            return exc.code, detail


def seed_one(itsi, definition, owner="nobody"):
    title = definition["title"]
    payload = {"title": title, "description": definition["description"],
               "gt_version": "beta", "_owner": owner, "_user": owner,
               "acl": {"sharing": "global"}, "definition": definition}
    code, res = itsi.call("GET", "%s/itoa_interface/glass_table" % APP_NS,
                          params={"filter": json.dumps({"title": title}), "fields": "_key,title"})
    if code != 200:
        return code, "cannot reach itoa_interface/glass_table"
    key = res[0]["_key"] if isinstance(res, list) and res else None

    def create():
        # The proven path: the first seed of each table succeeds via create.
        return itsi.call("POST", "%s/itoa_interface/glass_table" % APP_NS,
                         body={"data": json.dumps(payload)})

    if not key:
        return create()

    # An existing table -> try to update it in place. The update handler reads
    # `owner` from the REQUEST params (not the data body); without it,
    # itoa_interface 500s with {"message":"'owner'"}, so send it as a form field.
    ucode, ures = itsi.call("POST", "%s/itoa_interface/glass_table/%s" % (APP_NS, key),
                            body={"data": json.dumps(dict(payload, _key=key)), "owner": owner})
    if ucode in (200, 201):
        return ucode, ures
    # Update rejected (version-dependent quirk) -> delete the existing object and
    # recreate it, which is idempotent by title and uses the proven create path.
    itsi.call("DELETE", "%s/itoa_interface/glass_table/%s" % (APP_NS, key),
              params={"owner": owner})
    return create()


def main():
    ap = argparse.ArgumentParser(description="Generate/seed the dCloud ITSI Glass Tables.")
    ap.add_argument("--host", default=os.environ.get("SPLUNK_MGMT", "https://localhost:8089"))
    ap.add_argument("--user", default=os.environ.get("SPLUNK_ADMIN_USER", "admin"))
    ap.add_argument("--password", default=os.environ.get("SPLUNK_ADMIN_PASSWORD", "C1sco12345"))
    ap.add_argument("--write", action="store_true", help="(default action) write the JSON files to itsi/glass_tables/")
    ap.add_argument("--seed", action="store_true", help="also POST each definition to the ITSI API")
    ap.add_argument("--owner", default="nobody")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    # --write is the default; emit the files when the checkout is writable.
    # Seeding only needs the in-memory definitions, so a read-only checkout
    # (e.g. run as the splunk user against a root-owned /opt/dcloud-splunk clone)
    # is a warning, not a failure.
    try:
        os.makedirs(OUT_DIR, exist_ok=True)
    except OSError:
        pass
    defs = {}
    wrote_any = False
    for fname, builder in BUILDERS.items():
        d = builder()
        defs[fname] = d
        path = os.path.join(OUT_DIR, fname)
        try:
            with open(path, "w") as fh:
                json.dump(d, fh, indent=2)
            wrote_any = True
            print("wrote %s  (%s)" % (path, d["title"]))
        except OSError as exc:
            sys.stderr.write("note: could not write %s (%s) - continuing with the "
                             "in-memory definition\n" % (path, exc))

    if not args.seed:
        if not wrote_any:
            sys.stderr.write("Nothing written (read-only checkout) and --seed not given. "
                             "Re-run with --seed to POST via the API, or make %s writable "
                             "(chown to the splunk user) to regenerate the files.\n" % OUT_DIR)
            return 1
        print("\nImport: ITSI -> Glass Tables -> Create -> Source (</>) -> paste a file's contents.")
        print("Or re-run with --user/--password --seed to POST them via the API.")
        return 0

    itsi = ITSI(args.host, args.user, args.password, verbose=args.verbose)
    rc = 0
    for fname, d in defs.items():
        code, res = seed_one(itsi, d, owner=args.owner)
        if code in (200, 201):
            print("seeded: '%s'" % d["title"])
        else:
            rc = 1
            sys.stderr.write("FAILED to seed '%s' (HTTP %s): %s\n"
                             "  -> the files from --write still import by hand.\n"
                             % (d["title"], code, str(res)[:700]))
    return rc


if __name__ == "__main__":
    sys.exit(main())
