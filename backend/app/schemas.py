from datetime import datetime
from decimal import Decimal

from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

SKU_PATTERN = r"^[A-Z]{2,4}-\d{2,4}$"
ORDER_NUMBER_PATTERN = r"^J-\d{4,6}$"
ASSISTANTS = Literal["atencion", "pedidos", "stock", "local", "vendedores", "seguimiento"]


def _no_html(value: str | None) -> str | None:
    """Rechaza nombres con < o >: no hay motivo para tener HTML en estos campos."""
    if value is not None and ("<" in value or ">" in value):
        raise ValueError("No se permiten los caracteres < ni >.")
    return value


def _clean_name(value: str) -> str:
    value = " ".join(value.split())
    if len(value) < 2:
        raise ValueError("El nombre debe tener al menos 2 caracteres.")
    return _no_html(value)


class CustomerCreate(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    phone: str | None = Field(default=None, max_length=40)
    email: str | None = Field(default=None, max_length=255)
    notes: str | None = None


class CustomerRead(CustomerCreate):
    id: int
    active: bool
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class ProductCreate(BaseModel):
    sku: str = Field(min_length=1, max_length=60, pattern=SKU_PATTERN)
    name: str = Field(min_length=2, max_length=180)
    description: str | None = Field(default=None, max_length=2000)
    price: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    stock_quantity: int = Field(default=0, ge=0)
    photo_url: str | None = Field(default=None, max_length=1000)
    min_age: int | None = Field(default=None, ge=0, le=18)
    stock_trust: str = Field(default="al día", pattern="^(al día|manual)$")
    color: str | None = Field(default=None, max_length=20)

    @field_validator("sku", mode="before")
    @classmethod
    def _upper_sku(cls, value):
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        return _clean_name(value)


class ProductRead(BaseModel):
    """Lectura: sin las restricciones de entrada (un dato raro no debe tirar abajo el catálogo)."""
    id: int
    sku: str
    name: str
    description: str | None
    price: Decimal
    stock_quantity: int
    reserved_quantity: int
    photo_url: str | None
    min_age: int | None
    stock_trust: str
    color: str | None
    active: bool
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class TaskCreate(BaseModel):
    title: str = Field(min_length=2, max_length=220)
    description: str | None = Field(default=None, max_length=2000)
    assistant: ASSISTANTS = "local"
    priority: str = Field(default="normal", pattern="^(low|normal|high|urgent)$")
    due_at: datetime | None = None
    seller_name: str | None = Field(default=None, max_length=160)


class TaskRead(BaseModel):
    id: int
    title: str
    description: str | None
    assistant: str
    priority: str
    status: str
    seller_id: int | None = None
    due_at: datetime | None
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class OrderItemCreate(BaseModel):
    sku: str = Field(min_length=1, max_length=60)
    quantity: int = Field(ge=1, le=999)


class OrderCreate(BaseModel):
    """Para clientes de la tienda solo se usan items, fulfillment, gift_wrap y notes:
    el resto lo decide el servidor."""
    order_number: str | None = Field(default=None, max_length=40, pattern=ORDER_NUMBER_PATTERN)
    customer_name: str | None = Field(default=None, min_length=2, max_length=160)
    customer_phone: str | None = Field(default=None, max_length=40)
    items: list[OrderItemCreate] = Field(min_length=1, max_length=50)
    fulfillment: str = Field(default="pickup", pattern="^(pickup|ship)$")
    status: str = Field(default="pend", pattern="^(pend|conf|prep|listo|entr|canc)$")
    availability: str | None = Field(default=None, pattern="^(sinver|reserv|confloc|sinstock)$")
    payment_status: str | None = Field(default=None, pattern="^(sinpagar|comprob|acred)$")
    origin: str | None = Field(default=None, pattern="^(wa|phone|web)$")
    gift_wrap: bool = False
    notes: str | None = Field(default=None, max_length=500)
    seller_name: str | None = Field(default=None, max_length=160)

    @field_validator("customer_name")
    @classmethod
    def _valid_customer(cls, value: str | None) -> str | None:
        return None if value is None else _clean_name(value)


class OrderUpdate(BaseModel):
    status: str | None = Field(default=None, pattern="^(pend|conf|prep|listo|entr|canc)$")
    availability: str | None = Field(default=None, pattern="^(sinver|reserv|confloc|sinstock)$")
    payment_status: str | None = Field(default=None, pattern="^(sinpagar|comprob|acred)$")


class OrderItemRead(BaseModel):
    sku: str
    product_name: str
    quantity: int
    unit_price: Decimal
    subtotal: Decimal


class OrderRead(BaseModel):
    id: int
    order_number: str
    customer_name: str
    seller_name: str | None
    status: str
    fulfillment: str
    availability: str | None
    payment_status: str | None
    origin: str | None
    gift_wrap: bool
    notes: str | None
    total: Decimal
    created_at: datetime
    items: list[OrderItemRead]


class ActivityLogCreate(BaseModel):
    actor_type: str = Field(min_length=2, max_length=30, pattern="^[a-z_]+$")
    action: str = Field(max_length=100, pattern="^[a-z_]+$")
    entity_type: str = Field(default="activity", max_length=60, pattern="^[a-z_]+$")
    details: str | None = Field(default=None, max_length=4000)

class ActivityLogRead(ActivityLogCreate):
    id: int
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=2000)

class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(max_length=30)
    assistant: ASSISTANTS = "atencion"

class ChatResponse(BaseModel):
    reply: str


class TaskUpdate(BaseModel):
    status: str = Field(pattern="^(pending|in_progress|done)$")


class SellerRead(BaseModel):
    id: int
    name: str
    email: str | None
    active: bool
    model_config = ConfigDict(from_attributes=True)

class LoginRequest(BaseModel):
    email: str = Field(max_length=255)
    password: str = Field(max_length=128)
    totp_code: str | None = Field(default=None, max_length=10)

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.strip().lower()

class TokenResponse(BaseModel):
    access_token: str
    token_type: str
    role: str
    name: str

class CustomerRegister(BaseModel):
    name: str = Field(max_length=160)
    email: EmailStr = Field(max_length=255)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        return _clean_name(value)

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.strip().lower()


class PasswordResetWithCode(BaseModel):
    """Olvidé mi contraseña. Un administrador cambia la contraseña solo con su email.
    Clientes y vendedores se prueban con el código de Google Authenticator."""
    email: str = Field(max_length=255)
    totp_code: str | None = Field(default=None, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.strip().lower()


class AdminRegister(CustomerRegister):
    signup_code: str | None = Field(default=None, max_length=128)


class SellerCreate(CustomerRegister):
    phone: str | None = Field(default=None, max_length=40)


class CustomerRegisterResponse(BaseModel):
    name: str
    email: str
    qr_base64: str
    totp_secret: str
    message: str
