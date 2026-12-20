# Monitoring

One Grafana screen on the runner laptop that shows, live:

- **which apps the agent has deployed**, and whether each one works: the front page
  (`FRONT_URL`, HTTP 2xx with an HTML page) and the API (`API_URL/health` must say
  `"database": "ok"`), probed every 30 s from this laptop, like a user would;
- their **uptime** over the chosen period and their **response time**;
- **CPU, free memory and network of each app's VM**, from Azure Monitor.

```mermaid
flowchart LR
    B["Azure Boards<br/>tickets tagged agent:deployed"] -- "read-only, every 30 s" --> T["targets<br/>tools/monitor_targets.py"]
    T -- "apps.json (file_sd)" --> P["Prometheus<br/>127.0.0.1:9090"]
    P -- "/probe" --> X["blackbox exporter<br/>127.0.0.1:9115"]
    X -- "HTTP" --> A["each app VM<br/>FRONT_URL, API_URL/health"]
    G["Grafana<br/>127.0.0.1:3000"] --> P
    G -- "platform metrics" --> M["Azure Monitor<br/>rg-equipe-golden VMs"]
```

Nothing changes in the agent, the pipelines or the VMs: if the monitoring stops,
deployments carry on as before.

## Start

Fill in `.env` (names in `.env.example`):

- `GRAFANA_ADMIN_PASSWORD` (required): **a new password you choose**, for the user
  `admin` of this local Grafana. It exists nowhere else. Grafana stores it at its
  **first** start only: changing `.env` later does not change it (see below).
- `ARM_TENANT_ID`, `ARM_CLIENT_ID`, `ARM_CLIENT_SECRET`, `ARM_SUBSCRIPTION_ID`
  (only for the VM graphs): the team's App Registration, from the **Mon équipe** tab
  of the hackathon platform. The secret can't be read back from the `golden-azure`
  variable group, where it is masked.

Then, from the repository root:

```bash
docker compose -f monitoring/docker-compose.yml --env-file .env up -d
```

Open <http://127.0.0.1:3000> (user `admin`). The dashboard **Golden — applications
et VM** is the home page. The containers restart on their own after a crash or a
reboot (`restart: unless-stopped`). Every `docker compose` command needs
`--env-file .env`, even `logs` and `down`: Compose refuses to run without the
Grafana password.

```bash
docker compose -f monitoring/docker-compose.yml --env-file .env logs -f targets   # which apps are probed
docker compose -f monitoring/docker-compose.yml --env-file .env down              # stop (data kept)
```

Forgot the Grafana password, or changed it in `.env` after the first start? Set it
again (it is asked for, not typed on the command line):

```bash
read -rsp 'New Grafana password: ' p && echo && docker exec golden-monitoring-grafana-1 grafana cli admin reset-admin-password "$p"; unset p
```

## How it fits together

| Piece | What it does |
|---|---|
| `targets` (`tools/monitor_targets.py`, in `python:3.12-slim`) | Every 30 s, lists the tickets tagged `agent:deployed` and takes their URLs from the agent's own `FRONT_URL`/`API_URL` comment (written with the agent's identity, like the agent checks), else from the run's `urls` artifact. Writes them to `apps.json` in Prometheus `file_sd` format. If Azure DevOps can't be read, the previous list is kept. |
| `prometheus` | Turns each app into two probes (`prometheus/prometheus.yml`) and keeps 15 days of history. |
| `blackbox` | Runs the probes (`blackbox/blackbox.yml`). |
| `grafana` | Data sources and the dashboard are files in `grafana/`, loaded at start-up; they can't be changed from the UI. |

## Security and sobriety

- Prometheus, the exporter and Grafana listen on **127.0.0.1 only** (host network,
  explicit listen addresses). Nothing is opened on the laptop or in Azure, and no
  Azure resource is added.
- **Least privilege for secrets:** Compose reads `.env` only to fill in the variables
  named in `docker-compose.yml`. `targets` gets the four `AZDO_*`/`AGENT_IDENTITY_IDS`
  values and nothing else; Grafana gets its password and the `ARM_*` values. The LLM
  key never reaches a container. `.env` is git-ignored.
- `targets` runs on a read-only filesystem and mounts only `agent/` and `tools/`,
  read-only: not the repository root, so not `.env`. Every container drops all Linux
  capabilities and cannot gain new privileges.
- Grafana's calls home are turned off: usage reporting, update checks, the news feed
  and plugin pre-installation. Sign-up and anonymous access are off.
- Images are pinned to exact versions. Container logs are capped at 3 × 10 MB.

**Known limit:** the VM graphs reuse the team's App Registration, the only Azure
identity we have. It can do more than read metrics (it deploys). A read-only identity
(*Monitoring Reader* on `rg-equipe-golden`) would be better; it needs the organizers.
Azure Monitor shows a VM's metrics only while the VM exists, so screenshots for the
report must be taken before the app is destroyed.

## Check it by hand

```bash
curl -s 127.0.0.1:9090/api/v1/targets | python3 -m json.tool | grep -E '"(scrapeUrl|health)"'
curl -s '127.0.0.1:9115/probe?module=http_api_health&target=http://<ip>:8000/health' | grep probe_success
```
