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

## Lancer sur la VM

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
DATABASE_URL=postgresql://user:password@localhost:5432/db \
  .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Aucune unité systemd n'est fournie : c'est aux équipes de l'écrire (via Ansible, avec `EnvironmentFile=`).
La table `items` est créée automatiquement au démarrage (ou à la première requête si la base démarre après l'API).

Le front se configure dans `frontend/config.js` :

```js
window.API_URL = "https://xxx.francecentral.cloudapp.azure.com";
```

## Variables d'environnement

| Variable | Obligatoire | Défaut | Rôle |
|---|---|---|---|
| `DATABASE_URL` | oui | — | `postgresql://user:password@host:5432/db` |
| `ALLOWED_ORIGINS` | non | `*` | Origines CORS autorisées, séparées par des virgules |
| `APP_VERSION` | non | `1.0.0` | Version renvoyée par `/health` |
| `LOG_LEVEL` | non | `INFO` | Niveau de logs (stdout) |

L'application ne lit aucun secret ailleurs que dans ses variables d'environnement.

## Contrat de l'API

| Méthode | Chemin | Succès | Erreurs |
|---|---|---|---|
| GET | `/health` | 200 `{"status":"ok","database":"ok","version":"1.0.0"}` | 503 si la base est injoignable |
| GET | `/api/items` | 200 liste | |
| GET | `/api/items/{id}` | 200 | 404 |
| POST | `/api/items` | 201 | 422 |
| PUT | `/api/items/{id}` | 200 (remplacement complet) | 404, 422 |
| DELETE | `/api/items/{id}` | 204 | 404 |

`Item` : `id` (lecture seule), `name` (1 à 100 car.), `description` (≤ 1000, défaut `""`), `quantity` (entier ≥ 0, défaut 0),
`price` (≥ 0, défaut 0), `created_at` / `updated_at` (ISO 8601, lecture seule). Les champs inconnus sont refusés (422).
Documentation interactive : `/docs`.

## Tests

```bash
cd backend
pip install -r requirements-dev.txt
pytest -q                                                    # unitaires, sans base
TEST_DATABASE_URL=postgresql://... pytest -q -k postgres     # intégration avec un vrai PostgreSQL
```
