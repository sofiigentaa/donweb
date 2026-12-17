"""Registro e ingreso: admin (se registra), vendedor (lo crea el admin), cliente (se registra y compra)."""
from decimal import Decimal

import pyotp
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import auth_router
from app.database import Base, get_db
from app.main import app
from app.models import Product, Seller

ADMIN = {"name": "Sofi", "email": "sofi@test.com", "password": "clave-admin-1"}


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    session.add(Product(sku="JT-03", name="Juego de té", price=Decimal("12900"), stock_quantity=6))
    session.commit()
    yield session
    session.close()


@pytest.fixture()
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture()
def signup_code(monkeypatch):
    monkeypatch.setattr(auth_router.settings, "admin_signup_code", "codigo-secreto")


def _register_admin(client, **extra):
    return client.post("/api/v1/auth/admin/register", json={**ADMIN, **extra})


def _login_admin(client, register_response=None, email=ADMIN["email"], password=ADMIN["password"]):
    # Los administradores ingresan solo con email y contraseña.
    return client.post("/api/v1/auth/login", json={"email": email, "password": password})


# ---------- Admin ----------

def test_first_admin_can_register_and_then_log_in_with_password_only(client, db):
    assert client.get("/api/v1/auth/admin/setup").json() == {"registration_open": True, "code_required": False}
    response = _register_admin(client)
    assert response.status_code == 200
    assert "qr_base64" not in response.json() and "totp_secret" not in response.json()
    assert "access_token" not in response.json()  # el registro no inicia sesión
    admin = db.scalar(select(Seller).where(Seller.email == "sofi@test.com"))
    assert admin.is_admin and admin.totp_secret is None

    wrong = client.post("/api/v1/auth/login", json={"email": ADMIN["email"], "password": "otra-clave-1"})
    assert wrong.status_code == 401
    login = _login_admin(client, response)
    assert login.status_code == 200 and login.json()["role"] == "admin"


def test_registration_closes_after_the_first_admin(client):
    _register_admin(client)
    assert client.get("/api/v1/auth/admin/setup").json() == {"registration_open": False, "code_required": True}
    second = client.post("/api/v1/auth/admin/register",
                         json={"name": "Intruso", "email": "intruso@test.com", "password": "clave-larga-1"})
    assert second.status_code == 403


def test_more_admins_need_the_signup_code(client, signup_code):
    _register_admin(client)
    assert client.get("/api/v1/auth/admin/setup").json() == {"registration_open": True, "code_required": True}
    body = {"name": "Nico Admin", "email": "nico.admin@test.com", "password": "clave-larga-1"}
    assert client.post("/api/v1/auth/admin/register", json={**body, "signup_code": "otro"}).status_code == 403
    ok = client.post("/api/v1/auth/admin/register", json={**body, "signup_code": "codigo-secreto"})
    assert ok.status_code == 200


def test_signup_code_attempts_are_limited(client, signup_code):
    _register_admin(client)
    body = {"name": "Intruso", "email": "intruso@test.com", "password": "clave-larga-1", "signup_code": "x"}
    codes = [client.post("/api/v1/auth/admin/register", json=body).status_code for _ in range(5)]
    assert codes[-1] == 429


@pytest.mark.parametrize("bad", [
    {"name": "", "email": "a@test.com", "password": "clave-larga-1"},
    {"name": "Sofi", "email": "no-es-email", "password": "clave-larga-1"},
    {"name": "Sofi", "email": "a@test.com", "password": "corta"},
    {"name": "<b>Sofi</b>", "email": "a@test.com", "password": "clave-larga-1"},
])
def test_admin_registration_validates_fields(client, bad):
    assert client.post("/api/v1/auth/admin/register", json=bad).status_code == 422


def test_admin_email_must_be_unique_across_users(client):
    client.post("/api/v1/auth/register", json={"name": "Paula", "email": "paula@test.com", "password": "clave1234"})
    response = client.post("/api/v1/auth/admin/register",
                           json={"name": "Paula", "email": "PAULA@test.com", "password": "clave-larga-1"})
    assert response.status_code == 400


# ---------- Vendedor (lo crea el admin) ----------

def test_seller_is_created_by_admin_and_logs_in_with_2fa(client, db):
    token = _login_admin(client, _register_admin(client)).json()["access_token"]
    created = client.post("/api/v1/admin/sellers", headers={"Authorization": f"Bearer {token}"},
                          json={"name": "Nico", "email": "nico@test.com", "password": "clave1234"})
    assert created.status_code == 200
    secret = db.scalar(select(Seller).where(Seller.email == "nico@test.com")).totp_secret
    login = client.post("/api/v1/auth/login", json={
        "email": "nico@test.com", "password": "clave1234", "totp_code": pyotp.TOTP(secret).now()})
    assert login.json()["role"] == "seller"


def test_there_is_no_seller_self_registration(client):
    # Un vendedor no se puede crear sin sesión de admin.
    response = client.post("/api/v1/admin/sellers",
                           json={"name": "Nico", "email": "nico@test.com", "password": "clave1234"})
    assert response.status_code == 401


# ---------- Cliente: registro con QR, ingreso con código, compra y ve sus pedidos ----------

def _register_customer(client, name, email, password="clave1234"):
    response = client.post("/api/v1/auth/register", json={"name": name, "email": email, "password": password})
    assert response.status_code == 200
    return response.json()


def _login_customer(client, email, secret, password="clave1234"):
    return client.post("/api/v1/auth/login", json={
        "email": email, "password": password, "totp_code": pyotp.TOTP(secret).now()})


def test_customer_registration_returns_a_qr_and_no_session(client):
    data = _register_customer(client, "Paula", "paula@test.com")
    assert data["qr_base64"] and len(data["totp_secret"]) >= 16
    assert "access_token" not in data


def test_customer_login_asks_for_the_code(client):
    secret = _register_customer(client, "Paula", "paula@test.com")["totp_secret"]
    without = client.post("/api/v1/auth/login", json={"email": "paula@test.com", "password": "clave1234"})
    assert without.status_code == 401 and without.json()["detail"] == "2FA_REQUIRED"
    wrong = client.post("/api/v1/auth/login",
                        json={"email": "paula@test.com", "password": "clave1234", "totp_code": "000000"})
    assert wrong.status_code == 401
    ok = _login_customer(client, "paula@test.com", secret)
    assert ok.status_code == 200 and ok.json()["role"] == "customer"


def test_customer_registers_buys_and_sees_only_their_orders(client):
    paula = _register_customer(client, "Paula", "paula@test.com")
    laura = _register_customer(client, "Laura", "laura@test.com")
    as_paula = {"Authorization": f"Bearer {_login_customer(client, 'paula@test.com', paula['totp_secret']).json()['access_token']}"}
    as_laura = {"Authorization": f"Bearer {_login_customer(client, 'laura@test.com', laura['totp_secret']).json()['access_token']}"}

    order = client.post("/api/v1/orders", headers=as_paula, json={"items": [{"sku": "JT-03", "quantity": 2}]}).json()
    mine = client.get("/api/v1/me/orders", headers=as_paula).json()
    assert [o["order_number"] for o in mine] == [order["order_number"]]
    assert mine[0]["total"] == "25800.00"
    assert client.get("/api/v1/me/orders", headers=as_laura).json() == []


def test_my_orders_requires_a_customer_session(client):
    assert client.get("/api/v1/me/orders").status_code == 401


# ---------- Olvidé mi contraseña: email + código + contraseña nueva ----------

def _reset(client, email, code, new_password="clave-nueva-1"):
    return client.post("/api/v1/auth/password/reset",
                       json={"email": email, "totp_code": code, "new_password": new_password})


def test_customer_resets_password_with_the_code(client):
    secret = _register_customer(client, "Paula", "paula@test.com")["totp_secret"]
    assert _reset(client, "PAULA@test.com", pyotp.TOTP(secret).now()).status_code == 200
    assert _login_customer(client, "paula@test.com", secret, "clave-nueva-1").status_code == 200
    assert _login_customer(client, "paula@test.com", secret, "clave1234").status_code == 401


def test_admin_without_authenticator_cannot_reset_password_with_a_code(client):
    _register_admin(client)
    assert _reset(client, ADMIN["email"], "123456").status_code == 401
    assert _login_admin(client).status_code == 200  # la contraseña original sigue valiendo


def test_wrong_code_does_not_change_the_password_and_is_limited(client):
    secret = _register_customer(client, "Paula", "paula@test.com")["totp_secret"]
    codes = [_reset(client, "paula@test.com", "000000").status_code for _ in range(6)]
    assert codes[:5] == [401] * 5 and codes[5] == 429
    assert _login_customer(client, "paula@test.com", secret).status_code == 429


def test_unknown_email_gets_the_same_answer(client):
    _register_customer(client, "Paula", "paula@test.com")
    unknown = _reset(client, "nadie@test.com", "123456")
    assert unknown.status_code == 401
    assert unknown.json()["detail"] == "El email o el código no son correctos."


def test_new_password_must_be_long_enough(client):
    secret = _register_customer(client, "Paula", "paula@test.com")["totp_secret"]
    assert _reset(client, "paula@test.com", pyotp.TOTP(secret).now(), "corta").status_code == 422


def test_admin_resets_password_with_the_server_code(client, monkeypatch):
    from app.config import settings
    _register_admin(client)
    # Sin código de alta configurado no hay forma de recuperar por código.
    assert _reset(client, ADMIN["email"], "codigo-secreto").status_code == 401
    monkeypatch.setattr(settings, "admin_signup_code", "codigo-secreto")
    assert _reset(client, ADMIN["email"], "otro-codigo").status_code == 401
    assert _reset(client, ADMIN["email"], "codigo-secreto").status_code == 200
    assert _login_admin(client).status_code == 401  # la contraseña anterior ya no vale
    assert _login_admin(client, password="clave-nueva-1").status_code == 200


def test_server_code_does_not_reset_customer_passwords(client, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "admin_signup_code", "codigo-secreto")
    _register_customer(client, "Paula", "paula@test.com")
    assert _reset(client, "paula@test.com", "codigo-secreto").status_code == 401
