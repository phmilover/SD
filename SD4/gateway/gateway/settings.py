import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    orders_url: str
    payments_url: str
    http_timeout_seconds: float

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            orders_url=os.getenv("ORDERS_URL", "http://localhost:8001"),
            payments_url=os.getenv("PAYMENTS_URL", "http://localhost:8002"),
            http_timeout_seconds=float(os.getenv("HTTP_TIMEOUT_SECONDS", "5")),
        )
