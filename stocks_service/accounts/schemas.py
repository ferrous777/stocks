"""Broker observations that must not be silently promoted to ledger cash or trades."""

import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class UnclassifiedCash(BaseModel):
    """A source-labelled cash/currency row whose CORE identity is not established.

    This preserves complete extraction evidence; it contributes neither cash nor buying power.
    Securities with missing basis must still be rejected, not put in this field.
    """
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    security_id: str = Field(min_length=1, max_length=200)
    instrument_type: Literal["cash", "currency"]
    symbol: str | None = None
    quantity: float | None = None
    institution_value: float
    currency: str | None = None
    institution_price_as_of: str | None = Field(default=None,
        description="ISO date or timezone-aware timestamp exactly as reported; no inferred time")

    @field_validator("institution_price_as_of")
    @classmethod
    def aware_timestamp(cls, value):
        if value is not None:
            if len(value) == 10:
                dt.date.fromisoformat(value)
            elif dt.datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is None:
                raise ValueError("institution_price_as_of timestamps must include a timezone")
        return value


class BrokerExecution(BaseModel):
    """A confirmed fill, not a request to trade. Every monetary input is required."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    exec_id: str = Field(min_length=1, max_length=100)
    symbol: str
    side: Literal["buy", "sell", "short", "cover"]
    qty: float = Field(gt=0)
    price: float = Field(gt=0)
    fees: float = Field(ge=0)
    ts: dt.datetime
    source: str = Field(min_length=1, max_length=60)

    @field_validator("ts")
    @classmethod
    def aware_timestamp(cls, value):
        if value.tzinfo is None:
            raise ValueError("ts must include the broker execution timezone; do not infer from notice dates")
        return value
