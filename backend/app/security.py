import base64
import io
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pyotp
import qrcode
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import Customer, Seller

SECRET_KEY = settings.secret_key
ALGORITHM = "HS256"
# Personal (vendedores y admins): sesión de un turno. Clientes: una semana.
TOKEN_LIFETIME = {
    "admin": timedelta(hours=12),
    "seller": timedelta(hours=12),
    "customer": timedelta(days=7),
}

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login", auto_error=False)


def verify_password(plain_password, hashed_password):
    if not hashed_password:
        return False
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password):
    return pwd_context.hash(password)


def create_access_token(data: dict):
    to_encode = data.copy()
    lifetime = TOKEN_LIFETIME.get(to_encode.get("role"), timedelta(hours=12))
    now = datetime.now(timezone.utc)
    to_encode["iat"] = now
    to_encode["exp"] = now + lifetime
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


# ---------- Quién está llamando ----------

@dataclass
class Principal:
    role: str  # "admin" | "seller" | "customer"
    user: Customer | Seller

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def _unauthorized(detail: str = "Iniciá sesión para continuar.") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


OPEN_PANEL_HEADER = "x-panel-abierto"


def _open_panel_admin(db: Session) -> Seller:
    """Con PANEL_ABIERTO, el panel actúa como el primer administrador (o uno interno sin contraseña)."""
    first_admin = select(Seller).where(Seller.is_admin.is_(True), Seller.active.is_(True)).order_by(Seller.id).limit(1)
    admin = db.scalar(first_admin)
    if admin is None:
        if db.bind.dialect.name == "postgresql":
            # El panel hace varias llamadas a la vez: solo la primera crea el administrador interno.
            db.execute(text("SELECT pg_advisory_xact_lock(44)"))
            admin = db.scalar(first_admin)
        if admin is None:
            admin = Seller(name="Panel abierto", is_admin=True, active=True)  # sin email ni contraseña: no puede ingresar
            db.add(admin)
        db.commit()
        db.refresh(admin)
    return admin


def get_optional_principal(
    request: Request, token: str | None = Depends(oauth2_scheme), db: Session = Depends(get_db)
) -> Principal | None:
    """Devuelve quién llama, o None sin token. Un token inválido o vencido es 401."""
    if not token:
        # Panel abierto: las llamadas del panel principal (las marca con una cabecera) entran
        # como administrador. La tienda y la app de vendedores no la envían y siguen igual.
        # Crear vendedores (/admin/...) sigue exigiendo una sesión real de administrador.
        staff_admin = request.url.path.startswith(f"{settings.api_prefix}/admin/")
        if settings.panel_abierto and not staff_admin and request.headers.get(OPEN_PANEL_HEADER) == "1":
            return Principal(role="admin", user=_open_panel_admin(db))
        return None
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = int(payload["sub"])
        role = payload["role"]
    except (JWTError, KeyError, TypeError, ValueError):
        raise _unauthorized("Tu sesión venció. Volvé a ingresar.")

    if role == "customer":
        user = db.get(Customer, user_id)
        if not user or not user.active:
            raise _unauthorized()
    elif role in ("seller", "admin"):
        user = db.get(Seller, user_id)
        # El rol se vuelve a comprobar contra la base: si le quitan el admin, deja de serlo.
        if not user or not user.active or (role == "admin") != bool(user.is_admin):
            raise _unauthorized()
    else:
        raise _unauthorized()
    return Principal(role=role, user=user)


def require_principal(principal: Principal | None = Depends(get_optional_principal)) -> Principal:
    if principal is None:
        raise _unauthorized()
    return principal


def require_roles(*roles: str):
    """Dependencia: exige sesión con alguno de los roles indicados."""
    def dependency(principal: Principal = Depends(require_principal)) -> Principal:
        if principal.role not in roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No tenés permiso para esta acción.")
        return principal
    return dependency


def require_admin(principal: Principal | None = Depends(get_optional_principal)) -> Seller:
    """Exige un administrador activo. Sin sesión o con otro rol: 401."""
    if principal is None or not principal.is_admin:
        raise _unauthorized("Iniciá sesión como administrador.")
    return principal.user


# ---------- Límite de intentos (fuerza bruta, abuso del chat) ----------

def client_ip(request: Request) -> str:
    # Render agrega la IP real del cliente al final de X-Forwarded-For;
    # los valores anteriores los puede inventar el propio cliente.
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


class RateLimiter:
    """Ventana deslizante en memoria. Alcanza para una sola instancia (plan de Render)."""

    def __init__(self, max_events: int, window_seconds: int):
        self.max_events = max_events
        self.window = window_seconds
        self._events: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque:
        events = self._events[key]
        while events and now - events[0] > self.window:
            events.popleft()
        return events

    def retry_after(self, key: str) -> int:
        """Segundos hasta que se libere un lugar; 0 si no está bloqueado."""
        with self._lock:
            now = time.monotonic()
            events = self._prune(key, now)
            if len(events) < self.max_events:
                return 0
            return max(1, int(self.window - (now - events[0])) + 1)

    def hit(self, key: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._prune(key, now).append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._events.clear()


def too_many(retry_after: int) -> HTTPException:
    minutes = max(1, round(retry_after / 60))
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"Demasiados intentos. Probá de nuevo en {minutes} minuto{'s' if minutes > 1 else ''}.",
        headers={"Retry-After": str(retry_after)},
    )


# ---------- 2FA ----------

def generate_totp_secret():
    return pyotp.random_base32()


def get_totp_uri(secret: str, email: str):
    return pyotp.totp.TOTP(secret).provisioning_uri(name=email, issuer_name="Jugueteria Caballito")


def generate_qr_base64(uri: str):
    qr = qrcode.make(uri)
    buf = io.BytesIO()
    qr.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def verify_totp(secret: str, code: str):
    if not secret or not code:
        return False
    # valid_window=1: acepta el código anterior/siguiente (desfase de reloj o tipeo lento).
    return pyotp.TOTP(secret).verify(code.strip(), valid_window=1)
