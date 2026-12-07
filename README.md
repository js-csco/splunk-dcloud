# splunk-dcloud

> **A self-rebuilding Splunk demo lab for Cisco dCloud.** The VM resets to an empty
> template each session; one startup command pulls this repo and rebuilds the entire
> Splunk configuration from code — per-location indexes, RBAC, users, dashboards, and
> data inputs. Nothing is configured by hand, so the lab is **identical every time**.

To change the lab, edit files here and `git push` to `main` — the next session picks
it up automatically. The dCloud startup command never changes.

<img src="splunk/apps/dcloud_lab/appserver/static/topology.svg" alt="Lab topology" width="640">

### What's inside

- **Location-based RBAC** — one index namespace per location (`loc1_*`, `london_*`,
  `berlin_*`); roles grant access per location; three demo users.
- **Every ingestion method** — Universal Forwarders (Linux servers + a desktop client),
  scripted REST polling (Proxmox), SSH polling (Cisco routers), SC4SNMP, file monitors.
- **Use cases you can demo live** — host/infra metrics, alerts, asset inventory +
  enrichment, a data model + Pivot, a **Client → Hypervisor → App** correlation, a
  **Splunk MCP Server** for Claude Desktop, and an ITSI path (episodes + glass tables).

### Hosts at a glance

| Host | Location | Address | Feeds Splunk |
|---|---|---|---|
| splunk | loc1 | 198.18.1.124 | `loc1_*`; polls routers + Proxmox |
| ubuntu-london | London | 198.18.2.x | UF → `london_linux`, `london_metrics` |
| ubuntu-desktop-london (client) | London | 198.18.2.11 | UF → `london_metrics`, `london_linux` |
| cat8kv-london (router) | London | 198.18.2.32 | SSH poll → `london_network` |
| proxmox-berlin (hypervisor) | Berlin | 198.18.3.11 | API poll → `berlin_proxmox`, `berlin_metrics` |
| webapp-berlin (LXC) | Berlin | 198.18.3.50:8080 | UF → `berlin_web`, `berlin_metrics` |
| db-berlin (PostgreSQL LXC) | Berlin | 198.18.3.51:5432 | UF → `berlin_db`, `berlin_metrics` |
| ubuntu-berlin-snmp (SC4SNMP) | Berlin | 198.18.3.52 | SC4SNMP → HEC → `berlin_snmp` |
| ubuntu-berlin | Berlin | 198.18.3.x | UF → `berlin_linux`, `berlin_metrics` |
| cat8kv-berlin (router) | Berlin | 198.18.3.32 | SSH poll → `berlin_network` |
| Case Management (8 LXCs: VIP, 4 app servers, PG listener, 2 PG nodes) | Berlin | 198.18.3.60–67 | UF → `berlin_web`, `berlin_db`, `berlin_metrics` — see [Case Management](#case-management-multi-tier-app-8-containers) |
| zabbix-berlin (Zabbix 7.0 LXC) | Berlin | 198.18.3.70 | alert script → HEC → `berlin_zabbix`, `london_zabbix` — see [Zabbix](#zabbix-third-party-monitoring--splunk) |

Demo logins (all password `C1sco12345`): `admin` · `gary` (global) · `leo` (London) · `ben` (Berlin).

---

## Contents

- **Setup:** [How it works](#how-it-works) · [Startup (each session)](#startup-each-session) · [Cisco routers](#cisco-routers-console-bring-up) · [Troubleshooting: DNS](#troubleshooting-dns)
- **Core design:** [Location-based RBAC](#location-based-rbac-the-core-design)
- **Use cases (demos):** [Dashboards](#dashboards-lab-overview-app) · [Host & infra metrics](#host--infrastructure-metrics) · [Alerts & ITSI](#alerts) · [Asset Configuration](#asset-configuration-inventory--enrichment) · [Client → Hypervisor → App](#client--hypervisor--app-correlation) · [Case Management multi-tier app](#case-management-multi-tier-app-8-containers) · [Splunk MCP Server](#splunk-mcp-server-claude-desktop) · [Customer Example](#customer-example-workshop-use-cases) · [Save to GitHub](#save-to-github-persisting-demo-changes)
- **Reference:** [Get Data In](#get-data-in-ingestion-methods) · [SNMP (SC4SNMP)](#snmp-via-splunk-connect-for-snmp-sc4snmp) · [Install ITSI / ITE-W](#install-itsi--it-essentials-work) · [Repo layout](#repo-layout) · [Environment](#environment-assumptions) · [Roadmap](#roadmap)

---

## How it works

```
dCloud Startup Automation (session.xml)
        │  one command  (fixes DNS, ensures git, clones -b main)
        ▼
   apply.sh          idempotent orchestrator
        ├── deploys the dcloud_lab app (indexes + dashboards + static assets)
        ├── starts/restarts Splunk (via systemd) so indexes take effect
        ├── creates RBAC roles at runtime via REST
        ├── creates users via the Splunk CLI (mapped to roles)
        └── data inputs (HEC / forwarder inputs for Ubuntu + Proxmox)
```

`bootstrap.sh` is an alternative entry point that clones/refreshes an existing
checkout and hands off to `apply.sh`; the canonical startup command below runs
`apply.sh` directly.

## Startup (each session)

Everything resets each session. Run these in order.

**1. Splunk box** — build the whole config (indexes, roles, users, dashboards, SSH
router polling):

```bash
sudo rm -rf /opt/dcloud-splunk && sudo git clone -b main https://github.com/js-csco/splunk-dcloud.git /opt/dcloud-splunk && sudo bash /opt/dcloud-splunk/apply.sh
```

> The Splunk box collects **its own** host metrics automatically (`loc1_metrics`),
> so the **Host & Infra Metrics** dashboard has data before any UF is installed.

**2. ubuntu-london** — forward syslog, then install the Universal Forwarder (host
metrics → `london_metrics`, `/var/log` → `london_linux`):

```bash
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/forward-to-splunk.sh | sudo bash -s -- london
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/install-uf.sh        | sudo bash -s -- london
```

**3. ubuntu-berlin** — forward syslog, then install the UF (host metrics →
`berlin_metrics`, `/var/log` → `berlin_linux`, **and** the local Proxmox API →
`berlin_proxmox` + `berlin_metrics`):

```bash
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/forward-to-splunk.sh | sudo bash -s -- berlin
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/install-uf.sh        | sudo bash -s -- berlin
```

> **Proxmox polling** works out of the box — the demo creds (`root@pam` /
> `C1sco12345`, host `198.18.3.11`) ship in `TA-dcloud-proxmox/bin/proxmox_config.env`.
> `install-uf.sh berlin` also prompts to override the password (stored out-of-repo at
> `/opt/splunkforwarder/var/lib/dcloud/proxmox.env`); press Enter to keep the default.
> Verify the poller authenticates:
> ```bash
> sudo -u splunk /opt/splunkforwarder/bin/splunk cmd python3 \
>   /opt/splunkforwarder/etc/apps/TA-dcloud-proxmox/bin/poll_proxmox.py
> ```
> You want JSON with `cluster/resources` data, not `"status":"error"`.

**4. Linux desktop client (London)** — the end-user client in the **Client →
Hypervisor → App** correlation. Install the UF on the Ubuntu 24.04 desktop; it
forwards with **live timestamps**: host metrics → `london_metrics`, and logged-on
users / top processes / `/var/log` logins → `london_linux`. It gets the distinct host
id `desktop-london` so it doesn't collide with the infra box `ubuntu-london`:

```bash
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/install-uf-desktop.sh | sudo bash
```

> **Logging in over RDP:** the desktop uses **xrdp/Xvnc**, so RDP lands on the xrdp
> login — it wants the **OS account**: session **Xorg** (or Xvnc), user **`cisco`**,
> password **`C1sco12345`**. A black screen after login usually means the desktop is
> already open on the console (GNOME allows one session) — log out of the console
> first, then reconnect.

**5. web-app container on Proxmox (Berlin)** — completes the **Client → Hypervisor →
App** correlation. Requires Proxmox reachable at `198.18.3.11` and step 3 done. Creates
an Ubuntu LXC (VMID 200) at `198.18.3.50` and provisions the web-app + a UF inside it
(access log → `berlin_web` `webapp:access`, host metrics → `berlin_metrics`, host
`webapp-berlin`). Run it on the **Proxmox host as root** (Debian — runs `pct` locally,
no SSH), **or** on ubuntu-berlin with `sudo` (SSHes to Proxmox):

```bash
# on the Proxmox host as root:
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-webapp-container.sh | bash
# or on ubuntu-berlin:
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-webapp-container.sh | sudo bash
```

**5b. database container (Berlin)** — the DB tier of the **Directory App**: a
PostgreSQL LXC (VMID 201) at `198.18.3.51` holding the `teams` + `employees` tables
(the org chart). Adding an employee in the web UI writes here (recording the client
`src_ip`). Postgres logs → `berlin_db`, metrics → `berlin_metrics` (host `db-berlin`).
Same two ways to run it:

```bash
# on the Proxmox host as root:
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-db-container.sh | bash
# or on ubuntu-berlin:
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-db-container.sh | sudo bash
```

> "App available" (and the **Service Health** rollup on *Client → Hypervisor → App*)
> is green only when **both** containers are running and the app+DB are reachable —
> stop either container in Proxmox to show it flip to red. The **first** run downloads
> an Ubuntu LXC template on Proxmox (`pveam`), so Proxmox needs outbound internet.

Then generate a little traffic so the App panels fill (from the desktop or anywhere on
the lab network):

```bash
curl http://198.18.3.50:8080/
```

**5c. (optional) Case Management multi-tier app (Berlin)** — 8 more LXCs (VMIDs 210–217,
`198.18.3.60–67`): HAProxy "NetScaler VIP" → 4 app servers → HAProxy PostgreSQL
listener → PostgreSQL primary + streaming standby. Same two ways to run it; it builds
back to front and takes a while (one UF per container). Details in
[Case Management multi-tier app](#case-management-multi-tier-app-8-containers).

```bash
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-casemgmt-containers.sh | bash
```

**6. (optional) demo data** — correlated events on the Ubuntu boxes (shared services
and users so you can correlate by **service** or **user**):

```bash
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/generate-activity.sh | bash
```

**7. (optional) SNMP and ITSI** — see [SNMP via SC4SNMP](#snmp-via-splunk-connect-for-snmp-sc4snmp)
and [Install ITSI / ITE-W](#install-itsi--it-essentials-work) in Reference.

Finally, open `http://198.18.1.124:8000` → **Lab Overview → Setup Status** (all green)
and log in as `leo` / `ben` / `gary` (password `C1sco12345`).

### Cisco routers (console bring-up)

The Catalyst 8000V routers ship **empty** and are reachable **only via console**
(dCloud's web/VM console). They can't be SSH-polled until they have an IP + login, so
paste a baseline config once per session. The configs are versioned in [`routers/`](routers/):

- London → [`routers/london-cat8kv.txt`](routers/london-cat8kv.txt) (198.18.2.32)
- Berlin → [`routers/berlin-cat8kv.txt`](routers/berlin-cat8kv.txt) (198.18.3.32)

Steps at the console:
1. If asked *"enter initial configuration dialog?"* answer **no**.
2. Confirm the connected interface: `show ip interface brief` (the config assumes
   **GigabitEthernet1** — edit the file if yours differs).
3. Paste the whole file. It sets hostname, the LAN IP, `username cisco/cisco`
   (priv 15), a default route to the subnet gateway (`.1`), **SSH v2** (generates the
   RSA key), syslog to the Splunk box, and saves with `write memory`.
4. Verify from the Splunk box: `ssh cisco@198.18.2.32 "show version"`.

Each baseline gives the router what `ssh_router.sh` needs (creds in
`splunk/apps/get_data_in/bin/routers.csv`); the poller then pulls `show` output every
5 min into `*_network`. Nothing to install on the router — it's plain IOS config.

### Troubleshooting: DNS

If a box can't resolve `github.com` (`ping 1.1.1.1` works but `ping google.com` fails),
fix the resolver, then re-run:

```bash
sudo rm -f /etc/resolv.conf
printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\noptions timeout:2 attempts:2\n' | sudo tee /etc/resolv.conf
```

> Always clone with `-b main` (a plain `git clone` may pull an older default branch).

---

## Location-based RBAC (the core design)

Access control is enforced at the **index** level. The golden rule: an index belongs to
exactly ONE location, so a role granting one location's indexes can never leak another's.
Indexes are named `loc<N>_<datatype>` so a role grants a whole location with a single
wildcard.

| Location | Network | Devices | Indexes | Roles with access |
|---|---|---|---|---|
| loc1 | 198.18.1.0/24 | splunk (infrastructure) | `loc1_linux`, `loc1_metrics` | `role_global` only |
| London (loc2) | 198.18.2.0/24 | ubuntu-london, ubuntu-desktop-london, cat8kv-london | `london_linux`, `london_metrics`, `london_network` | `role_london`, `role_global` |
| Berlin (loc3) | 198.18.3.0/24 | proxmox-berlin, webapp-berlin, db-berlin, ubuntu-berlin, ubuntu-berlin-snmp, cat8kv-berlin | `berlin_linux`, `berlin_metrics`, `berlin_proxmox`, `berlin_network`, `berlin_web`, `berlin_db`, `berlin_snmp` | `role_berlin`, `role_global` |

**Roles** (created at runtime via REST in `apply.sh`): `role_london → london_*`,
`role_berlin → berlin_*`, `role_global → london_*;berlin_*;loc1_*` (+ `_*` for internal).
REST is used instead of `authorize.conf` because on this image app-level `authorize.conf`
roles did not register even after a restart, whereas REST creation is immediate.

> **Roles do NOT import the built-in `user` role.** On this image `user` grants
> `srchIndexesAllowed = *`, and Splunk *unions* inherited index access — so importing
> `user` would let a location role see every index. Instead each role gets explicit
> capabilities (search, rtsearch, …) and only its own indexes, keeping the wall airtight.
> The `*_metrics` indexes need no special handling — the location wildcards cover them.

**Users** (`config/lab_users.csv`, created at boot; passwords are throwaway lab creds —
don't put real ones here):

| User | Role | Sees |
|---|---|---|
| `gary` | `role_global` | everything (London + Berlin + loc1 infra) |
| `leo` | `role_london` | London only (`london_*`) |
| `ben` | `role_berlin` | Berlin only (`berlin_*`) |

---

# Use cases (demos)

The app ships a set of ready-to-show use cases. Each one is config-as-code and rebuilds
every session.

## Dashboards (Lab Overview app)

| Dashboard | Purpose |
|---|---|
| **Lab Info** (landing) | What the lab is, topology diagram, repo link, Splunk version, deploy command. |
| **Setup Status** | Post-deploy verification — green/red checklist confirming indexes, roles, users, and the app loaded. |
| **Ingestion & Health** | Event volume per location index and Splunk health. |
| **Save to GitHub** (admin) | Commit the current lab state to a new branch — see [Save to GitHub](#save-to-github-persisting-demo-changes). |

Plus the other apps: **Alerts**, **Infrastructure Monitoring** (*Data Onboarding
Overview*, *Host & Infra Metrics*, *Asset Configuration*), **Correlation**
(*Correlation 2/3 Sources*, *Dynamic Correlation*, *Client → Hypervisor → App*, *Root
Cause Analysis*), **Get Data In** (ingestion methods, *Indexes and Sourcetypes*,
*Data Model & Pivot*), and **Customer Example** (nine dashboards built from a customer
discovery workshop — see [Customer Example](#customer-example-workshop-use-cases)).

The **Correlation 2/3 Sources** views teach the canonical
`stats count(eval(source=A)) … by key` technique — pick sources and a correlation key
(service / user / host) and find the same entity across separate sources in a time
window, with the SPL shown on-screen and a plain-language explainer. **Dynamic
Correlation** tells the Directory App story end-to-end — web app + hypervisor always on,
a dropdown to **add a 3rd source live** (Database / Network / SNMP), per-tier error
messages, and a time-overlay that lines an incident up across tiers. There's a full
customer-demo script in [`docs/demo-dynamic-correlation.md`](docs/demo-dynamic-correlation.md).

## Host & infrastructure metrics

The **Host & Infra Metrics** dashboard (Infrastructure Monitoring app) charts CPU /
memory / disk / load for every machine. A small agent samples the OS every 60s and emits
one `key=value` line per sample into per-location **event** indexes (`*_metrics`), charted
with `timechart`; Splunk's automatic `key=value` extraction turns `cpu_pct=…`,
`mem_used_pct=…`, etc. into fields with no extra config.

| Source | Collector | → Index | Notes |
|---|---|---|---|
| Splunk host (loc1) | local scripted input (`infra_monitoring`) | `loc1_metrics` | always on — no forwarder/network needed |
| ubuntu-london | UF `TA-dcloud-host` | `london_metrics` | after `install-uf.sh london` |
| desktop-london (client) | UF `TA-dcloud-host` (metrics + sessions + processes) | `london_metrics` + `london_linux` | after `install-uf-desktop.sh` |
| ubuntu-berlin | UF `TA-dcloud-host` | `berlin_metrics` | after `install-uf.sh berlin` |
| Proxmox (Berlin) | UF `TA-dcloud-proxmox` (`poll_proxmox.py metrics`) | `berlin_metrics` | per-node & per-guest CPU/mem/disk |

```spl
index=loc1_metrics OR index=london_metrics OR index=berlin_metrics sourcetype=linux:metrics | timechart span=1m avg(cpu_pct) by host
```

> **Why event indexes, not metric indexes?** Metric indexes + ingest-time
> log-to-metrics are elegant but fragile from a UF (a UF that does structured extraction
> forwards pre-cooked events that bypass the indexer's metric-schema transform, so the
> metric index silently drops them). Event indexes + `timechart` are reliable across the
> self-rebuilding lab and **directly searchable** — `index=london_metrics` shows the raw
> samples, so data arrival is trivial to confirm. RBAC is preserved: metrics land in
> per-location indexes, same wall as the logs.

**Proxmox metrics come from the same poll.** The Proxmox REST API already returns
per-node and per-guest CPU / memory / disk (from `/cluster/resources`). The UF poller
(`poll_proxmox.py metrics`, every 60s) emits those numbers as metric JSON into
`berlin_metrics` (sourcetype `proxmox:metrics`) — no metric-server or extra agent needed.

## Alerts

The **Alerts** app ships two scheduled alerts (`splunk/apps/alerts/default/savedsearches.conf`,
rebuilt every session). Both run every 5 minutes, trigger on `>0` results, email
**js-csco@proton.me**, and are tracked so they show under **Activity → Triggered Alerts**
and on the *Alerts* dashboard.

| Alert | Fires when | Search basis |
|---|---|---|
| **High CPU or Memory (>70%)** | any host's latest CPU% or mem% > 70% | `*_metrics` (`linux:metrics`) |
| **Universal Forwarder stopped sending** | a host sent metrics before but nothing for >10 min | `tstats latest(_time) by host` over `*_metrics` |

> **Email delivery:** the alert *logic* fires with no setup, but sending mail needs an
> SMTP relay Splunk can reach. The dCloud lab has none by default and Proton Mail doesn't
> accept arbitrary SMTP, so **email won't leave the lab until you configure a relay** —
> either in `alerts/default/alert_actions.conf` (`[email] mailserver = host:port`) or via
> **Settings → Server settings → Email settings**. The alert still fires and is visible
> in Splunk regardless.

**Trigger them for a demo** (dashboard panels refresh every 30s; or open the saved search
and click **Run**):

```bash
# CPU > 70% on any box — each worker self-stops after 240s (orphan-safe).
# Stop early with: pkill -x yes
for i in $(seq $(nproc)); do timeout 240 yes >/dev/null & done; wait

# Universal Forwarder stopped sending — stop the UF, then restart to clear
sudo /opt/splunkforwarder/bin/splunk stop
sudo /opt/splunkforwarder/bin/splunk start
```

### ITSI Episodes (premium) — incident rollup → Webex

The premium "episode" idea: instead of one alert per broken KPI, group the related alerts
into **one incident** and notify once. Two ways in this lab:

- **Config-as-code (works now):** the alert **"dcloud - Incident: services degraded →
  Webex episode"** (`alerts/default/savedsearches.conf`, disabled by default) rolls all
  degraded Berlin components into a single summary and posts **one** Webex message. Enable
  it in *Settings → Searches*, then run `demo-chaos.sh break-web` — one grouped ping, not five.
- **Native ITSI Notable Event Management (config-as-code + seeder):** two correlation
  searches (`itsi_episodes` app: ITSI service health and Zabbix problems) and the
  aggregation policy from `itsi/seed_itsi_episodes.py` build **one Episode per business
  service**, routed by severity and business hours / Pikett — see
  [Service Operations](#service-operations-correlation-routing-maintenance-status-page).

### ITSI Glass Tables (premium) — four ready-to-import tables

Four native **GTv2 (Dashboard Studio) glass tables** ship as config-as-code, all reading
the **same host-keyed live signals** the ITSI KPIs use (`index=berlin_web
sourcetype=port:probe host=…` reachability, `index=*_metrics sourcetype=linux:metrics
host=…` heartbeats). Because they key on **host**, not on ITSI service `_key`s, they render
correctly and **survive every re-seed** — kill the DB and the red "blast radius" rolls up
the tree (Database → Directory App → Berlin → Global).

| Style | File | Best for |
|---|---|---|
| **NOC Ops Wall** | `itsi/glass_tables/glass_table_noc.json` | Big-screen SOC wall — glowing UP/DOWN tiles grouped by site under a global health hero |
| **Service Topology** | `itsi/glass_tables/glass_table_topology.json` | Dependency map with orthogonal connectors — shows blast radius |
| **Business Services** | `itsi/glass_tables/glass_table_exec.json` | Leadership view — branded cards with per-service KPI breakdown and a global-health ring |
| **Case Management Application** | `itsi/glass_tables/glass_table_casemgmt.json` | [Case Management](#case-management-multi-tier-app-8-containers) front to back — VIP → 4 app servers → PG listener → primary + standby, with end-to-end health, latency, 5xx / failed writes, replication lag, and each DB node's live role |

The Case Management table follows the chaos actions: `casemgmt-break-app 2` turns that app tile red and
the pool and VIP amber (3/4); `casemgmt-break-db-primary` turns the cluster red ("NO PRIMARY")
and end-to-end red; after `casemgmt-failover-db` the other node shows **PRIMARY**, the
listener tile shows the new target and the cluster reads "PRIMARY · no standby" (amber);
`casemgmt-recover` brings the old primary back (briefly **STALE PRIMARY**, amber) and re-seeds it
as **STANDBY** (teal).

```bash
# regenerate the files (source of truth is the generator, edit there not the JSON):
sudo -u splunk /opt/splunk/bin/splunk cmd python3 /opt/dcloud-splunk/itsi/seed_glass_table.py --write
```

**Import:** ITSI → *Dashboards / Glass Tables* → **Create Glass Table** → open the
**Source `</>`** editor → paste the contents of one JSON file → Save. Repeat for each.
(Or seed via the API — `seed_glass_table.py --seed --verbose` — best-effort and
reset-proof, but the GTv2 API schema shifts between versions, so import-by-hand always works.)

### Case Management Deep Dive

`itsi/seed_deep_dive.py` creates **Case Management - Deep Dive** (ITSI → *Deep Dives*): 22 lanes,
user impact first, then front to back. The first lanes cover the Case Management health score,
end-to-end `/healthz`, latency, 5xx rate and failing case writes. Next come the VIP
(backends up %, response time, requests), the app pool (nodes up %, error rate,
slowest node, requests/min) and the database (listener sessions, primary available,
replicas streaming, replication lag and connections per node, DB log errors). The last
lanes show Zabbix problems and Proxmox. It copies the time range, lane style and lane
format of your existing *Directory App* deep dive, so both look the same; use
`--template "<title>"` to pick another one. Re-run after every `seed_itsi_demo.py`:

```bash
sudo -u splunk /opt/splunk/bin/splunk cmd python3 /opt/dcloud-splunk/itsi/seed_deep_dive.py --verbose
```

## Asset Configuration (inventory + enrichment)

The **Infrastructure Monitoring** app has an **Asset Configuration** view — describe a
host once (name, type, manufacturer, timezone, owner, description) and Splunk attaches that
context to **every event** from it. It's the OOTB version of Enterprise Security's Asset &
Identity framework (lookups).

- **Storage:** KV Store, **one collection per location** — `dcloud_assets_loc1`,
  `dcloud_assets_london`, `dcloud_assets_berlin` — seeded each session from
  `splunk/apps/infra_monitoring/lookups/assets_seed.csv` (`apply.sh` upserts it by `host`).
- **Enrichment:** automatic lookups on `host` add `asset_name`, `asset_type`,
  `manufacturer`, `timezone`, `description`, `owner` to metrics, syslog, Cisco and Proxmox
  events. Try: `index=* asset_type=router | stats count by manufacturer`.
- **Edit in the UI:** the Add/Edit form upserts a record with a plain
  `| … | outputlookup dcloud_assets_<site>_lk append=true` (core SPL, no add-on).

**RBAC — enforced per location (important):** KV Store lookups are *not* automatically
covered by index RBAC, so the collections are read/write-gated per role in
`metadata/default.meta`, matching the index wall:

| Inventory collection | Readable/editable by |
|---|---|
| `dcloud_assets_loc1` | `role_global` (admin) |
| `dcloud_assets_london` | `role_london`, `role_global` |
| `dcloud_assets_berlin` | `role_berlin`, `role_global` |

So **Ben sees/edits only Berlin**, Leo only London, Gary all — genuinely enforced at the
data layer (a raw `| inputlookup dcloud_assets_london_lk` returns nothing for Ben). The
lookup *definitions* stay globally readable so the automatic props enrichment loads for
every role without "Could not load lookup" warnings; the collection ACL is what gates the data.

## Client → Hypervisor → App correlation

A full end-to-end scenario in the **Correlation** app (*Client → Hypervisor → App*): a user
on the **Linux desktop (London)** reaches a **web-app** running in an **LXC container** on
the **Proxmox hypervisor (Berlin)** — and Splunk lines up all three layers with a live
status per node, correlated by time (and `src_ip` for traffic).

| Layer | Data | Index / sourcetype |
|---|---|---|
| Client (Linux desktop) | live metrics, logged-on users, top processes | `london_metrics` (`linux:metrics`), `london_linux` (`linux:sessions`, `linux:ps`) |
| Hypervisor (Proxmox) | node metrics, active containers, reachability | `berlin_proxmox` (`proxmox:api`), `berlin_metrics` (`proxmox:metrics`) |
| App (web-app container) | HTTP access log + host metrics, reachability | `berlin_web` (`webapp:access`, `webapp:probe`), `berlin_metrics` |

Set-up is Startup steps 4 + 5 (install the desktop UF, create the web-app + DB
containers, generate traffic). Then open **Correlation → Client → Hypervisor → App** as
**gary** — the correlation spans London + Berlin, so only **`role_global`** sees the whole
chain (Leo sees only the client side, Ben only Berlin; cross-domain correlation is a
global-analyst capability).

- **The web tier (Directory App):** LXC `webapp-berlin` (VMID 200) at `198.18.3.50:8080` —
  a stdlib Python app (`webapp/app.py`) that renders an **org chart** (employees grouped by
  team, read from PostgreSQL) with an **add-employee** form; every request is logged and an
  in-container UF ships the access log + host metrics. In ITSI, the web + DB tiers roll up
  into one **Directory App** service under Berlin.
- **Reachability probe:** the ubuntu-berlin UF hits `…:8080/healthz` every 60s →
  `berlin_web` (`webapp:probe`, `reachable`/`latency_ms`).
- The "locations" are subnets in one physical site (no NAT, full routing), so the client
  IP appears verbatim in the web-app access log and `src_ip` correlation is exact.

### Live failure-injection demo (`ubuntu/demo-chaos.sh`)

The best live moment: **break something and watch Splunk + ITSI catch it.** Run on the
Proxmox host (as root) — or on ubuntu-berlin with sudo:

```bash
# stop the web-app (or: break-db / break-all), then recover
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/demo-chaos.sh | bash -s -- break-web
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/demo-chaos.sh | bash -s -- recover
```

Within a few minutes the ITSI **Web / Database Service** (and the **Global IT Operations**
rollup) go **red** via the *App/DB Reachability* KPI; **Correlation → Root Cause Analysis**
pinpoints the down layer; and if you enabled the Webex alert, a Webex message fires.
`recover` turns it all green again.

## Case Management multi-tier app (8 containers)

A second, bigger app on the Berlin Proxmox modelled on a real customer architecture:
a load-balanced app tier in front of a replicated PostgreSQL cluster. Every box is a
real LXC with its own UF; the names are the customer's CI names, the IPs are lab IPs.

| Tier | CI name | Host | IP | VMID | Runs |
|---|---|---|---|---|---|
| NetScaler VIP | CaseMgmt-VIPGB-40165-PRD | kpsg-nnv-40165 | 198.18.3.60 | 210 | HAProxy `:80` → app servers, stats `:8404` |
| Applikations-Server | CaseMgmt-LOAS-40401..40404-PRD | kpsg-nnv-40401..40404 | 198.18.3.61–64 | 211–214 | `casemgmt/app.py` `:8080` (case management) |
| PostgreSQL Listener | Postgre-CLGRP-40453-PRD | kpsg-sdv-40453 | 198.18.3.65 | 215 | HAProxy `:5432` → current primary, stats `:8404` |
| PostgreSQL Datenbank | Postgre-PGSSQL-40451-PRD | kpsg-nnv-40451 | 198.18.3.66 | 216 | PostgreSQL (preferred primary) + role agent `:8008` |
| | Postgre-PGSSQL-40452-PRD | kpsg-nnv-40452 | 198.18.3.67 | 217 | PostgreSQL streaming standby + role agent `:8008` |

Open **http://198.18.3.60/**: each page shows which app server and which DB node
served it. The VIP runs a small synthetic-traffic loop, so the pool always has load.

**How failover works.** Each DB node runs `casemgmt/pg_role_agent.py`, a Patroni-style
endpoint: `GET /primary` answers 200 only on the authoritative primary. The listener
health-checks it every 2s and routes `:5432` only to that node, so after a promotion
the app follows the new primary with no config change. When an old primary comes back
it still thinks it is primary; the agents compare WAL timelines, mark it
`stale_primary`, and the listener keeps it out until it is re-seeded as a standby.

**Data in Splunk**

| Source | Index / sourcetype |
|---|---|
| VIP access log (HAProxy, key=value) | `berlin_web` / `haproxy:http` |
| App server access log (JSON, incl. `app_node`, `db_node`, `latency_ms`) | `berlin_web` / `casemgmt:access` |
| Listener sessions (HAProxy) | `berlin_db` / `haproxy:tcp` |
| HAProxy backend status (VIP + listener, every 30s) | `berlin_web`, `berlin_db` / `haproxy:stats` |
| PostgreSQL log / role, timeline, replication lag | `berlin_db` / `postgres:log`, `postgres:metrics` |
| Host metrics + processes (every container) | `berlin_metrics` / `linux:metrics`, `linux:ps` |
| Port probe per node + end-to-end `/healthz` via the VIP (from the Splunk server) | `berlin_web` / `port:probe`, `casemgmt:probe` |

**ITSI** (`itsi/seed_itsi_demo.py`, re-run it after creating the containers). The tree
mirrors the diagram: **Berlin → Case Management** → *CaseMgmt-VIPGB-40165-PRD*, *Case Management App Server
Pool* (→ 4 LOAS nodes), *Postgre-CLGRP-40453-PRD*, *Case Management PostgreSQL Cluster* (→ 2 PGSSQL
nodes), and every node depends on *Proxmox Hypervisor*. The pool and the cluster are
redundant: their **Nodes Up %** KPI reads amber when a node is lost and red only when all
are gone, and each node weighs in on its pool at reduced urgency, so a single dead node
degrades the tier instead of failing it. **Primary Available** turns the cluster red if no
node is an authoritative primary.

**Chaos** (`ubuntu/demo-chaos.sh`, on the Proxmox host as root or on ubuntu-berlin with sudo):

```bash
C="curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/demo-chaos.sh"
$C | bash -s -- casemgmt-status
$C | bash -s -- casemgmt-break-app 2        # one app server down  -> pool amber, Case Management up
$C | bash -s -- casemgmt-break-db-primary   # primary down         -> no writes, Case Management red
$C | bash -s -- casemgmt-failover-db        # promote the standby  -> Case Management green, cluster amber
$C | bash -s -- casemgmt-recover            # all up, old primary re-seeded as standby -> green
```

Also: `casemgmt-break-apps`, `casemgmt-break-vip`, `casemgmt-break-listener`, `casemgmt-break-db-standby`.
Each break/recover sends the same SNMP trap as the Directory App chaos.

> Proxmox capacity: the 8 containers need about 5 GB RAM and 36 GB disk in total. A
> single node can be rebuilt with `create-casemgmt-containers.sh | bash -s -- kpsg-nnv-40402`.

## Zabbix (third-party monitoring → Splunk)

A real Zabbix 7.0 LTS in its own LXC, the way many customers run it next to Splunk:
Zabbix owns the checks and thresholds, Splunk receives every problem, recovery and
update as an event and is the place for the cross-tool view (and later correlation
and alert routing).

| | |
|---|---|
| Container | `zabbix-berlin`, 198.18.3.70, VMID 220 (2 vCPU, 2 GB, 10 GB) |
| UI | **http://198.18.3.70/** — `Admin` / `C1sco12345` |
| Splunk | HEC token `d1c0feed-5abc-4a1b-9c2d-000000000002` → `berlin_zabbix` / `london_zabbix`, sourcetype `zabbix:event` |
| Dashboard | Infrastructure Monitoring → **Zabbix Problems** |

**What Zabbix monitors** (host name = the Splunk host label, visible name = the CI name):

| Host group | Hosts | How |
|---|---|---|
| dCloud/Network | cat8kv-berlin, cat8kv-london | SNMP v2c (`Cisco IOS by SNMP`: interfaces, CPU, memory, ICMP) |
| dCloud/Datacenter | proxmox-berlin | Proxmox API with a read-only token `root@pam!zabbix` (PVEAuditor), minted by the create script |
| dCloud/Directory App | webapp-berlin, db-berlin | Zabbix agent 2 (Linux, PostgreSQL) + ICMP + HTTP check on `/healthz` |
| dCloud/Case Management | the 8 Case Management LXCs | agent 2 (Linux, HAProxy stats on the VIP/listener, PostgreSQL on the DB nodes) + ICMP + HTTP checks (end-to-end via the VIP = Disaster, per app server = Average) |

Containers that don't exist yet are skipped; re-run the create script after building
them and they get an agent and a Zabbix host.

**Deploy**

```bash
# 1. Splunk server: new indexes + HEC token
cd /opt/dcloud-splunk && sudo git pull && sudo bash apply.sh
# 2. Proxmox host (as root) - or on ubuntu-berlin with sudo
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/create-zabbix-container.sh | bash
```

**How events reach Splunk.** `zabbix/configure_zabbix.py` (run by the deploy, idempotent)
creates the media type **Splunk HEC** (script `zabbix/splunk_hec.py`), the user
`splunk-hec` and the action **Forward to Splunk** (all problems, recoveries and updates).
It is a script media type rather than a JavaScript webhook because Zabbix webhooks
can't skip TLS verification, and the lab HEC uses a self-signed certificate. Each event
carries `status` (PROBLEM / RESOLVED / UPDATE), `event_id`, `severity`/`nseverity`,
`problem`, `host`, `host_name`, `opdata`, `acknowledged`, the update action, user and
message, all Zabbix tags (`site`, `service`, `ci`, ...) and a `zabbix_url` back to the
event. The `site` tag picks the index, so the per-location roles apply as everywhere else.

**Demo.** Run any chaos action (e.g. `casemgmt-break-app 2` or `break-web`): Zabbix raises
the HTTP/agent problems within a minute or two and they show up as open problems on
the dashboard. Acknowledge one in Zabbix with a comment (an UPDATE event) and run
`casemgmt-recover`: the problem resolves, and *Time to resolve by severity* fills in.

```spl
index=*_zabbix sourcetype=zabbix:event
| stats latest(status) as status latest(severity) as severity latest(problem) as problem by event_id host_name
| where status!="RESOLVED"
```

Zabbix problems also become ITSI notables and join the ITSI Episodes — next section.

### Two lenses: the same datacenter in Zabbix and in Splunk

Two dashboards cover the same hosts, in the same page order. Each one uses only its own
tool's data:

| Page | Zabbix — *Dashboards → Berlin Datacenter - Zabbix lens* | Splunk — *Infrastructure Monitoring → Berlin Datacenter - Splunk lens* |
|---|---|---|
| Overview | host availability, problems by severity, ICMP honeycomb, CPU honeycomb, open problems | hosts up/down, open Zabbix problems, % of hosts where both tools agree, host status, CPU by host, open problems from both tools |
| Proxmox | API + node status, node CPU/iowait/memory, per-container CPU and memory (Proxmox VE by HTTP) | API status, node CPU/memory/disk/uptime, guests running, container table (Proxmox API poll), hypervisor iowait (UF) |
| Case Management | web checks, VIP active backends, 2xx vs 5xx, host table, replication lag, DB connections, listener | end-to-end `/healthz`, latency, VIP backends, 5xx, failed writes, replication lag, latency per app server, hosts with DB role |
| Network & Directory App | router SNMP + ping, router CPU and traffic, Directory App web checks + hosts | router reachability, Directory App health + latency, Directory App hosts |
| **Two lenses** (Splunk only) | — | per host: Splunk status vs Zabbix status and a verdict (*Both OK*, *Both see a problem*, *Only Splunk*, *Only Zabbix*), problems over time from both tools, **which tool detected each outage first** and by how many seconds |

`configure_zabbix.py` builds the Zabbix dashboard (`zabbix/dashboard.py`). It uses only host
and item name patterns, so it works before low-level discovery has run. Regenerate the
Splunk view with `python3 scripts/build_lens_dashboard.py`.

Demo: run `demo-chaos.sh casemgmt-break-app 2` and open both dashboards side by side. The
Splunk probe marks the node DOWN within a minute; Zabbix raises *Unavailable by ICMP ping*
and the failing web check. The **Two lenses** tab shows *Both see a problem* and which tool
was first. A threshold problem, such as high CPU on a DB node, shows as *Only Zabbix*.

### Zabbix Bridge: Splunk ITSI ⇄ Zabbix (augmented problems)

The `zabbix_bridge` app writes Splunk's context back into Zabbix, so a Zabbix operator sees
what only Splunk knows without leaving Zabbix. Everything runs as one custom alert action,
`bin/zabbix_bridge.py`.

| Direction | Search (every minute) | What happens in Zabbix |
|---|---|---|
| **Augment problems** | `dcloud - Zabbix problem augmentation` | Every open problem gets a `[Splunk]` comment (`event.acknowledge`, add message), as shown below. If a **Tier 1 business service is down for users**, the problem is raised to **Disaster** (Tier 2: High). |
| **ITSI health → Zabbix** | `dcloud - ITSI health to Zabbix` | The host *ITSI Business Services* (group `dCloud/Business Services`) receives `itsi.health["<service>"]` and `itsi.status["<service>"]` for all 8 business services (`history.push`). Triggers raise *ITSI: Directory App - major outage* (Disaster for Tier 1), *partial outage* and *degraded*. A further trigger fires if Splunk stops pushing for 10 min. |
| **Episode → Zabbix** | ITSI Episode Review → Actions → *Zabbix bridge* (mode `ack`) | Every Zabbix problem in the episode is acknowledged with the owner and message. With *Close* set, they are also closed if the trigger allows manual closing. |

A comment as it appears in Zabbix (*Problems → event → Actions*):

```text
[Splunk] Business service: Directory App (Tier 1, HR)
User impact: YES - end-to-end check failing (HTTP 502)
Likely cause: host is up, application errors in its logs - service-level failure
Logs (15 min): 49 error line(s) on webapp-berlin
ITSI: health 12 - episode ep-DirectoryApp-6b8560 (5 events)
Routing (Pikett / on-call): Immediate - Pikett paged (call-out)
Severity raised by Splunk: High -> Disaster (Tier 1 service down for users)
```

The likely cause comes from data Zabbix does not have:
- the Proxmox container state (*container stopped in Proxmox (CT 212)*);
- the Splunk port probe and host metrics (*host down*, or *Splunk sees the host up - service-level issue or a Zabbix-side check problem*);
- error lines in the host's logs;
- VIP redundancy (*3/4 app servers UP behind the VIP*);
- how much earlier the Splunk probe saw the outage.

A problem is commented once, and again only when its impact, cause or episode changes (at most every 10 min; a severity raise is written at once). The state is kept in the KV store `dcloud_zabbix_augment`.

Splunk → *Zabbix Bridge* app shows:
- every comment written;
- the round trip (Zabbix forwards each comment back as an UPDATE event);
- the health pushed;
- the ITSI-raised Zabbix problems;
- a live preview of the comment for each open problem.

The Zabbix dashboard *Berlin Datacenter - Zabbix lens* has a fifth page, **Business Services (ITSI)**, with health and status honeycombs, health over time, the ITSI problems, and all open problems with Splunk's comments in the *Actions* column.

No loop: the *ITSI Business Services* host is tagged `source=itsi`. The augmentation search and
the `dcloud - Zabbix problem (ITSI notable)` correlation search both skip these problems. The correlation search now also carries
`zabbix_event_id`, which is how an episode finds its Zabbix problems.

**Credentials.** The Zabbix API is read from `$SPLUNK_HOME/var/lib/dcloud/zabbix.env`. Use either `ZABBIX_TOKEN` or `ZABBIX_USER` and `ZABBIX_PASSWORD`, plus `ZABBIX_API`. `apply.sh` writes the file when those variables are set; without them it uses the lab defaults `http://198.18.3.70/api_jsonrpc.php` and Admin. Re-run `configure_zabbix.py` (or `deploy-zabbix.sh`) once to create the *ITSI Business Services* host and the dashboard page.

**Demo.** Run `demo-chaos.sh casemgmt-break-app 2`. In Zabbix, the problems on that app server get a Splunk comment within two minutes: *no user impact, 3/4 app servers UP, container stopped in Proxmox, Splunk saw it N s earlier*. Run `break-web` and the Directory App problems are commented *User impact: YES* and raised to Disaster. Once ITSI's health drops, *ITSI: Directory App - major outage* appears in Zabbix.

## Service Operations (correlation, routing, maintenance, status page)

The answer to "alarms are shown but nobody gets alerted": the **Service Operations** app
(`splunk/apps/service_ops`) plus two ITSI correlation searches. Everything is lookup-driven,
so thresholds of *who gets woken up* live in a CSV the customer can own.

```
ITSI service health ─┐                            ┌─ ops space      (business hours)
                     ├─ notables ─ 1 Episode per ─┤─ Pikett space   (nights / weekends / holidays)
Zabbix problems ─────┘   business service         ├─ ticket         (log only, next business day)
                         (ITSI + Zabbix together) └─ suppressed     (maintenance window)
```

**1. Correlation — one Episode per outage.** Both correlation searches tag every notable
with its `business_service` (`dcloud_service_catalog.csv`: ITSI service → business
service; `dcloud_host_service.csv`: Zabbix host → ITSI service). The aggregation policy
**dCloud - Business Service Episodes** groups by it, so `casemgmt-break-app 2` gives *one*
Case Management Episode holding the LOAS node / pool / Case Management health notables **and** the Zabbix
HTTP + agent problems. Zabbix severity maps to ITSI: Disaster→Critical, High→High,
Average→Medium, Warning→Low; a Zabbix recovery is a Normal notable. Severity follows
**business impact**: only the business service's own health (e.g. *Case Management*) raises its
notable to High/Critical — components (a node, the pool) are capped at Medium, so one dead
node of a redundant pool is a ticket at night, while Case Management down pages Pikett.

**2. Routing — severity × tier × period.** The *Episode router* search (every minute) sends
each new or escalated Episode to the targets in `dcloud_routing_policy.csv`:

| Tier 1 (Case Management, Directory App, Network/Datacenter Berlin) | Business hours (Mon–Fri 07–18) | Pikett |
|---|---|---|
| Critical | ops + Pikett | Pikett + ops |
| High | ops | Pikett |
| Medium | ops | ticket (next business day) |
| Low | ticket | ticket |

Tier 2 is one step softer (e.g. High at night → ticket). Business hours are
`dcloud_business_hours.csv` in **Europe/Zurich** time (CET/CEST handled), Swiss holidays
(`dcloud_holidays.csv`) count as Pikett all day. An Episode is notified once per severity
step — if it escalates (Medium → Critical) it is routed again ("escalated from Medium").

**3. Maintenance.** A business service in maintenance is not routed (logged as
*suppressed*) and shows **Maintenance** on the status page. Set it on the *Alert Routing*
dashboard, or — to also put the ITSI services into maintenance so their KPIs go grey:

```bash
sudo -u splunk /opt/splunk/bin/splunk cmd python3 /opt/dcloud-splunk/itsi/itsi_maintenance.py \
  start --service "Case Management" --minutes 30 --reason "Patch app servers"     # ... stop --service "Case Management"
```

**4. Status page for the business** — *Service Operations → Service Status*: one row per
business service (Operational / Degraded performance / Partial outage / Major outage /
Maintenance), with the department that uses it and planned maintenance. Users
**subscribe** (service + email) right on the page; when a service's status changes, the
*Status publisher* notifies its subscribers (Webex `status` space + email). Works for every
role (`leo`, `ben`, ...), not just ITSI users.

**5. Time-based thresholds (ITSI).** Latency and error-rate KPIs (Case Management end-to-end
latency, error rate, failed case writes, App Server Pool error rate, Directory App error
rate, Web response latency) are **stricter during business hours** than at night, via ITSI
time policies (`seed_itsi_demo.py`, `tod=` in the KPI spec) — e.g. Case Management latency 250/800 ms
by day, 500/1500 ms at night. ITSI evaluates the policy in its configured time zone.

**Setup** (after `apply.sh`, with ITSI installed):

```bash
P="sudo -u splunk /opt/splunk/bin/splunk cmd python3 /opt/dcloud-splunk/itsi"
$P/seed_itsi_demo.py --verbose        # services + KPIs (time policies)
$P/seed_itsi_episodes.py --verbose    # Episode policy + ITSI service key map (re-run after every seed_itsi_demo.py)
```

Webex: the default space in `$SPLUNK_HOME/var/lib/dcloud/webex.env` gets everything;
add `WEBEX_WEBHOOK_URL_OPS=`, `WEBEX_WEBHOOK_URL_PIKETT=`, `WEBEX_WEBHOOK_URL_STATUS=`
(or `WEBEX_ROOM_ID_<TARGET>` with the bot token) for separate spaces. Without them
messages go to the default space tagged `[OPS]` / `[PIKETT]` / `[STATUS]`. Every decision
is logged to `index=loc1_notifications` (*Alert Routing* dashboard), credential or not.

**Demo** (≈5 min):
1. *Alert Routing* → force **Pikett**. `casemgmt-break-app 2` → one Case Management Episode collects the
   ITSI node/pool notables and the Zabbix HTTP + agent problems; it is Medium (Case Management still
   serves on 3 nodes) → **ticket**, nobody woken up.
2. `casemgmt-break-db-primary` → Case Management itself goes Critical → same Episode, "escalated from
   Medium" → **Pikett paged**; the status page flips Case Management to **Major outage** and its
   subscribers get the change. (Force **Business hours** and repeat: ops space instead.)
3. Start maintenance for Directory App, `break-web` → Episode logged as *suppressed*,
   status page shows **Maintenance**. `casemgmt-recover`, `recover`, period back to automatic.

## Splunk MCP Server (Claude Desktop)

Splunk ships a first-party **MCP Server** app ([Splunkbase app 7931](https://splunkbase.splunk.com/app/7931))
that exposes an MCP endpoint on the management port (`https://<host>:8089/services/mcp`),
so an MCP client like **Claude Desktop** can search Splunk in plain language.

**Install is opt-in and non-interactive.** Pass your splunk.com creds as **env vars** when
running `apply.sh` (nothing is committed to the repo):

```bash
sudo SPLUNKBASE_USERNAME='you@example.com' SPLUNKBASE_PASSWORD='...' bash /opt/dcloud-splunk/apply.sh
# install more Splunkbase apps too:  SPLUNKBASE_APP_IDS="7931 <id> ..."
```

`lib/splunkbase_install.py` logs in → finds the latest release → downloads → extracts into
`etc/apps/`; the restart in `apply.sh` loads it.

> **HTTP 403 on the download?** Splunkbase requires you to **accept the app's license terms
> once in a browser** first. Log in at
> [splunkbase.splunk.com/app/7931](https://splunkbase.splunk.com/app/7931), click
> **Download**, accept the terms (you can cancel the actual download), then re-run
> `apply.sh`. (No splunk.com entitlement? Host the `.spl` at a URL and use
> `SPLUNK_INSTALL_URLS` instead — see [Install ITSI / ITE-W](#install-itsi--it-essentials-work).)

**Then, per session** (runtime state, so recreate each time): grant the app's MCP
capability to your user/role (or use `admin`), create a **bearer token** (*Settings →
Tokens*), and point Claude Desktop at Splunk. The **Lab Overview → MCP Server & Claude
Desktop** dashboard walks through it and shows whether the app loaded. The
`claude_desktop_config.json` snippet:

```json
{
  "mcpServers": {
    "splunk": {
      "command": "npx",
      "args": ["-y", "mcp-remote",
        "https://198.18.1.124:8089/services/mcp",
        "--header", "Authorization: Bearer <YOUR_TOKEN>"]
    }
  }
}
```

> Caveats: app 7931 is certified for Splunk **8.0–10.2** (this box is **10.4.0** — the
> dashboard's status panel confirms it loaded); for the self-signed cert you may need
> `[mcp] ssl_verify = false` in the app's `mcp.conf`, and Claude Desktop must reach
> `198.18.1.124:8089`.

**Cursor.** Add it to your global `~/.cursor/mcp.json` (keep the token out of the repo).
`mcp-remote` needs `--allow-http` for the plain-HTTP Splunk Web endpoint, and Cursor
must be able to reach `198.18.1.124:8000` (dCloud VPN / workstation):

```json
{
  "mcpServers": {
    "Splunk dCloud MCP": {
      "command": "npx",
      "args": ["-y", "mcp-remote",
        "http://198.18.1.124:8000/en-US/splunkd/__raw/services/mcp", "--allow-http",
        "--header", "Authorization: Bearer <YOUR_TOKEN>"]
    }
  }
}
```

## Customer Example (workshop use cases)

The **Customer Example** app (`splunk/apps/customer_example`) turns nine pain points from a
hospital customer's discovery workshop into ten modern **Dashboard Studio** dashboards, plus
an **Overview**. Everything shows a fictional hospital, **Spital Aarwald**, with realistic
sample data: KPI tiles with sparklines, trend and breakdown charts, gauges, and tables with
real-looking hostnames, IPs, wards and tickets. None of the source systems (DHCP, ISE,
Catalyst Center, NSX, bed management, an LLM gateway, …) exist in this lab, so every search
embeds its data with `| makeresults format=csv` (Splunk 9.1+). Timestamps are computed at
search time, so daytime peaks land on daytime and weekend dips on weekends whenever you demo.

- **Overview** — the ten use cases (click through), data sources per use case, and a
  data source × use case matrix: *what we need in Splunk*.
- **Each use case** — the customer's quote, 4 KPIs, 2–4 visuals, a detail table, and a
  strip of the **data sources needed** to build it for real.

| # | Dashboard | Customer's pain point |
|---|---|---|
| 1 | Medical Device IP Drift | An X-ray unit's reserved IP silently flipped to DHCP; long root-cause hunt. |
| 2 | Database Failover Insight | Redundant DB failed over; nobody could say why. |
| 3 | IoT Fleet Health | IoT is ~99% reactive, run with an external partner. |
| 4 | Network Correlation | No correlation across ISE, DNA (Catalyst Center) and switching. |
| 5 | Environmental Device Health | A label printer failed from rising room temperature. |
| 6 | Microsegmentation Change Impact | One click in NSX and "the other side" stops working. |
| 7 | Bed Occupancy | Occupancy view for the executive board (GL). |
| 8 | Swiss Data Residency | "Cloud is fine if processed in Switzerland" — prove it. |
| 9 | AI Observability & Governance | AI adoption on hold due to uncertainty. |
| 10 | Patient Journey | NEXUS + KISIM: registration → treatment → discharge → invoice, with bed and staff utilization, for the executive board. |

**Edit the generator, not the XML.** The views are generated by
`scripts/build_customer_example.py` (layout, colors, sample data, data-source list):

```bash
python3 scripts/build_customer_example.py   # rewrites splunk/apps/customer_example/.../views/*.xml
```

## Save to GitHub (persisting demo changes)

The lab wipes each session, so anything a customer builds live (e.g. a new dashboard) is
lost unless it's pushed back to the repo. The **Save to GitHub** dashboard does exactly
that: type a **branch name** and click Submit; it commits the running lab apps (including
`local/` changes) to a **new branch off `main`** for you to review and merge.

**How it works.** A dashboard button runs in Splunk's search sandbox, which has **no
outbound network**, so it can't `git push` directly. Instead the dashboard **enqueues** the
request to a KV Store (`git_save_requests`) — a local write — and a **scripted-input
watcher** (`bin/git_push_watcher.py`, runs every 30s in splunkd context, where network
works) drains the queue and runs `bin/labsync.sh <branch> <message>` to create and push the
branch. Status shows on the dashboard within ~30s. Branch names are slugified; a name
collision appends a timestamp (nothing is overwritten).

**Setup — provide a GitHub token.** Pushing needs write access, so create a **fine-grained
PAT** with **Contents: Read and write** on `js-csco/splunk-dcloud`. `apply.sh` **prompts
for it during setup** (never echoed) and stores it (mode 600, owned by the splunk user) at
`$SPLUNK_HOME/var/lib/dcloud/gh.token` — **outside** the app dir, so it's never committed.
Blank at the prompt keeps any existing token. For **unattended** runs:

```bash
# A) env var before apply.sh (skips the prompt):
sudo GITHUB_TOKEN=github_pat_xxx bash /opt/dcloud-splunk/apply.sh
# B) or drop it onto a running box by hand:
sudo mkdir -p /opt/splunk/var/lib/dcloud
printf '%s' 'github_pat_xxx' | sudo tee /opt/splunk/var/lib/dcloud/gh.token >/dev/null
sudo chmod 600 /opt/splunk/var/lib/dcloud/gh.token && sudo chown splunk:splunk /opt/splunk/var/lib/dcloud/gh.token
```

**Test the push logic standalone** (takes a branch name, no dashboard needed):

```bash
sudo -u splunk env SPLUNK_HOME=/opt/splunk bash \
  /opt/splunk/etc/apps/dcloud_lab/bin/labsync.sh added-dashboard "added a dashboard"
```

> Security: the token grants write access and lives on the box for the session; anyone who
> can use the dashboard triggers a push. The dashboard and the request queue are restricted
> to `admin`, and it only ever pushes to a **new branch**, never directly to `main`.

---

# Reference

## Get Data In (ingestion methods)

The **Get Data In** app demonstrates the ways to bring data into Splunk. Pull-based methods
use **scripted inputs** (a script Splunk runs on a schedule, in splunkd's context, so
outbound calls work — unlike the search sandbox).

| Method | How | Status |
|---|---|---|
| Syslog | rsyslog → per-location ports | ✅ live |
| Metrics (host) | UF `collect_host_metrics.sh` → `*_metrics` (key=value events, timechart) every 60s | ✅ live (loc1 always; london/berlin after `install-uf.sh`) |
| File monitor | UF tails `/var/log` → `*_linux` | ✅ live after `install-uf.sh` |
| Processes & services | UF `collect_processes.sh` (all processes, `linux:ps`) + `collect_services.sh` (systemd units, `linux:services`) → `*_linux` | ✅ live after `install-uf.sh` / `install-uf-desktop.sh` / `install-uf-proxmox.sh` |
| REST / API (Proxmox) | UF on ubuntu-berlin polls the local Proxmox API every 60s → `berlin_proxmox` (events) + `berlin_metrics` (metrics) | ✅ live after `install-uf.sh berlin` |
| SSH (Cisco Catalyst) | scripted input SSHes in, runs show commands → `london_network`/`berlin_network` | ✅ live |
| SNMP | Splunk Connect for SNMP (SC4SNMP), dedicated VM → HEC → `berlin_snmp` | ✅ live after `snmp/setup-sc4snmp.sh` |
| SOAP | XML web service | ⏸ parked |

**Processes & services** flow from the same UF: `collect_processes.sh` emits a full
process snapshot (`linux:ps`) every 60s and `collect_services.sh` lists systemd units +
state (`linux:services`) every 5 min, into each host's `*_linux` index (so the RBAC wall
holds). View them in **Infrastructure Monitoring → Processes & Services** (host picker +
filter, running/failed services, process table, CPU-over-time). Install the collectors
with `install-uf.sh <site>` (Ubuntu servers), `install-uf-desktop.sh` (desktop client),
and `install-uf-proxmox.sh` (the **Proxmox host** itself — Debian; run as root, host id
`proxmox-berlin`). The Proxmox host's process list also shows the LXC container processes.

The app also has an **Indexes and Sourcetypes** dashboard (a live `| tstats` table of every
index, its sourcetypes and event counts, RBAC-aware, click-a-row-to-search) and a **Data
Model & Pivot** dashboard (a `DCloudLab` data model — *Lab Events*, *Host Metrics*, *Web
Requests*, *Network*, plus asset fields — so newcomers can build tables/charts in **Pivot**
with no SPL; model in `dcloud_lab/default/data/models/DCloudLab.json`, acceleration off).

**Syslog receivers.** The **Infrastructure Monitoring** app enables one syslog (TCP) port
per location on the indexer so RBAC is preserved — data can only land in its own location's
index (London → 5514 → `london_linux`; Berlin → 5515 → `berlin_linux`; loc1 → 5513 →
`loc1_linux`). `9997` is also enabled for Universal Forwarders. Run
`forward-to-splunk.sh <site>` (Startup steps 2–3) on each Ubuntu box; it configures rsyslog
(built in — no downloads, forwards to the indexer IP so no DNS needed).

**Proxmox REST poller.** Works out of the box using the committed lab creds in
`splunk/apps/get_data_in/bin/proxmox_config.env` (Berlin Proxmox `198.18.3.11`,
`root@pam` / `C1sco12345`, **ticket auth** — no API token needed). Override without editing
the repo via env or `$SPLUNK_HOME/var/lib/dcloud/proxmox.env` (precedence: committed config
→ `var/lib/dcloud/proxmox.env` → env vars):

```bash
export PROXMOX_HOST=198.18.3.11 PROXMOX_USER='root@pam' PROXMOX_PASSWORD='cisco'   # ticket auth
# … or an API token:  export PROXMOX_TOKEN='user@pam!lab=xxxxxxxx-....'
```

**Distributed collection (recommended architecture).** Instead of the indexer reaching
across to Proxmox, a **UF on ubuntu-berlin** pulls the *local* Proxmox API and forwards to
the indexer — "one agent collects everything (files + the local API)". The central poll is
disabled by default (`get_data_in` proxmox input `disabled=1`); `install-uf.sh berlin`
deploys `TA-dcloud-host` plus `TA-dcloud-proxmox` (runs via the host's `python3` since the
UF has no bundled Python). To go back to central polling, set the input `disabled=0` and
skip the UF.

```bash
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/install-uf.sh | sudo bash -s -- berlin
# if the pinned UF version 404s, pass the current URL:
#   ... | sudo SPLUNK_UF_URL='https://download.splunk.com/.../splunkforwarder-XX-Linux-x86_64.tgz' bash -s -- berlin
```

**Change guest state live (API write demo).** `ubuntu/proxmox-guest.py` starts/stops VMs &
containers via the API (ticket auth, nothing to pre-create). Within ~60s the **Running
guests over time** chart on the *REST API — Proxmox* dashboard reflects it; each action also
logs a `proxmox-ctl` syslog event:

```bash
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/proxmox-guest.py | python3 - list
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/ubuntu/proxmox-guest.py | python3 - stop 101
```

**Lab systems & access (throwaway demo creds, also shown on the Lab Info dashboard):**

| System | Location | Address | Access | User / Pass |
|---|---|---|---|---|
| Proxmox | Berlin | 198.18.3.11 (web 8006 / SSH) | Web + SSH | `root` / `C1sco12345` |
| Cisco Cat8kv | London | 198.18.2.32 | SSH | `cisco` / `cisco` |
| Cisco Cat8kv | Berlin | 198.18.3.32 | SSH | `cisco` / `cisco` |

## SNMP via Splunk Connect for SNMP (SC4SNMP)

Real-time SNMP into Splunk the **supported** way. SC4SNMP is a small Docker-Compose stack
(Mongo, Redis, workers, scheduler, a trap receiver and a sender) that **polls** devices
(GET, UDP 161) and **receives traps** (UDP 162), then ships to Splunk over **HEC**. It runs
on a **dedicated VM** (`ubuntu-berlin-snmp`, 198.18.3.52) so it's independent of Proxmox.
SNMP is **RBAC-scoped**: Berlin devices land in `berlin_snmp` (London in `london_snmp` once
routers are added). `apply.sh` enables **HEC** on the Splunk box (port 8088, fixed lab token
→ `berlin_snmp`). Then:

```bash
# 1) enable each device's SNMP agent (community 'dcloud') — Linux hosts:
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/snmp/enable-snmpd.sh | sudo bash
#    (snmp/enable-proxmox-snmpd.sh remains as the Proxmox-only shorthand)
# 2) routers — apply the SNMP lines already in routers/{berlin,london}-cat8kv.txt
#    (snmp-server community dcloud RO + trap host 198.18.3.52). Paste over console/SSH.
# 3) on ubuntu-berlin-snmp (198.18.3.52) — stand up the SC4SNMP Docker stack.
#    Polls 198.18.3.11 (Proxmox), 198.18.3.32 + 198.18.2.32 (routers), 198.18.2.11 (desktop):
curl -fsSL https://raw.githubusercontent.com/js-csco/splunk-dcloud/main/snmp/setup-sc4snmp.sh | sudo -E bash
#    (override the pinned tag with SC4SNMP_REF=vX.Y.Z ; HEC/index default to the lab values)
```

Watch it in **Get Data In → SNMP — Splunk Connect (SC4SNMP)** (index `berlin_snmp`).

> The polled device list is `inventory.csv` in the SC4SNMP `docker_compose` dir (seeded
> from `setup-sc4snmp.sh`; add/remove rows and it re-reads). SC4SNMP's compose layout /
> `.env` keys change between versions, so `setup-sc4snmp.sh` clones the **official** repo and
> only overrides our values (HEC host/token/index, inventory) — on first run, confirm against
> the cloned `docker_compose/.env` of the `SC4SNMP_REF` you pinned.

## Install ITSI / IT Essentials Work

ITSI and **IT Essentials Work (ITE-W, Splunkbase app 5403)** are the **same package** — one
download. With **no ITSI license** it runs as the free **ITE-W** (entities, services, KPIs,
Service Analyzer); add a valid **ITSI license** and the premium features (glass tables,
ML/adaptive thresholding, episode/notable management) unlock — same app, no reinstall.
**Use the 5.0.x line** (5.0.1 is current; supports Splunk **10.2–10.5**, matching this box's
**10.4.0**). The older 4.20 line targets Splunk 9.x — don't use it here.

Per Splunk's docs it installs **only by extracting the `.spl` into `etc/apps`** — **not**
Splunk Web upload, **not** `splunk install app`. The easiest lab path is to host the `.spl`
at a URL and let `apply.sh` fetch + extract it server-side (survives every reset). This
needs no Splunkbase entitlement or terms acceptance:

```bash
sudo SPLUNK_INSTALL_URLS="https://your-host/it-essentials-work_501.spl" \
     ITSI_LICENSE_URL="https://your-host/itsi.lic" \
     bash /opt/dcloud-splunk/apply.sh
```

`ITSI_LICENSE_URL` is **optional** — omit it to run as free ITE-W; add it (or load the
license later via *Settings → Licensing*) to unlock full ITSI. `apply.sh` auto-installs
**OpenJDK 17** when it sees the `itsi` app (Ubuntu 24.04's default Java 21 is unsupported)
and stages the license into `etc/licenses/enterprise` before starting Splunk.
`SPLUNK_INSTALL_URLS` works for any app from a direct URL; `SPLUNKBASE_APP_IDS="5403"` works
instead if your splunk.com account is entitled.

> Prefer not to host a URL? Extract manually on the Splunk box each session (`/tmp` is wiped
> on reset): stop Splunk, `tar -xf it-essentials-work_501.spl -C /opt/splunk/etc/apps`,
> start Splunk, then re-run `apply.sh` for the Java prerequisite. The **Lab Overview → ITSI
> Setup** dashboard has the full checklist.

**ITE-W installs empty.** Once the app is up, populate demo Entities, Services and KPIs —
built from data already flowing in the lab — with the one-time seeder:

```bash
sudo -u splunk /opt/splunk/bin/splunk cmd python3 \
  /opt/dcloud-splunk/itsi/seed_itsi_demo.py --user admin --password C1sco12345 --verbose
```

> Use `splunk cmd python3`, not `/opt/splunk/bin/python3` directly (the latter picks up the
> system OpenSSL and fails to import `ssl`). Best-effort: ITSI's REST schema shifts between
> versions, so `--verbose` prints any rejection to tune `itsi/seed_itsi_demo.py`. KPIs take
> a few scheduled runs to show values.

## ITSI Predictive Analytics (MLTK + PSC)

ITSI's **Predictive Analytics** page (predicts a service's health score 30 min ahead) runs on
the **Machine Learning Toolkit (MLTK)**, which needs its scientific-Python runtime, the
**Python for Scientific Computing (PSC)** add-on. Without them the page errors with *"Failed
to find Python for Scientific Computing Add-on (`Splunk_SA_Scientific_Python_linux_x86_64`)"*.
Install both via the same opt-in Splunkbase path as the MCP server:

```bash
sudo SPLUNKBASE_USERNAME='you@splunk.com' SPLUNKBASE_PASSWORD='...' \
     SPLUNKBASE_APP_IDS="2890 2882" bash /opt/dcloud-splunk/apply.sh
#   2890 = Machine Learning Toolkit   2882 = Python for Scientific Computing (Linux 64-bit)
```

> Verify PSC landed as the **Linux** build (MLTK needs exactly this folder), then confirm the
> runtime works with a one-line `fit`:
> ```bash
> ls /opt/splunk/etc/apps | grep -Ei 'Splunk_ML_Toolkit|Scientific_Python'
> #   want: Splunk_ML_Toolkit  AND  Splunk_SA_Scientific_Python_linux_x86_64
> # in Search:  | makeresults count=20 | streamstats count as x | eval y=x*3+5 | fit LinearRegression y from x
> ```
> Install the MLTK release that supports Splunk **10.4**, plus the PSC version that MLTK
> requires — a mismatched MLTK/PSC pair is the usual reason `listmodels` still fails.
> A 403 on download means the splunk.com account must accept the app's terms once in a browser
> ([2890](https://splunkbase.splunk.com/app/2890) · [2882](https://splunkbase.splunk.com/app/2882)).

**Getting a trained model (the reset-lab catch).** Predictive Analytics only lists a model
once you **train one**, and training reads the service's **historical** health score + KPI
values from `index=itsi_summary` (ITSI wants ~14 days). This lab wipes each session, so that
history — and any trained model — does not persist; on a fresh session training hits
*"insufficient data"*. To make it demoable **now**, backfill synthetic history after seeding
the services, then train:

```bash
sudo -u splunk /opt/splunk/bin/splunk cmd python3 \
  /opt/dcloud-splunk/itsi/seed_predictive_history.py --user admin --password C1sco12345 --days 14
#   preview only:  ... --dry-run    |   one service:  ... --only "Web Service (Berlin)"
```

It reads the real service/KPI keys from the ITSI REST API and streams backdated per-KPI +
aggregate `ServiceHealthScore` rows into `index=itsi_summary`. Then in **ITSI → Predictive
Analytics** pick a service and train/create a model — it now has history to learn from.

> Best-effort and version-sensitive: the exact `itsi_summary` fields ITSI trains on shift
> between versions. If training still says no data, compare the script's fields against a real
> row (`index=itsi_summary is_service_aggregate=1 | head 1`) and adjust — it only appends
> events, nothing destructive. Treat Predictive Analytics as a **concept/architecture** demo
> here (the ML dependency chain and the 30-min-ahead UI), not a guaranteed live-green panel.

## Repo layout

```
bootstrap.sh                  # optional entry point (clone/refresh + hand off)
apply.sh                      # idempotent orchestrator (all the real logic)
config/lab.env                # tunables (paths, repo/branch, app name, creds source)
config/lab_users.csv          # lab users -> roles (demo passwords)
lib/common.sh                 # shared shell helpers (DNS fix, systemd, REST, roles, users)
lib/splunkbase_install.py     # Splunkbase login + download + extract
routers/                      # versioned Cisco Cat8kv baseline configs
snmp/                         # enable-snmpd + SC4SNMP setup
ubuntu/                       # forwarders, containers, chaos + activity generators
webapp/                       # stdlib Python org-chart app (Directory App web tier)
casemgmt/                        # Case Management multi-tier app: node provisioning, app server, PG role agent, UF scripts
zabbix/                       # Zabbix 7.0 server install, API configuration, agent 2 install, Splunk HEC alert script
itsi/                         # ITSI/ITE-W seeders: demo services/KPIs, glass tables, predictive-history backfill
splunk/uf-apps/               # TA-dcloud-host, TA-dcloud-proxmox (Universal Forwarder TAs)
splunk/apps/
  dcloud_lab/                 # "Lab Overview": indexes, dashboards, datamodel, Save-to-GitHub
  get_data_in/                # ingestion-method demos + Proxmox/SSH pollers
  infra_monitoring/           # host metrics, asset config, syslog receivers
  alerts/                     # scheduled alerts + Webex/Proxmox actions
  correlation/                # 2/3-source + Client -> Hypervisor -> App dashboards
  customer_example/           # 10 Dashboard Studio use-case dashboards + overview (generated by scripts/build_customer_example.py)
  itsi_episodes/              # ITSI correlation searches (service health + Zabbix -> notables)
  service_ops/                # Episode router (severity x business hours / Pikett), maintenance, Service Status page
```

> Roles are created via REST at runtime (in `apply.sh`), not from an `authorize.conf` file.

## Environment assumptions

- Cisco dCloud VM, Ubuntu 24.04, Splunk **10.4.0**, systemd-managed (`Splunkd.service`),
  already installed and running.
- Splunk UI at `http://198.18.1.124:8000`, admin login already provisioned.
- The startup command runs as root (or with sudo).

## Roadmap

- [x] Per-location indexes + RBAC (Leo/London, Ben/Berlin, Gary/global; loc1 = infra, global-only)
- [x] Dashboards: Lab Info, Setup Status, Ingestion & Health
- [x] Data onboarding: rsyslog from Ubuntu boxes + Splunk host self-forward (loc1)
- [x] Get Data In app: Proxmox REST, Cisco SSH, "Indexes and Sourcetypes" explorer, methods overview
- [x] Host & infra metrics: UF `collect_host_metrics.sh` + Proxmox metrics → `*_metrics` + dashboard
- [x] UF distributed collection on ubuntu-london & ubuntu-berlin (`install-uf.sh <site>`)
- [x] Alerts: CPU/mem >70% + "forwarder stopped sending" (email + Triggered Alerts + dashboard)
- [x] Asset Configuration: per-location KV Store inventory (RBAC-enforced) + automatic enrichment
- [x] Client → Hypervisor → App correlation: web-app + DB LXCs, in-container UF, reachability probe, correlation dashboard
- [x] Save to GitHub: branch-per-save via KV queue + splunkd-context watcher
- [x] Data model (DCloudLab) + Pivot: point-and-click analytics, RBAC-aware
- [x] Splunk MCP Server: opt-in Splunkbase install at boot + "MCP Server & Claude Desktop" how-to dashboard
- [x] SNMP via SC4SNMP (dedicated VM → HEC → `berlin_snmp`)
- [x] ITSI / ITE-W: install path (URL or Splunkbase), demo seeders, episodes + glass tables
- [x] ITSI Predictive Analytics: MLTK + PSC install path + synthetic `itsi_summary` history backfill so a model can train on a reset lab
- [ ] Real ITSI (premium): heavy on a reset-each-session VM — free ITE-W preferred unless licensed
- [x] Processes & services: full `linux:ps` + `linux:services` (systemd) from every UF incl. a UF on the Proxmox host, with a Processes & Services dashboard
- [x] Customer Example: 10 Dashboard Studio use-case dashboards + overview for a fictional hospital, realistic sample data, data sources per use case
- [ ] SOAP sender (parked)
```
