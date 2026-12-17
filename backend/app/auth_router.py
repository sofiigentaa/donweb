import hmac

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import Customer, Seller
from app.schemas import (
    AdminRegister, CustomerRegister, CustomerRegisterResponse, LoginRequest, PasswordResetWithCode,
    SellerCreate, TokenResponse,
)
from app.security import (
    RateLimiter, client_ip, create_access_token, generate_qr_base64, generate_totp_secret,
    get_password_hash, get_totp_uri, require_admin, too_many, verify_password, verify_totp,
)

router = APIRouter()

# Fallos de login: por cuenta (frena la fuerza bruta sobre la contraseña y el 2FA)
# y por IP (frena a quien prueba muchas cuentas).
login_failures_by_account = RateLimiter(max_events=5, window_seconds=15 * 60)
login_failures_by_ip = RateLimiter(max_events=20, window_seconds=15 * 60)
registrations_by_ip = RateLimiter(max_events=10, window_seconds=60 * 60)
admin_signups_by_ip = RateLimiter(max_events=5, window_seconds=60 * 60)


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

    secret = generate_totp_secret()
    customer = Customer(
        name=payload.name,
        email=payload.email,
        password_hash=get_password_hash(payload.password),
        totp_secret=secret,
    )
    db.add(customer)
    db.commit()

    # Sin sesión todavía: primero escanea el QR; el ingreso pide el código de 6 dígitos.
    return {
        "name": customer.name, "email": customer.email,
        "qr_base64": generate_qr_base64(get_totp_uri(secret, customer.email)),
        "totp_secret": secret,
        "message": "Cuenta creada. Escaneá el QR con Google Authenticator y después ingresá.",
    }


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

    # Los administradores ingresan solo con email y contraseña (sin segundo paso),
    # aunque su cuenta conserve un código de Google Authenticator de antes.
    if role == "seller" and user.is_admin:
        role = "admin"

    if role != "admin" and user.totp_secret:
        if not payload.totp_code:
            # Contraseña correcta: no cuenta como fallo, solo falta el código.
            raise HTTPException(status_code=401, detail="2FA_REQUIRED")
        if not verify_totp(user.totp_secret, payload.totp_code):
            fail("Código 2FA inválido")

    login_failures_by_account.reset(account)
    token = create_access_token({"sub": str(user.id), "role": role, "name": user.name})
    return {"access_token": token, "token_type": "bearer", "role": role, "name": user.name}


def _admin_exists(db: Session) -> bool:
    return bool(db.scalar(select(Seller.id).where(Seller.is_admin.is_(True)).limit(1)))


@router.get("/auth/admin/setup", tags=["auth"])
def admin_setup_status(db: Session = Depends(get_db)):
    """Le dice a admin.html si mostrar el registro y si pide código de alta."""
    exists = _admin_exists(db)
    return {"registration_open": not exists or bool(settings.admin_signup_code), "code_required": exists}


@router.post("/auth/admin/register", tags=["auth"])
def register_admin(payload: AdminRegister, request: Request, db: Session = Depends(get_db)):
    ip = client_ip(request)
    if wait := admin_signups_by_ip.retry_after(ip):
        raise too_many(wait)
    admin_signups_by_ip.hit(ip)  # cada intento cuenta: frena la fuerza bruta sobre el código

    if db.bind.dialect.name == "postgresql":
        # Si dos personas se registran a la vez en una base sin admins, solo pasa la primera.
        db.execute(text("SELECT pg_advisory_xact_lock(43)"))
    if _admin_exists(db):
        if not settings.admin_signup_code:
            raise HTTPException(
                status_code=403,
                detail="El registro de administradores está cerrado. Pedile a un administrador que habilite un código de alta.",
            )
        if not payload.signup_code or not hmac.compare_digest(
            payload.signup_code.strip().encode(), settings.admin_signup_code.encode()
        ):
            raise HTTPException(status_code=403, detail="El código de alta no es correcto.")
    if _email_in_use(db, payload.email):
        raise HTTPException(status_code=400, detail="El email ya está registrado")

    admin = Seller(
        name=payload.name, email=payload.email, password_hash=get_password_hash(payload.password),
        is_admin=True, active=True,
    )
    db.add(admin)
    db.commit()
    return {
        "name": admin.name, "email": admin.email,
        "message": "Administrador creado. Ya podés ingresar con tu email y contraseña.",
    }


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


# ---------- Olvidé mi contraseña (con el código de Google Authenticator) ----------

@router.post("/auth/password/reset", tags=["auth"])
def reset_password_with_code(payload: PasswordResetWithCode, request: Request, db: Session = Depends(get_db)):
    """Email + código + contraseña nueva. El código es el de Google Authenticator; para un
    administrador también sirve el código de alta del servidor."""
    ip, account = client_ip(request), payload.email
    wait = max(login_failures_by_account.retry_after(account), login_failures_by_ip.retry_after(ip))
    if wait:
        raise too_many(wait)

    user = db.scalar(select(Seller).where(func.lower(Seller.email) == account, Seller.active.is_(True)))
    if not user:
        user = db.scalar(select(Customer).where(func.lower(Customer.email) == account, Customer.active.is_(True)))
    code = payload.totp_code.strip()
    valid = bool(user and user.totp_secret and verify_totp(user.totp_secret, code))
    # Administradores (ingresan sin Google Authenticator): también vale el código de alta
    # que se define en el servidor (ADMIN_SIGNUP_CODE). Sin esa variable, no hay código.
    if (not valid and isinstance(user, Seller) and user.is_admin and settings.admin_signup_code
            and hmac.compare_digest(code.encode(), settings.admin_signup_code.encode())):
        valid = True
    if not valid:
        # Mismo mensaje exista o no la cuenta; cuenta como intento fallido.
        login_failures_by_account.hit(account)
        login_failures_by_ip.hit(ip)
        raise HTTPException(status_code=401, detail="El email o el código no son correctos.")

    user.password_hash = get_password_hash(payload.new_password)
    db.commit()
    login_failures_by_account.reset(account)
    return {"message": "Listo, ya podés ingresar con tu contraseña nueva.", "email": user.email}
