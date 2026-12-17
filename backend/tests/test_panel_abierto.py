import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import Seller

PANEL = {"X-Panel-Abierto": "1"}
NEW_SELLER = {"name": "Nuevo", "email": "nuevo@test.com", "password": "clave1234"}


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    app.dependency_overrides[get_db] = lambda: session
    yield session
    app.dependency_overrides.clear()
    session.close()


@pytest.fixture()
def client(db):
    return TestClient(app)


@pytest.fixture()
def open_panel(monkeypatch):
    monkeypatch.setattr(settings, "panel_abierto", True)


def test_panel_is_closed_by_default(client):
    assert client.get("/api/v1/auth/admin/setup").json()["panel_open"] is False
    assert client.get("/api/v1/orders", headers=PANEL).status_code == 401
    assert client.get("/api/v1/customers", headers=PANEL).status_code == 401


def test_open_panel_works_without_login(client, db, open_panel):
    assert client.get("/api/v1/auth/admin/setup").json()["panel_open"] is True
    for path in ("/orders", "/customers", "/tasks?status=all", "/sellers", "/activity-logs?limit=50"):
        assert client.get("/api/v1" + path, headers=PANEL).status_code == 200, path
    # Sin administradores cargados, el panel actúa como uno interno que no puede ingresar.
    internal = db.scalars(select(Seller).where(Seller.is_admin.is_(True))).all()
    assert len(internal) == 1 and internal[0].password_hash is None and internal[0].email is None
    logged = client.post("/api/v1/activity-logs", headers=PANEL,
                         json={"actor_type": "admin", "action": "prueba", "details": "panel abierto"})
    assert logged.status_code == 201


def test_open_panel_does_not_open_the_rest(client, open_panel):
    # Sin la cabecera del panel (tienda, app de vendedores) todo sigue como antes.
    assert client.get("/api/v1/orders").status_code == 401
    assert client.get("/api/v1/customers").status_code == 401
    # Crear vendedores sigue pidiendo una sesión real de administrador.
    assert client.post("/api/v1/admin/sellers", headers=PANEL, json=NEW_SELLER).status_code == 401
