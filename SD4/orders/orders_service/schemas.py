from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, Field

USER_ID_PATTERN = r"^[A-Za-z0-9_.-]{1,64}$"  # ASCII: безопасно для HTTP-заголовка


class OrderIn(BaseModel):
    amount: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2, examples=["199.90"])]
    description: Annotated[str, Field(min_length=1, max_length=200, examples=["Кружка с гербом"])]


class OrderOut(BaseModel):
    order_id: str
    user_id: str
    amount: str = Field(description="сумма в рублях с копейками, строкой: без ошибок округления")
    description: str
    status: str = Field(description="NEW — оплата идёт, FINISHED — оплачен, CANCELLED — не оплачен")
    failure_reason: str | None = Field(None, description="почему отменён: NO_ACCOUNT или NO_FUNDS")
    created_at: str


class ServiceError(BaseModel):
    error: str
    service: str
    message: str


def format_money(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def to_cents(amount: Decimal) -> int:
    return int(amount * 100)
