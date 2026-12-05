from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, Field

USER_ID_PATTERN = r"^[A-Za-z0-9_.-]{1,64}$"  # ASCII: безопасно для HTTP-заголовка


class DepositIn(BaseModel):
    amount: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2, examples=["500.00"])]


class AccountOut(BaseModel):
    user_id: str
    balance: str = Field(description="баланс в рублях с копейками, строкой: без ошибок округления")


class ServiceError(BaseModel):
    error: str
    service: str
    message: str


def format_money(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def to_cents(amount: Decimal) -> int:
    return int(amount * 100)
