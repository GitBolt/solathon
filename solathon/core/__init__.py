"""Solathon core primitives."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .base58 import b58decode, b58encode, b58encode_str
    from .compute_budget import (
        COMPUTE_BUDGET_PROGRAM_ID,
        ComputeBudgetProgram,
        request_heap_frame,
        set_compute_unit_limit,
        set_compute_unit_price,
        set_loaded_accounts_data_size_limit,
    )
    from .ed25519 import is_on_curve

_LAZY_EXPORTS: dict[str, str] = {
    "COMPUTE_BUDGET_PROGRAM_ID": ".compute_budget",
    "ComputeBudgetProgram": ".compute_budget",
    "request_heap_frame": ".compute_budget",
    "set_compute_unit_limit": ".compute_budget",
    "set_compute_unit_price": ".compute_budget",
    "set_loaded_accounts_data_size_limit": ".compute_budget",
    "b58decode": ".base58",
    "b58encode": ".base58",
    "b58encode_str": ".base58",
    "is_on_curve": ".ed25519",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_LAZY_EXPORTS})


__all__ = [
    "COMPUTE_BUDGET_PROGRAM_ID",
    "ComputeBudgetProgram",
    "b58decode",
    "b58encode",
    "b58encode_str",
    "is_on_curve",
    "request_heap_frame",
    "set_compute_unit_limit",
    "set_compute_unit_price",
    "set_loaded_accounts_data_size_limit",
]
