# Golden Team: AI deployment agent

An Azure Boards ticket asks for an application; our AI agent reads it, deploys
the Inventaire app with **Terraform then Ansible** through Azure Pipelines, and
answers on the ticket with:

```
FRONT_URL=http://<address>
API_URL=http://<address>:8000
```

If information is missing, it deploys nothing and asks for it, then resumes on its own.

| Folder | Content |
|---|---|
| `agent/` | the AI agent (Python, standard library only): polling, LLM extraction, rules, state machine |
| `infra/bootstrap/` | once per team: Storage Account (Terraform states) + Key Vault |
| `infra/modules/inventaire-app/` | one app = VNet, subnet, NSG, public IP, NIC, VM Standard_D2als_v6 |
| `infra/app/` | root config, one state per app (`apps/<slug>.tfstate`) |
| `ansible/` | PostgreSQL, API (systemd), front + Nginx |
| `policy/terraform/` | the brief's rules as Rego, checked by conftest on every plan before apply (`conftest verify --policy policy/terraform`) |
| `pipelines/` | `deploy.yml`, `destroy.yml`, `ci.yml`, `hello.yml` |
| `tools/` | agent service + sleep-inhibitor guard, dual-laptop runner setup (`tools/install-runner.sh`), final-test preflight (`python3 -m tools.preflight`), Terraform → Ansible bridge, LLM evaluation, ticket timeline (`python3 -m tools.timeline --serve 8765`) |
| `monitoring/` | Prometheus + blackbox exporter + Grafana on the runner laptop (127.0.0.1 only): each deployed app's front and `/health` probed every 30 s, VM CPU/memory/network from Azure Monitor. See [`monitoring/README.md`](monitoring/README.md) |

- Dev environment: `uv sync` (Python 3.12, locked in `uv.lock`), then `uv run pytest` for all tests.
  Without uv, the agent tests still run with `python3 -m unittest discover -s agent/tests -t .`

---

# Application CRUD Inventaire (fournie par les organisateurs)

Backend **FastAPI + PostgreSQL** (psycopg3) et front **statique**.

```
crud-app/
├── backend/
│   ├── app/            main.py (routes), models.py (validation), repository.py (SQL), config.py (env)
│   ├── tests/          pytest (unitaires + intégration PostgreSQL optionnelle)
│   └── requirements.txt / requirements-dev.txt
└── frontend/           index.html, app.js, config.js, style.css
```
