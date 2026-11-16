import logging
import re
import unicodedata
from collections import defaultdict
from decimal import Decimal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import (
    ActivityLog, Customer, CustomerOrder, OrderItem, Product, Seller, StockMovement, Task,
)
from app.schemas import (
    ActivityLogCreate, ActivityLogRead, ChatRequest, ChatResponse, CustomerCreate, CustomerRead,
    OrderCreate, OrderRead, OrderUpdate, ProductCreate, ProductRead, SellerRead, TaskCreate,
    TaskRead, TaskUpdate,
)
from app.security import (
    Principal, RateLimiter, client_ip, get_optional_principal, require_roles, too_many,
)

router = APIRouter()
logger = logging.getLogger(__name__)

# Permisos: el panel principal es del administrador; la App Vendedores, de cada vendedor;
# la tienda, de los clientes registrados. Ver el informe de QA (BUG-004 / BUG-007).
admin_only = require_roles("admin")
staff_only = require_roles("admin", "seller")
buyer_only = require_roles("admin", "customer")


def _normalize(text: str) -> str:
    """Minúsculas y sin tildes, para comparar 'muñeca' con 'muneca'."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _available(prod: Product) -> int:
    """Disponible para vender = stock − reservadas."""
    return max(prod.stock_quantity - (prod.reserved_quantity or 0), 0)


# ---------- Clientes (datos personales: solo admin) ----------

@router.get("/customers", response_model=list[CustomerRead], tags=["customers"])
def list_customers(
    q: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    _: Principal = Depends(admin_only),
):
    statement = select(Customer).where(Customer.active.is_(True)).order_by(Customer.name).limit(limit)
    if q:
        statement = statement.where(Customer.name.ilike(f"%{q}%"))
    return db.scalars(statement).all()


@router.post("/customers", response_model=CustomerRead, status_code=status.HTTP_201_CREATED, tags=["customers"])
def create_customer(payload: CustomerCreate, db: Session = Depends(get_db), _: Principal = Depends(admin_only)):
    customer = Customer(**payload.model_dump())
    db.add(customer)
    db.commit()
    db.refresh(customer)
    return customer


# ---------- Productos (lectura pública; alta solo admin) ----------

@router.get("/products", response_model=list[ProductRead], tags=["stock"])
def list_products(
    q: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=100, ge=1, le=300),
    db: Session = Depends(get_db),
):
    products = db.scalars(select(Product).where(Product.active.is_(True)).order_by(Product.name)).all()
    if q and q.strip():
        # Búsqueda sin distinguir tildes ni mayúsculas ('construccion' encuentra 'construcción').
        needle = _normalize(q.strip())
        products = [p for p in products if needle in _normalize(p.name) or needle in _normalize(p.sku)]
    return products[:limit]


@router.post("/products", response_model=ProductRead, status_code=status.HTTP_201_CREATED, tags=["stock"])
def create_product(payload: ProductCreate, db: Session = Depends(get_db), _: Principal = Depends(admin_only)):
    product = Product(**payload.model_dump())
    db.add(product)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="El SKU ya existe.") from exc
    db.refresh(product)
    return product


# ---------- Tareas ----------

_TASK_NEXT = {"pending": "in_progress", "in_progress": "done"}


def _find_seller(db: Session, name: str) -> Seller:
    sellers = db.scalars(
        select(Seller).where(func.lower(Seller.name) == name.strip().lower(), Seller.active.is_(True),
                             Seller.is_admin.is_(False))
    ).all()
    if not sellers:
        raise HTTPException(status_code=422, detail=f"No existe el vendedor '{name}'.")
    if len(sellers) > 1:
        raise HTTPException(status_code=409, detail=f"Hay más de un vendedor llamado '{name}'. Renombrá uno.")
    return sellers[0]


@router.get("/tasks", response_model=list[TaskRead], tags=["tasks"])
def list_tasks(
    status_filter: str = Query(default="pending", alias="status", pattern="^(pending|in_progress|done|all)$"),
    db: Session = Depends(get_db),
    principal: Principal = Depends(staff_only),
):
    statement = select(Task).order_by(Task.created_at.desc()).limit(200)
    if status_filter != "all":
        statement = statement.where(Task.status == status_filter)
    if not principal.is_admin:
        # Cada vendedor ve solo sus tareas (por ID, no por cómo empieza el nombre).
        statement = statement.where(Task.seller_id == principal.user.id)
    return db.scalars(statement).all()


@router.post("/tasks", response_model=TaskRead, status_code=status.HTTP_201_CREATED, tags=["tasks"])
def create_task(payload: TaskCreate, db: Session = Depends(get_db), _: Principal = Depends(admin_only)):
    data = payload.model_dump(exclude={"seller_name"})
    if payload.seller_name:
        data["seller_id"] = _find_seller(db, payload.seller_name).id
    task = Task(**data)
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


@router.patch("/tasks/{task_id}", response_model=TaskRead, tags=["tasks"])
def update_task(
    task_id: int,
    payload: TaskUpdate,
    db: Session = Depends(get_db),
    principal: Principal = Depends(staff_only),
):
    task = db.get(Task, task_id)
    if not task or (not principal.is_admin and task.seller_id != principal.user.id):
        raise HTTPException(status_code=404, detail="Tarea no encontrada")
    if payload.status != task.status and _TASK_NEXT.get(task.status) != payload.status:
        raise HTTPException(
            status_code=409,
            detail=f"No se puede pasar una tarea de '{task.status}' a '{payload.status}'.",
        )
    task.status = payload.status
    db.commit()
    db.refresh(task)
    return task


# ---------- Pedidos ----------

_ORDER_FLOW = ["pend", "conf", "prep", "listo", "entr"]


def _order_to_dict(order: CustomerOrder) -> dict:
    return {
        "id": order.id,
        "order_number": order.order_number,
        "customer_name": order.customer.name,
        "seller_name": order.seller.name if order.seller else None,
        "status": order.status,
        "fulfillment": order.fulfillment,
        "availability": order.availability,
        "payment_status": order.payment_status,
        "origin": order.origin,
        "gift_wrap": order.gift_wrap,
        "notes": order.notes,
        "total": order.total,
        "created_at": order.created_at,
        "items": [
            {
                "sku": item.product.sku,
                "product_name": item.product.name,
                "quantity": item.quantity,
                "unit_price": item.unit_price,
                "subtotal": item.unit_price * item.quantity,
            }
            for item in order.items
        ],
    }


def _next_order_number(db: Session) -> str:
    """Siguiente J-xxxx. Solo mira números J- y los compara como números, no como texto."""
    numbers = db.scalars(select(CustomerOrder.order_number).where(CustomerOrder.order_number.like("J-%"))).all()
    used = [int(n[2:]) for n in numbers if re.fullmatch(r"J-\d+", n)]
    return f"J-{(max(used, default=0) + 1):04d}"


def _least_busy_seller(db: Session) -> Seller | None:
    sellers = db.scalars(
        select(Seller).where(Seller.active.is_(True), Seller.is_admin.is_(False)).order_by(Seller.id)
    ).all()
    if not sellers:
        return None
    open_tasks = dict(
        db.execute(
            select(Task.seller_id, func.count(Task.id))
            .where(Task.assistant == "vendedores", Task.status != "done", Task.seller_id.is_not(None))
            .group_by(Task.seller_id)
        ).all()
    )
    return min(sellers, key=lambda s: open_tasks.get(s.id, 0))


def _resolve_customer(db: Session, name: str, phone: str | None) -> Customer:
    """Pedidos cargados por el personal: mismo nombre y mismo teléfono = mismo cliente."""
    query = select(Customer).where(Customer.name == name, Customer.active.is_(True))
    query = query.where(Customer.phone == phone) if phone else query.where(Customer.phone.is_(None))
    customer = db.scalars(query.order_by(Customer.id)).first()
    if not customer:
        customer = Customer(name=name, phone=phone)
        db.add(customer)
        db.flush()
    return customer


@router.post("/orders", response_model=OrderRead, status_code=status.HTTP_201_CREATED, tags=["orders"])
def create_order(payload: OrderCreate, db: Session = Depends(get_db), principal: Principal = Depends(buyer_only)):
    is_customer = principal.role == "customer"

    # Serializa la generación de números y el descuento de stock entre requests concurrentes.
    if db.bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(42)"))

    # Idempotencia (solo el personal puede proponer un número J-).
    if payload.order_number and not is_customer:
        existing = db.scalar(select(CustomerOrder).where(CustomerOrder.order_number == payload.order_number))
        if existing:
            return _order_to_dict(existing)

    # 1) Sumar cantidades por SKU y validar contra el disponible (stock − reservadas).
    wanted: dict[str, int] = defaultdict(int)
    for item in payload.items:
        wanted[item.sku.strip().upper()] += item.quantity
    products: dict[str, Product] = {}
    for sku, quantity in wanted.items():
        prod = db.scalar(select(Product).where(Product.sku == sku, Product.active.is_(True)).with_for_update())
        if not prod:
            raise HTTPException(status_code=404, detail=f"Producto no encontrado: {sku}")
        if _available(prod) < quantity:
            raise HTTPException(
                status_code=409,
                detail=f"Stock insuficiente de {sku}: hay {_available(prod)} disponibles, se piden {quantity}",
            )
        products[sku] = prod

    # 2) Cliente: el de la sesión en la tienda; nombre + teléfono si lo carga el personal.
    if is_customer:
        customer = principal.user
    else:
        if not payload.customer_name:
            raise HTTPException(status_code=422, detail="Falta el nombre del cliente.")
        customer = _resolve_customer(db, payload.customer_name, payload.customer_phone)

    # 3) Vendedor: el indicado (debe existir) o el que tenga menos tareas abiertas.
    seller = _find_seller(db, payload.seller_name) if payload.seller_name and not is_customer else None
    if seller is None:
        seller = _least_busy_seller(db)

    # 4) Disponibilidad según la confianza del stock: si algo es "manual", hay que verificarlo.
    needs_check = any(p.stock_trust == "manual" for p in products.values())
    computed_availability = "sinver" if needs_check else "confloc"

    order_number = (payload.order_number if payload.order_number and not is_customer
                    else _next_order_number(db))
    total = sum((products[sku].price * qty for sku, qty in wanted.items()), start=Decimal("0.00"))

    order = CustomerOrder(
        order_number=order_number,
        customer_id=customer.id,
        seller_id=seller.id if seller else None,
        # Un cliente no puede fijar estado, pago, disponibilidad ni origen.
        status="pend" if is_customer else payload.status,
        fulfillment=payload.fulfillment,
        availability=computed_availability if is_customer else (payload.availability or computed_availability),
        payment_status="sinpagar" if is_customer else payload.payment_status,
        origin="web" if is_customer else payload.origin,
        gift_wrap=payload.gift_wrap,
        notes=payload.notes,
        total=total,
    )
    db.add(order)
    db.flush()

    if seller:
        db.add(Task(
            title=f"{seller.name}: Preparar un pedido",
            description=order_number,
            assistant="vendedores",
            priority="normal",
            status="pending",
            seller_id=seller.id,
        ))

    for sku, quantity in wanted.items():
        prod = products[sku]
        db.add(OrderItem(order_id=order.id, product_id=prod.id, quantity=quantity, unit_price=prod.price))
        prod.stock_quantity -= quantity
        db.add(StockMovement(product_id=prod.id, quantity_delta=-quantity, reason="order", reference=order_number))

    db.commit()
    db.refresh(order)
    return _order_to_dict(order)


@router.get("/orders", response_model=list[OrderRead], tags=["orders"])
def list_orders(
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
    _: Principal = Depends(admin_only),
):
    rows = db.scalars(select(CustomerOrder).order_by(CustomerOrder.created_at.desc()).limit(limit)).unique().all()
    return [_order_to_dict(o) for o in rows]


@router.get("/me/orders", response_model=list[OrderRead], tags=["orders"])
def my_orders(db: Session = Depends(get_db), principal: Principal = Depends(require_roles("customer"))):
    """Los pedidos del cliente que inició sesión ("Mis pedidos" en la tienda)."""
    rows = db.scalars(
        select(CustomerOrder).where(CustomerOrder.customer_id == principal.user.id)
        .order_by(CustomerOrder.created_at.desc()).limit(100)
    ).all()
    return [_order_to_dict(o) for o in rows]


def _get_visible_order(db: Session, order_number: str, principal: Principal) -> CustomerOrder:
    order = db.scalar(select(CustomerOrder).where(func.upper(CustomerOrder.order_number) == order_number.upper()))
    visible = order is not None and (
        principal.is_admin
        or (principal.role == "seller" and order.seller_id == principal.user.id)
        or (principal.role == "customer" and order.customer_id == principal.user.id)
    )
    if not visible:
        raise HTTPException(status_code=404, detail=f"Pedido no encontrado: {order_number}")
    return order


@router.get("/orders/{order_number}", response_model=OrderRead, tags=["orders"])
def get_order(
    order_number: str,
    db: Session = Depends(get_db),
    principal: Principal = Depends(require_roles("admin", "seller", "customer")),
):
    return _order_to_dict(_get_visible_order(db, order_number, principal))


@router.patch("/orders/{order_number}", response_model=OrderRead, tags=["orders"])
def update_order(
    order_number: str,
    payload: OrderUpdate,
    db: Session = Depends(get_db),
    principal: Principal = Depends(admin_only),
):
    order = _get_visible_order(db, order_number, principal)
    if payload.status and payload.status != order.status:
        if order.status in ("entr", "canc"):
            raise HTTPException(status_code=409, detail="El pedido ya está cerrado.")
        if payload.status != "canc" and (
            _ORDER_FLOW.index(payload.status) < _ORDER_FLOW.index(order.status)
        ):
            raise HTTPException(
                status_code=409,
                detail=f"No se puede volver de '{order.status}' a '{payload.status}'.",
            )
        if payload.status == "canc":
            # Cancelar devuelve las unidades al stock.
            for item in order.items:
                item.product.stock_quantity += item.quantity
                db.add(StockMovement(product_id=item.product_id, quantity_delta=item.quantity,
                                     reason="cancel", reference=order.order_number))
        order.status = payload.status
    if payload.availability:
        order.availability = payload.availability
    if payload.payment_status:
        order.payment_status = payload.payment_status
    db.add(ActivityLog(actor_type="admin", actor_id=principal.user.id, action="order_update",
                       entity_type="order", entity_id=order.id,
                       details=f"{order.order_number}: estado {order.status}"))
    db.commit()
    db.refresh(order)
    return _order_to_dict(order)


# ---------- Historial de actividad (solo admin) ----------

@router.get("/activity-logs", response_model=list[ActivityLogRead], tags=["activity"])
def list_activity_logs(
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    _: Principal = Depends(admin_only),
):
    return db.scalars(select(ActivityLog).order_by(ActivityLog.created_at.desc()).limit(limit)).all()


@router.post("/activity-logs", response_model=ActivityLogRead, status_code=status.HTTP_201_CREATED, tags=["activity"])
def create_activity_log(
    payload: ActivityLogCreate,
    db: Session = Depends(get_db),
    principal: Principal = Depends(admin_only),
):
    log = ActivityLog(**payload.model_dump(), actor_id=principal.user.id)
    db.add(log)
    db.commit()
    db.refresh(log)
    return log


@router.get("/sellers", response_model=list[SellerRead], tags=["sellers"])
def list_sellers(db: Session = Depends(get_db), _: Principal = Depends(admin_only)):
    return db.scalars(
        select(Seller).where(Seller.active.is_(True), Seller.is_admin.is_(False)).order_by(Seller.name)
    ).all()


# ---------- IA (modelo compatible con la API de OpenAI: llama.cpp, Groq, OpenRouter...) ----------

_SKU_RE = re.compile(r"\b[A-Za-z]{2,4}-\d{2,4}\b")
_ORDER_RE = re.compile(r"\b[Jj]-\d{3,6}\b")
_AGE_RE = re.compile(r"\b(\d{1,2})\s*(?:años|anos|año|ano)\b")
_BUDGET_RE = re.compile(
    r"(?:hasta|menos de|m[aá]ximo|presupuesto(?: de)?|no m[aá]s de)\s*\$?\s*([\d][\d\.,]*)\s*(mil|k)?",
)
_STOPWORDS = {
    "stock", "precio", "precios", "tienen", "tenes", "producto", "productos", "cuanto",
    "cuanta", "cuantos", "cuantas", "hay", "del", "los", "las", "una", "unos", "unas",
    "para", "sobre", "quiero", "necesito", "sale", "salen", "cuesta", "cuestan", "vale",
    "valen", "costo", "hola", "buenas", "busco", "tenemos", "algun", "alguna", "algo",
    "regalo", "regalar", "nene", "nena", "chico", "chica", "anos", "hasta", "menos",
    "mas", "pesos", "queda", "quedan", "unidades", "disponible", "disponibles", "como",
    "esta", "estan", "favor", "gracias", "recomendas", "recomendame", "mostrame",
}
_STOCK_WORDS = ("stock", "unidad", "unidades", "disponible", "quedan", "queda")
_PRICE_WORDS = ("precio", "cuanto sale", "cuanto cuesta", "cuesta", "vale", "costo")
_CATALOG_WORDS = (
    "producto", "productos", "tienen", "tenes", "catalogo", "juguete", "juguetes",
    "recomend", "regalo", "regalar", "busco", "stock", "precio", "sale", "cuesta",
)
_LOW_STOCK_WORDS = ("poco stock", "sin stock", "agotad", "reponer", "bajo stock", "se acaba", "faltan")
_PENDING_WORDS = ("pendiente", "pedidos de hoy", "ultimos pedidos", "pedidos abiertos", "por preparar", "en preparacion")
_ACTIVE_ORDER_STATUSES = ("pend", "pending", "conf", "prep", "listo")

_ORDER_STATUS = {
    "pend": "pendiente de confirmar",
    "pending": "pendiente de confirmar",
    "conf": "confirmado",
    "prep": "en preparación",
    "listo": "listo",
    "entr": "entregado",
    "canc": "cancelado",
}

_ASSISTANT_ROLES = {
    "atencion": "Atendés a clientes de la juguetería: recomendás juguetes según edad y presupuesto, "
                "informás precios y disponibilidad, y si el cliente lo pide lo derivás a una persona del local.",
    "pedidos": "Ayudás a armar pedidos: confirmás productos y cantidades, mostrás el total y "
               "pedís confirmación antes de cerrar. Informás el estado de pedidos existentes.",
    "stock": "Controlás precios y unidades: informás stock disponible, avisás qué productos "
             "tienen poco stock o hay que reponer.",
    "local": "Coordinás al equipo del local: pedidos pendientes, qué hay que preparar y quién se encarga.",
    "vendedores": "Coordinás a los vendedores: qué pedidos tienen que preparar o atender y su avance.",
    "seguimiento": "Hacés el seguimiento de los pedidos: avisás a los clientes cuando están listos "
                   "y recordás retiros pendientes.",
}


def _has_any(normalized: str, words: tuple[str, ...]) -> bool:
    return any(word in normalized for word in words)


def _money(value: Decimal) -> str:
    return "$" + f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".").removesuffix(",00")


def _product_fact(prod: Product) -> str:
    fact = (
        f"SKU {prod.sku}: {prod.name}, stock {prod.stock_quantity} unidades, "
        f"precio {_money(prod.price)}"
    )
    if prod.reserved_quantity:
        fact += f", {prod.reserved_quantity} reservadas ({_available(prod)} disponibles para vender)"
    if prod.min_age is not None:
        fact += f", desde {prod.min_age} años"
    if prod.stock_trust and prod.stock_trust != "al día":
        fact += f", stock {prod.stock_trust} (confirmar con el local)"
    return fact + "."


def _order_fact(order: CustomerOrder) -> str:
    items = ", ".join(f"{item.quantity}x {item.product.name}" for item in order.items)
    seller = order.seller.name if order.seller else "sin vendedor"
    status = _ORDER_STATUS.get(order.status, order.status)
    return (
        f"Pedido {order.order_number}: cliente {order.customer.name}, vendedor {seller}, "
        f"estado {status}, total {_money(order.total)}, items: {items or 'sin items'}."
    )


def _parse_budget(normalized: str) -> Decimal | None:
    match = _BUDGET_RE.search(normalized)
    if not match:
        return None
    digits = re.sub(r"[.,]", "", match.group(1))
    if not digits:
        return None
    amount = Decimal(digits)
    if match.group(2):
        amount *= 1000
    return amount


def _search_products(db: Session, normalized: str) -> list[Product]:
    """Busca productos por nombre ignorando tildes y plurales simples."""
    tokens = [
        token for token in re.findall(r"[a-z0-9]{4,}", normalized)
        if token not in _STOPWORDS and not token.isdigit()
    ]
    if not tokens:
        return []
    stems = {token[:-1] if token.endswith("s") else token for token in tokens}
    scored = []
    for prod in db.scalars(select(Product).where(Product.active.is_(True))).all():
        haystack = _normalize(f"{prod.name} {prod.description or ''}")
        score = sum(1 for stem in stems if stem in haystack)
        if score:
            scored.append((-score, prod.name, prod))
    scored.sort(key=lambda item: item[:2])
    return [prod for *_, prod in scored[:8]]


def _order_visible(order: CustomerOrder, principal: Principal | None) -> bool:
    """El chat es público: un pedido solo se muestra al admin, a su vendedor o a su cliente."""
    if principal is None:
        return False
    return (
        principal.is_admin
        or (principal.role == "seller" and order.seller_id == principal.user.id)
        or (principal.role == "customer" and order.customer_id == principal.user.id)
    )


def _find_visible_order(db: Session, number: str, principal: Principal | None) -> CustomerOrder | None:
    order = db.scalar(select(CustomerOrder).where(func.upper(CustomerOrder.order_number) == number))
    return order if order is not None and _order_visible(order, principal) else None


def _build_ai_context(db: Session, text: str, principal: Principal | None = None) -> list[str]:
    """Busca en la base los datos reales que el usuario está consultando."""
    facts: list[str] = []
    normalized = _normalize(text)

    for number in sorted({m.upper() for m in _ORDER_RE.findall(text)}):
        order = _find_visible_order(db, number, principal)
        if order:
            facts.append(_order_fact(order))
        elif principal is None:
            facts.append(f"Para consultar el pedido {number} el cliente tiene que iniciar sesión.")
        else:
            facts.append(f"No hay un pedido {number} asociado a esta cuenta.")

    skus = sorted({m.upper() for m in _SKU_RE.findall(text)} - {n.upper() for n in _ORDER_RE.findall(text)})
    for sku in skus:
        prod = db.scalar(select(Product).where(func.upper(Product.sku) == sku))
        facts.append(_product_fact(prod) if prod else f"No existe un producto con SKU {sku}.")

    if _has_any(normalized, _LOW_STOCK_WORDS):
        low = db.scalars(
            select(Product)
            .where(Product.active.is_(True), Product.stock_quantity - Product.reserved_quantity <= 3)
            .order_by(Product.stock_quantity, Product.name)
            .limit(10)
        ).all()
        facts.append("Productos con poco stock (3 o menos disponibles):" if low else "No hay productos con poco stock.")
        facts.extend(_product_fact(prod) for prod in low)

    if _has_any(normalized, _PENDING_WORDS) and principal is not None and principal.is_admin:
        orders = db.scalars(
            select(CustomerOrder)
            .where(CustomerOrder.status.in_(_ACTIVE_ORDER_STATUSES))
            .order_by(CustomerOrder.created_at.desc())
            .limit(10)
        ).all()
        facts.append(f"Pedidos abiertos: {len(orders)}." if orders else "No hay pedidos abiertos.")
        facts.extend(_order_fact(order) for order in orders)

    age_match = _AGE_RE.search(normalized)
    budget = _parse_budget(normalized)
    wants_catalog = bool(age_match or budget) or _has_any(normalized, _CATALOG_WORDS)

    if not skus and wants_catalog:
        products = _search_products(db, normalized)
        if not products:
            query = select(Product).where(Product.active.is_(True), Product.stock_quantity > 0)
            if age_match:
                age = int(age_match.group(1))
                query = query.where(or_(Product.min_age.is_(None), Product.min_age <= age))
            if budget is not None:
                query = query.where(Product.price <= budget)
            products = db.scalars(query.order_by(Product.name).limit(12)).all()
            if age_match or budget is not None:
                filters = []
                if age_match:
                    filters.append(f"aptos para {age_match.group(1)} años")
                if budget is not None:
                    filters.append(f"hasta {_money(budget)}")
                facts.append(
                    f"Productos {' y '.join(filters)}:" if products
                    else f"No hay productos {' y '.join(filters)} con stock."
                )
        facts.extend(_product_fact(prod) for prod in products)

    return facts


def _direct_reply(db: Session, text: str, principal: Principal | None = None) -> str | None:
    """Respuestas exactas para consultas simples de stock/precio/pedido.

    Evita que el modelo invente cantidades o precios.
    """
    normalized = _normalize(text)
    order_numbers = {number.upper() for number in _ORDER_RE.findall(text)}
    skus = {sku.upper() for sku in _SKU_RE.findall(text)} - order_numbers

    if len(skus) == 1 and not order_numbers:
        sku = next(iter(skus))
        prod = db.scalar(select(Product).where(func.upper(Product.sku) == sku))
        if not prod:
            return f"No encontré un producto con el SKU {sku}. ¿Lo podés revisar?"
        wants_stock = _has_any(normalized, _STOCK_WORDS) or re.search(r"\bhay\b", normalized)
        wants_price = _has_any(normalized, _PRICE_WORDS)
        stock_text = f"tiene {prod.stock_quantity} unidades en stock"
        if prod.reserved_quantity:
            stock_text += f" ({_available(prod)} disponibles, {prod.reserved_quantity} reservadas)"
        if prod.stock_trust and prod.stock_trust != "al día":
            stock_text += f"; el stock está {prod.stock_trust}, conviene confirmarlo con el local"
        if wants_stock and wants_price:
            return f"El {prod.name} (SKU {prod.sku}) {stock_text} y cuesta {_money(prod.price)}."
        if wants_stock:
            return f"El {prod.name} (SKU {prod.sku}) {stock_text}."
        if wants_price:
            return f"El {prod.name} (SKU {prod.sku}) cuesta {_money(prod.price)}."

    if len(order_numbers) == 1 and not skus:
        number = next(iter(order_numbers))
        if principal is None:
            return f"Para ver el estado del pedido {number}, iniciá sesión con la cuenta con la que compraste."
        order = _find_visible_order(db, number, principal)
        if not order:
            return f"No encontré el pedido {number} en tu cuenta. ¿Me confirmás el número?"
        items = ", ".join(f"{item.quantity}x {item.product.name}" for item in order.items)
        status = _ORDER_STATUS.get(order.status, order.status)
        return (
            f"El pedido {order.order_number} de {order.customer.name} está {status}, "
            f"por un total de {_money(order.total)}"
            + (f", con {items}." if items else ".")
        )

    return None


def _facts_fallback(facts: list[str]) -> str:
    """Respuesta armada solo con datos reales cuando el modelo no está disponible."""
    shown = facts[:6]
    reply = "Esto es lo que encontré:\n" + "\n".join(f"• {fact}" for fact in shown)
    if len(facts) > len(shown):
        reply += f"\n… y {len(facts) - len(shown)} más."
    return reply


def _clean_reply(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    return text.strip()


def _chat_history(payload: ChatRequest) -> list[dict[str, str]]:
    """Últimos turnos válidos, alternando y empezando por el usuario."""
    history: list[dict[str, str]] = []
    for msg in payload.messages[-10:]:
        role = msg.role if msg.role in ("user", "assistant") else None
        content = (msg.content or "").strip()[:2000]
        if not role or not content:
            continue
        if history and history[-1]["role"] == role:
            history[-1]["content"] += "\n" + content
        else:
            history.append({"role": role, "content": content})
    while history and history[0]["role"] != "user":
        history.pop(0)
    return history


chat_requests_by_ip = RateLimiter(max_events=20, window_seconds=60)


@router.post("/assistant/chat", response_model=ChatResponse, tags=["ai"])
def chat_with_ai(
    payload: ChatRequest,
    request: Request,
    db: Session = Depends(get_db),
    principal: Principal | None = Depends(get_optional_principal),
):
    ip = client_ip(request)
    if wait := chat_requests_by_ip.retry_after(ip):
        raise too_many(wait)
    chat_requests_by_ip.hit(ip)

    history = _chat_history(payload)
    user_turns = [msg["content"] for msg in history if msg["role"] == "user"]
    if not user_turns:
        return {"reply": "¡Hola! ¿En qué te puedo ayudar?"}
    last_text = user_turns[-1]

    direct = _direct_reply(db, last_text, principal)
    if direct is not None:
        return {"reply": direct}

    facts = _build_ai_context(db, last_text, principal)
    if not facts and len(user_turns) > 1:
        # Preguntas de seguimiento ("¿y cuánto sale?"): usamos el turno anterior.
        facts = _build_ai_context(db, user_turns[-2], principal)

    role = _ASSISTANT_ROLES.get(payload.assistant, _ASSISTANT_ROLES["atencion"])
    system_prompt = (
        f"Sos el asistente '{payload.assistant}' de la juguetería Caballito y Muñequita. {role}\n"
        "Reglas:\n"
        "- Respondé en español rioplatense, amable y concreto (máximo 4 oraciones o una lista corta).\n"
        "- Usá SOLO los datos reales de abajo para precios, stock, edades y pedidos. "
        "Nunca inventes productos, cantidades, precios ni números de pedido.\n"
        "- Si el dato no está, decilo y pedí el SKU, el nombre del producto o el número de pedido.\n"
        "- Si el stock dice 'confirmar con el local', avisalo.\n"
        "- Escribí en texto plano, sin markdown: nada de asteriscos ni numerales. "
        "Para listas usá guiones simples."
    )
    if facts:
        system_prompt += (
            "\n\nDATOS REALES DE LA BASE DE DATOS:\n" + "\n".join(f"- {fact}" for fact in facts)
        )
    else:
        system_prompt += "\n\nNo se encontraron datos para esta consulta en la base."

    request_body: dict = {
        "messages": [{"role": "system", "content": system_prompt}, *history[-6:]],
        "temperature": 0.2,
        "max_tokens": 350,
    }
    if settings.llm_model:
        request_body["model"] = settings.llm_model
        if "gpt-oss" in settings.llm_model:
            # Modelo que razona: poco razonamiento alcanza y deja tokens para la respuesta.
            request_body["reasoning_effort"] = "low"
    headers = {"Authorization": f"Bearer {settings.llm_api_key}"} if settings.llm_api_key else {}

    try:
        with httpx.Client(timeout=settings.llm_timeout) as client:
            response = client.post(
                f"{settings.llama_base_url.rstrip('/')}/chat/completions",
                json=request_body,
                headers=headers,
            )
            response.raise_for_status()
            data = response.json()
        reply = _clean_reply(data["choices"][0]["message"].get("content") or "")
        if reply:
            return {"reply": reply}
    except httpx.TimeoutException:
        logger.warning("El modelo de IA tardó más de %ss", settings.llm_timeout)
    except httpx.HTTPError as exc:
        logger.warning("No se pudo usar el modelo de IA: %s", exc)
    except (KeyError, IndexError, TypeError, ValueError):
        logger.warning("Respuesta inesperada del modelo de IA")

    if facts:
        return {"reply": _facts_fallback(facts)}
    return {
        "reply": "Ahora no puedo procesar consultas abiertas. Pasame el SKU del producto "
                 "o el número de pedido (por ejemplo J-0156) y te doy el dato al instante."
    }
