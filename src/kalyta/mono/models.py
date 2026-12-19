"""Typed views of monobank personal API payloads."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

CURRENCY_ALPHA = {980: "UAH", 978: "EUR", 840: "USD", 985: "PLN", 826: "GBP"}


class MonoPayloadError(ValueError):
    """A monobank response did not have the expected shape."""


def currency_alpha(code: int) -> str:
    return CURRENCY_ALPHA.get(code, str(code))


def _int(data: Mapping[str, Any], key: str, default: int | None = None) -> int:
    value = data.get(key, default)
    if type(value) is not int:
        raise MonoPayloadError(f"field {key!r} must be an integer")
    return value


def _opt_int(data: Mapping[str, Any], key: str) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if type(value) is not int:
        raise MonoPayloadError(f"field {key!r} must be an integer")
    return value


def _str(data: Mapping[str, Any], key: str, default: str | None = None) -> str:
    value = data.get(key, default)
    if not isinstance(value, str):
        raise MonoPayloadError(f"field {key!r} must be a string")
    return value


def _opt_str(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise MonoPayloadError(f"field {key!r} must be a string")
    return value


@dataclass(frozen=True, slots=True)
class MonoAccount:
    id: str
    currency_code: int
    type: str
    masked_pans: tuple[str, ...]
    iban: str | None
    balance: int = 0
    credit_limit: int = 0

    @property
    def own_balance(self) -> int:
        """Own money on the account: monobank's balance includes the credit limit."""
        return self.balance - self.credit_limit

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> MonoAccount:
        pans = data.get("maskedPan") or []
        if not isinstance(pans, list) or not all(isinstance(p, str) for p in pans):
            raise MonoPayloadError("field 'maskedPan' must be a list of strings")
        return cls(
            id=_str(data, "id"),
            currency_code=_int(data, "currencyCode"),
            type=_str(data, "type", ""),
            masked_pans=tuple(pans),
            iban=_opt_str(data, "iban"),
            balance=_int(data, "balance", 0),
            credit_limit=_int(data, "creditLimit", 0),
        )

    @property
    def display_name(self) -> str:
        parts = [self.type or "account", currency_alpha(self.currency_code)]
        if self.masked_pans:
            parts.append("*" + self.masked_pans[0][-4:])
        elif self.iban:
            parts.append("*" + self.iban[-4:])
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class MonoJar:
    """A savings jar ("банка"); its statement is fetched like an account's."""

    id: str
    title: str
    currency_code: int
    balance: int = 0

    @property
    def own_balance(self) -> int:
        return self.balance

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> MonoJar:
        return cls(
            id=_str(data, "id"),
            title=_str(data, "title", "").strip(),
            currency_code=_int(data, "currencyCode"),
            balance=_int(data, "balance", 0),
        )

    @property
    def display_name(self) -> str:
        return f"Банка «{self.title or self.id[-4:]}»"


@dataclass(frozen=True, slots=True)
class ClientInfo:
    accounts: tuple[MonoAccount, ...]
    jars: tuple[MonoJar, ...]
    webhook_url: str | None


@dataclass(frozen=True, slots=True)
class StatementItem:
    id: str
    time: int
    description: str
    mcc: int | None
    original_mcc: int | None
    hold: bool
    amount: int
    operation_amount: int | None
    currency_code: int
    commission_rate: int
    cashback_amount: int
    balance: int | None
    comment: str | None
    receipt_id: str | None
    invoice_id: str | None
    counter_edrpou: str | None
    counter_iban: str | None
    counter_name: str | None

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> StatementItem:
        if not isinstance(data, Mapping):
            raise MonoPayloadError("statement item must be an object")
        hold = data.get("hold", False)
        if not isinstance(hold, bool):
            raise MonoPayloadError("field 'hold' must be a boolean")
        item_id = _str(data, "id")
        if not item_id:
            raise MonoPayloadError("field 'id' must not be empty")
        return cls(
            id=item_id,
            time=_int(data, "time"),
            description=_str(data, "description", ""),
            mcc=_opt_int(data, "mcc"),
            original_mcc=_opt_int(data, "originalMcc"),
            hold=hold,
            amount=_int(data, "amount"),
            operation_amount=_opt_int(data, "operationAmount"),
            currency_code=_int(data, "currencyCode"),
            commission_rate=_int(data, "commissionRate", 0),
            cashback_amount=_int(data, "cashbackAmount", 0),
            balance=_opt_int(data, "balance"),
            comment=_opt_str(data, "comment"),
            receipt_id=_opt_str(data, "receiptId"),
            invoice_id=_opt_str(data, "invoiceId"),
            counter_edrpou=_opt_str(data, "counterEdrpou"),
            counter_iban=_opt_str(data, "counterIban"),
            counter_name=_opt_str(data, "counterName"),
        )
