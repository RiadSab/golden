import os

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.repository import InMemoryRepository, PostgresRepository


def _settings(**overrides) -> Settings:
    base = dict(database_url=None, allowed_origins=["*"], app_version="1.0.0", log_level="INFO")
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def repo():
    return InMemoryRepository()


@pytest.fixture
def client(repo):
    with TestClient(create_app(repository=repo, settings=_settings())) as c:
        yield c


def test_health_ok(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": "ok", "version": "1.0.0"}


def test_health_version_from_settings(repo):
    with TestClient(create_app(repository=repo, settings=_settings(app_version="2.0.0"))) as c:
        assert c.get("/health").json()["version"] == "2.0.0"


def test_health_503_when_db_down(client, repo):
    repo.healthy = False
    r = client.get("/health")
    assert r.status_code == 503
    assert r.json()["database"] == "error"


def test_create_and_read(client):
    r = client.post("/api/items", json={"name": "Souris", "quantity": 10, "price": 12.5})
    assert r.status_code == 201
    item = r.json()
    assert item["id"] == 1
    assert item["description"] == ""
    assert item["created_at"] and item["updated_at"]

    assert client.get(f"/api/items/{item['id']}").json()["name"] == "Souris"
    assert len(client.get("/api/items").json()) == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"name": ""},
        {"name": "x" * 101},
        {"name": "ok", "description": "x" * 1001},
        {"name": "ok", "quantity": -1},
        {"name": "ok", "price": -0.01},
        {"name": "ok", "unknown": 1},
    ],
)
def test_create_invalid_422(client, body):
    assert client.post("/api/items", json=body).status_code == 422


def test_put_full_replacement(client):
    created = client.post(
        "/api/items", json={"name": "Clavier", "description": "AZERTY", "quantity": 3, "price": 30}
    ).json()
    r = client.put(f"/api/items/{created['id']}", json={"name": "Clavier v2", "quantity": 5})
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "Clavier v2"
    assert body["description"] == ""  # remplacement complet : défaut réappliqué
    assert body["price"] == 0
    assert body["created_at"] == created["created_at"]


def test_put_404_and_422(client):
    assert client.put("/api/items/999", json={"name": "x"}).status_code == 404
    created = client.post("/api/items", json={"name": "x"}).json()
    assert client.put(f"/api/items/{created['id']}", json={"name": "x", "bad": 1}).status_code == 422


def test_delete(client):
    created = client.post("/api/items", json={"name": "Écran"}).json()
    r = client.delete(f"/api/items/{created['id']}")
    assert r.status_code == 204
    assert r.content == b""
    assert client.get(f"/api/items/{created['id']}").status_code == 404
    assert client.delete(f"/api/items/{created['id']}").status_code == 404


def test_cors_restricted_origin(repo):
    app = create_app(repository=repo, settings=_settings(allowed_origins=["https://front.example"]))
    with TestClient(app) as c:
        ok = c.get("/health", headers={"Origin": "https://front.example"})
        assert ok.headers.get("access-control-allow-origin") == "https://front.example"
        ko = c.get("/health", headers={"Origin": "https://evil.example"})
        assert "access-control-allow-origin" not in ko.headers


def test_missing_database_url_fails_startup():
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        with TestClient(create_app(settings=_settings())):
            pass


# --- Test d'intégration avec un vrai PostgreSQL (lancé seulement si TEST_DATABASE_URL est défini)

@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL non défini")
def test_postgres_crud_roundtrip():
    repo = PostgresRepository(os.environ["TEST_DATABASE_URL"])
    with TestClient(create_app(repository=repo, settings=_settings())) as c:
        assert c.get("/health").status_code == 200
        item = c.post("/api/items", json={"name": "Intégration", "quantity": 1, "price": 9.99}).json()
        assert c.get(f"/api/items/{item['id']}").json()["price"] == 9.99
        updated = c.put(f"/api/items/{item['id']}", json={"name": "Intégration v2"}).json()
        assert updated["updated_at"] >= item["updated_at"]
        assert c.delete(f"/api/items/{item['id']}").status_code == 204
        assert c.get(f"/api/items/{item['id']}").status_code == 404
