"""API CRUD Inventaire : FastAPI + PostgreSQL.

Lancement : uvicorn app.main:app --host 0.0.0.0 --port 8000
"""

import logging
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .config import Settings
from .models import Health, Item, ItemIn
from .repository import ItemRepository, PostgresRepository

log = logging.getLogger("crud-app")


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        stream=sys.stdout,
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        force=True,
    )


def create_app(repository: ItemRepository | None = None, settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    _configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        repo = repository
        if repo is None:
            if not settings.database_url:
                raise RuntimeError("La variable d'environnement DATABASE_URL est obligatoire")
            repo = PostgresRepository(settings.database_url)
        app.state.repo = repo
        log.info("API démarrée, version %s", settings.app_version)
        yield
        repo.close()

    app = FastAPI(title="Inventaire CRUD API", version=settings.app_version, lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type"],
    )

    def repo(request: Request) -> ItemRepository:
        return request.app.state.repo

    def not_found(item_id: int) -> HTTPException:
        return HTTPException(status_code=404, detail=f"Item {item_id} introuvable")

    @app.get("/health", response_model=Health)
    def health(request: Request):
        if repo(request).ping():
            return Health(status="ok", database="ok", version=settings.app_version)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "error", "database": "error", "version": settings.app_version},
        )

    @app.get("/api/items", response_model=list[Item])
    def list_items(request: Request):
        return repo(request).list()

    @app.get("/api/items/{item_id}", response_model=Item)
    def get_item(item_id: int, request: Request):
        item = repo(request).get(item_id)
        if item is None:
            raise not_found(item_id)
        return item

    @app.post("/api/items", response_model=Item, status_code=status.HTTP_201_CREATED)
    def create_item(data: ItemIn, request: Request):
        item = repo(request).create(data)
        log.info("Item %s créé", item.id)
        return item

    @app.put("/api/items/{item_id}", response_model=Item)
    def update_item(item_id: int, data: ItemIn, request: Request):
        item = repo(request).update(item_id, data)
        if item is None:
            raise not_found(item_id)
        log.info("Item %s modifié", item_id)
        return item

    @app.delete("/api/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_item(item_id: int, request: Request):
        if not repo(request).delete(item_id):
            raise not_found(item_id)
        log.info("Item %s supprimé", item_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return app


app = create_app()
