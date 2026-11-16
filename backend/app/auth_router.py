from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Customer, Seller
from app.schemas import CustomerRegister, CustomerRegisterResponse, LoginRequest, SellerCreate, TokenResponse
from app.security import (
    RateLimiter, client_ip, create_access_token, generate_qr_base64, generate_totp_secret,
    get_password_hash, get_totp_uri, require_admin, too_many, verify_password, verify_totp,
)

router = APIRouter()

# Fallos de login: por cuenta (frena la fuerza bruta distribuida sobre el 2FA)
# y por IP (frena a quien prueba muchas cuentas).
login_failures_by_account = RateLimiter(max_events=5, window_seconds=15 * 60)
login_failures_by_ip = RateLimiter(max_events=20, window_seconds=15 * 60)
registrations_by_ip = RateLimiter(max_events=10, window_seconds=60 * 60)


def _email_in_use(db: Session, email: str) -> bool:
    """Los emails son únicos entre clientes y vendedores, sin distinguir mayúsculas."""
    email = email.lower()
    return bool(
        db.scalar(select(Customer.id).where(func.lower(Customer.email) == email))
        or db.scalar(select(Seller.id).where(func.lower(Seller.email) == email))
    )


@router.post("/auth/register", response_model=CustomerRegisterResponse, tags=["auth"])
def register_customer(payload: CustomerRegister, request: Request, db: Session = Depends(get_db)):
    ip = client_ip(request)
    if wait := registrations_by_ip.retry_after(ip):
        raise too_many(wait)
    if _email_in_use(db, payload.email):
        raise HTTPException(status_code=400, detail="El email ya está registrado")
    registrations_by_ip.hit(ip)

    customer = Customer(
        name=payload.name,
        email=payload.email,
        password_hash=get_password_hash(payload.password),
    )
    db.add(customer)
    db.commit()
    db.refresh(customer)

    # Los clientes no usan 2FA (el login solo lo exige a vendedores y admins).
    token = create_access_token({"sub": str(customer.id), "role": "customer", "name": customer.name})
    return {"access_token": token, "token_type": "bearer", "role": "customer", "name": customer.name}


@router.post("/auth/login", response_model=TokenResponse, tags=["auth"])
def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)):
    ip, account = client_ip(request), payload.email
    wait = max(login_failures_by_account.retry_after(account), login_failures_by_ip.retry_after(ip))
    if wait:
        raise too_many(wait)

    def fail(detail: str):
        login_failures_by_account.hit(account)
        login_failures_by_ip.hit(ip)
        raise HTTPException(status_code=401, detail=detail)

    # El personal tiene prioridad: así una cuenta de cliente nunca tapa a un vendedor.
    user = db.scalar(select(Seller).where(func.lower(Seller.email) == account, Seller.active.is_(True)))
    role = "seller"
    if not user:
        user = db.scalar(select(Customer).where(func.lower(Customer.email) == account, Customer.active.is_(True)))
        role = "customer"

    if not user or not verify_password(payload.password, user.password_hash):
        fail("Email o contraseña incorrectos")

    if role == "seller" and user.is_admin:
        role = "admin"
        if not user.totp_secret:
            raise HTTPException(status_code=403, detail="El administrador no tiene 2FA configurado.")

    if role in ("seller", "admin") and user.totp_secret:
        if not payload.totp_code:
            # Contraseña correcta: no cuenta como fallo, solo falta el código.
            raise HTTPException(status_code=401, detail="2FA_REQUIRED")
        if not verify_totp(user.totp_secret, payload.totp_code):
            fail("Código 2FA inválido")

    login_failures_by_account.reset(account)
    token = create_access_token({"sub": str(user.id), "role": role, "name": user.name})
    return {"access_token": token, "token_type": "bearer", "role": role, "name": user.name}


@router.post("/admin/sellers", tags=["auth"])
def create_seller(
    payload: SellerCreate,
    db: Session = Depends(get_db),
    _admin: Seller = Depends(require_admin),
):
    if _email_in_use(db, payload.email):
        raise HTTPException(status_code=400, detail="El email ya está registrado")
    # Las tareas se muestran por vendedor: dos vendedores con el mismo nombre se confunden.
    if db.scalar(select(Seller.id).where(func.lower(Seller.name) == payload.name.lower())):
        raise HTTPException(status_code=400, detail="Ya existe un vendedor con ese nombre")

    secret = generate_totp_secret()
    seller = Seller(
        name=payload.name, email=payload.email, phone=payload.phone,
        password_hash=get_password_hash(payload.password), totp_secret=secret,
    )
    db.add(seller)
    db.commit()
    db.refresh(seller)

    return {
        "id": seller.id, "name": seller.name, "email": seller.email,
        "qr_base64": generate_qr_base64(get_totp_uri(secret, seller.email)),
        "message": "Vendedor creado. Escaneá el QR con Google Authenticator.",
    }
