"""Pure-Python client for Anchor programs, driven by the program's IDL.

Load an IDL, then build instructions and decode accounts, instructions, events and
errors. Both the Anchor 0.30+ IDL format and the older (pre-0.30) format work.

Example:
    >>> from solathon import PublicKey
    >>> from solathon.anchor import Program
    >>> idl = {
    ...     "address": "Fg6PaFpoGXkYsidMpWTK6W2BeZ7FEfcYkg476zPFsLnS",
    ...     "metadata": {"name": "counter", "version": "0.1.0", "spec": "0.1.0"},
    ...     "instructions": [{
    ...         "name": "increment",
    ...         "discriminator": [11, 18, 104, 9, 104, 174, 59, 33],
    ...         "accounts": [{"name": "counter", "writable": True}],
    ...         "args": [{"name": "amount", "type": "u64"}],
    ...     }],
    ... }
    >>> program = Program(idl)
    >>> ix = program.instruction(
    ...     "increment", {"amount": 5}, {"counter": PublicKey.new_unique()}
    ... )
    >>> program.decode_instruction(ix.data)
    DecodedInstruction(name='increment', args={'amount': 5})

How IDL types map to Python values:

=====================  =====================================================
IDL type               Python value
=====================  =====================================================
integers               ``int`` (range checked)
``f32``, ``f64``       ``float``
``bool``, ``string``   ``bool``, ``str``
``pubkey``             ``PublicKey`` (Base58 ``str`` also accepted as input)
``bytes``, ``[u8; N]``  ``bytes`` (a list of ints also accepted as input)
``option<T>``          ``None`` or the value
``vec``, other arrays  ``list``
struct                 ``dict`` with snake_case keys
tuple struct           ``list``
enum, unit variant     ``"Variant"``
enum, struct variant   ``{"Variant": {"field": value}}``
enum, tuple variant    ``{"Variant": [value, ...]}``
=====================  =====================================================
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import struct
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from difflib import get_close_matches
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from .borsh import (
    BorshReader,
    BorshWriter,
    anchor_account_discriminator,
    anchor_event_discriminator,
    anchor_instruction_discriminator,
)
from .core.base58 import b58encode_str
from .core.instructions import AccountMeta, Instruction
from .publickey import PublicKey, PublicKeyLike

if TYPE_CHECKING:
    from .async_client import AsyncClient
    from .client import Client

PROGRAM_METADATA_PROGRAM_ID = PublicKey("ProgM6JCCvbYkfKqJYHePx4xxSUSqJp7rh8Lyv7nk7S")

# sha256("anchor:event")[:8], reversed: prefixes the data of `emit_cpi!` calls.
_EVENT_CPI_TAG = bytes.fromhex("e445a52e51cb9a1d")
# sha256("internal:IdlAccount")[:8]
_IDL_ACCOUNT_DISCRIMINATOR = bytes.fromhex("184662bf3a907b9e")
_MAX_IDL_SIZE = 16 * 1024 * 1024  # Same decompression limit as the Anchor client.
_MAX_ARRAY_LENGTH = _MAX_IDL_SIZE
_MAX_ARRAY_ELEMENTS = 1_048_576
_MAX_ZERO_WIDTH_ELEMENTS = 16

# Only applied to legacy IDLs, which do not record account addresses.
_WELL_KNOWN_ACCOUNTS = {
    "system_program": "11111111111111111111111111111111",
    "token_program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "associated_token_program": "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",
    "rent": "SysvarRent111111111111111111111111111111111",
    "clock": "SysvarC1ock11111111111111111111111111111111",
}

# https://github.com/solana-foundation/anchor/blob/master/lang/error/src/lib.rs
_FRAMEWORK_ERRORS = """
100 InstructionMissing Instruction discriminator not provided.
101 InstructionFallbackNotFound The instruction discriminator did not match any instruction, and no fallback function is defined.
102 InstructionDidNotDeserialize The program could not deserialize the given instruction.
103 InstructionDidNotSerialize The program could not serialize the given instruction.
1000 IdlInstructionStub The program was compiled without idl instructions.
1001 IdlInstructionInvalidProgram The transaction was given an invalid program for the IDL instruction.
1002 IdlAccountNotEmpty IDL account must be empty in order to resize, try closing first.
1500 EventInstructionStub The program was compiled without `event-cpi` feature.
2000 ConstraintMut A mut constraint was violated.
2001 ConstraintHasOne A has one constraint was violated.
2002 ConstraintSigner A signer constraint was violated.
2003 ConstraintRaw A raw constraint was violated.
2004 ConstraintOwner An owner constraint was violated.
2005 ConstraintRentExempt A rent exemption constraint was violated.
2006 ConstraintSeeds A seeds constraint was violated.
2007 ConstraintExecutable An executable constraint was violated.
2008 ConstraintState Deprecated Error, feel free to replace with something else.
2009 ConstraintAssociated An associated constraint was violated.
2010 ConstraintAssociatedInit An associated init constraint was violated.
2011 ConstraintClose A close constraint was violated.
2012 ConstraintAddress An address constraint was violated.
2013 ConstraintZero Expected zero account discriminant.
2014 ConstraintTokenMint A token mint constraint was violated.
2015 ConstraintTokenOwner A token owner constraint was violated.
2016 ConstraintMintMintAuthority A mint mint authority constraint was violated.
2017 ConstraintMintFreezeAuthority A mint freeze authority constraint was violated.
2018 ConstraintMintDecimals A mint decimals constraint was violated.
2019 ConstraintSpace A space constraint was violated.
2020 ConstraintAccountIsNone A required account for the constraint is None.
2021 ConstraintTokenTokenProgram A token account token program constraint was violated.
2022 ConstraintMintTokenProgram A mint token program constraint was violated.
2023 ConstraintAssociatedTokenTokenProgram An associated token account token program constraint was violated.
2024 ConstraintMintGroupPointerExtension A group pointer extension constraint was violated.
2025 ConstraintMintGroupPointerExtensionAuthority A group pointer extension authority constraint was violated.
2026 ConstraintMintGroupPointerExtensionGroupAddress A group pointer extension group address constraint was violated.
2027 ConstraintMintGroupMemberPointerExtension A group member pointer extension constraint was violated.
2028 ConstraintMintGroupMemberPointerExtensionAuthority A group member pointer extension authority constraint was violated.
2029 ConstraintMintGroupMemberPointerExtensionMemberAddress A group member pointer extension member address constraint was violated.
2030 ConstraintMintMetadataPointerExtension A metadata pointer extension constraint was violated.
2031 ConstraintMintMetadataPointerExtensionAuthority A metadata pointer extension authority constraint was violated.
2032 ConstraintMintMetadataPointerExtensionMetadataAddress A metadata pointer extension metadata address constraint was violated.
2033 ConstraintMintCloseAuthorityExtension A close authority extension constraint was violated.
2034 ConstraintMintCloseAuthorityExtensionAuthority A close authority extension authority constraint was violated.
2035 ConstraintMintPermanentDelegateExtension A permanent delegate extension constraint was violated.
2036 ConstraintMintPermanentDelegateExtensionDelegate A permanent delegate extension delegate constraint was violated.
2037 ConstraintMintTransferHookExtension A transfer hook extension constraint was violated.
2038 ConstraintMintTransferHookExtensionAuthority A transfer hook extension authority constraint was violated.
2039 ConstraintMintTransferHookExtensionProgramId A transfer hook extension transfer hook program id constraint was violated.
2040 ConstraintDuplicateMutableAccount A duplicate mutable account constraint was violated.
2041 AccountAlreadyMigrated Account is already migrated.
2042 AccountNotMigrated Account must be migrated before exiting.
2043 ConstraintMintPausableExtension A pausable extension constraint was violated.
2044 ConstraintMintPausableAuthority A pausable extension authority constraint was violated.
2500 RequireViolated A require expression was violated.
2501 RequireEqViolated A require_eq expression was violated.
2502 RequireKeysEqViolated A require_keys_eq expression was violated.
2503 RequireNeqViolated A require_neq expression was violated.
2504 RequireKeysNeqViolated A require_keys_neq expression was violated.
2505 RequireGtViolated A require_gt expression was violated.
2506 RequireGteViolated A require_gte expression was violated.
3000 AccountDiscriminatorAlreadySet The account discriminator was already set on this account.
3001 AccountDiscriminatorNotFound The account data is too small to contain a discriminator.
3002 AccountDiscriminatorMismatch Account discriminator did not match what was expected.
3003 AccountDidNotDeserialize Failed to deserialize the account because the account data may be too small for the expected type.
3004 AccountDidNotSerialize Failed to serialize the account because the account may be too small to hold the data.
3005 AccountNotEnoughKeys Not enough account keys given to the instruction.
3006 AccountNotMutable The given account is not mutable.
3007 AccountOwnedByWrongProgram The given account is owned by a different program than expected.
3008 InvalidProgramId Program ID was not as expected.
3009 InvalidProgramExecutable Program account is not executable.
3010 AccountNotSigner The given account did not sign.
3011 AccountNotSystemOwned The given account is not owned by the system program.
3012 AccountNotInitialized The program expected this account to be already initialized.
3013 AccountNotProgramData The given account is not a program data account.
3014 AccountNotAssociatedTokenAccount The given account is not the associated token account.
3015 AccountSysvarMismatch The given public key does not match the required sysvar.
3016 AccountReallocExceedsLimit The account reallocation exceeds the MAX_PERMITTED_DATA_INCREASE limit.
3017 AccountDuplicateReallocs The account was duplicated for more than one reallocation.
4100 DeclaredProgramIdMismatch The declared program id does not match the actual program id.
4101 TryingToInitPayerAsProgramAccount You cannot/should not initialize the payer account as a program account.
4102 InvalidNumericConversion The program could not perform the numeric conversion, out of range integral type conversion attempted.
5000 Deprecated The API being used is deprecated and should no longer be used.
"""


class DecodedInstruction(NamedTuple):
    """An instruction decoded by `Program.decode_instruction`.

    Example:
        >>> name, args = DecodedInstruction("increment", {"amount": 5})
    """

    name: str
    args: dict[str, Any]


class DecodedAccount(NamedTuple):
    """An account decoded by `Program.decode_account_any`.

    Example:
        >>> name, data = DecodedAccount("Counter", {"count": 5})
    """

    name: str
    data: Any


class Event(NamedTuple):
    """An event decoded by `Program.decode_events` or `Program.decode_event`.

    Example:
        >>> Event("Incremented", {"count": 5}).data["count"]
        5
    """

    name: str
    data: Any


class ErrorInfo(NamedTuple):
    """A program error code explained: its number, name and message.

    Example:
        >>> ErrorInfo(6000, "Unauthorized", "You are not the owner").name
        'Unauthorized'
    """

    code: int
    name: str
    message: str


@dataclass(frozen=True, slots=True)
class Some:
    """Explicit wrapper for a present inner value in a nested ``option``."""

    value: Any


# --------------------------------------------------------------------------
# Names and error helpers
# --------------------------------------------------------------------------


def _snake(name: str) -> str:
    """Convert camelCase to snake_case the way Anchor does (``swapV2`` -> ``swap_v2``)."""
    if name.islower():
        return name
    name = re.sub(r"([a-z][0-9]*)([A-Z])", r"\1_\2", name)
    return re.sub(r"([A-Z][A-Z0-9]*)([A-Z][a-z])", r"\1_\2", name).lower()


def _snake_path(path: str) -> str:
    return ".".join(_snake(part) for part in path.split("."))


def _suggest(name: object, known: Iterable[str]) -> str:
    known = list(known)
    close = get_close_matches(_snake(str(name)), [_snake(k) for k in known], n=3)
    matches = [k for k in known if _snake(k) in close]
    hint = f" Did you mean {' or '.join(map(repr, matches))}?" if matches else ""
    return f"{hint} Expected one of: {', '.join(known) or '(none)'}."


def _lookup(table: Mapping[str, Any], name: str, kind: str) -> str:
    """Return the key of ``table`` matching ``name`` in any casing."""
    if name in table:
        return name
    if isinstance(name, str):
        wanted = _snake(name)
        for key in table:
            if _snake(key) == wanted:
                return key
    raise ValueError(f"Unknown {kind} {name!r}.{_suggest(name, table)}")


class _PathError(ValueError):
    """A bad value, located by its path inside the encoded or decoded structure."""

    def __init__(self, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"{path.lstrip('.')}: {reason}" if path else reason)


def _located(step: str, error: Exception) -> _PathError:
    if isinstance(error, _PathError):
        return _PathError(step + error.path, error.reason)
    return _PathError(step, str(error))


def _wrong_type(expected: str, value: object) -> ValueError:
    shown = repr(value)
    if len(shown) > 60:
        shown = shown[:57] + "..."
    return ValueError(f"expected {expected}, got {type(value).__name__} {shown}")


# --------------------------------------------------------------------------
# IDL normalization: legacy (pre-0.30) IDLs are rewritten to the 0.30+ shape
# --------------------------------------------------------------------------


def _normalize_discriminator(raw: Any, what: str) -> list[int]:
    if not isinstance(raw, (list, tuple, bytes, bytearray)):
        raise ValueError(f"{what}: 'discriminator' must be a list of bytes")
    result = list(raw)
    for byte in result:
        if type(byte) is not int or not 0 <= byte <= 255:
            raise ValueError(f"{what}: invalid discriminator byte {byte!r}")
    return result


def _normalize_type(ty: Any) -> Any:
    if isinstance(ty, str):
        return "pubkey" if ty == "publicKey" else ty
    if not isinstance(ty, Mapping) or len(ty) != 1:
        raise ValueError(f"Invalid IDL type: {ty!r}")
    kind, inner = next(iter(ty.items()))
    if kind in ("option", "coption", "vec"):
        return {kind: _normalize_type(inner)}
    if kind == "array":
        if not isinstance(inner, (list, tuple)) or len(inner) != 2:
            raise ValueError(f"Invalid IDL array type: {ty!r}")
        return {"array": [_normalize_type(inner[0]), inner[1]]}
    if kind == "genericLenArray":
        if not isinstance(inner, (list, tuple)) or len(inner) != 2:
            raise ValueError(f"Invalid IDL genericLenArray type: {ty!r}")
        return {"array": [_normalize_type(inner[0]), {"generic": inner[1]}]}
    if kind == "generic":
        if not isinstance(inner, str):
            raise ValueError(f"Invalid IDL generic type: {ty!r}")
        return {"generic": inner}
    if kind == "defined":
        if isinstance(inner, str):
            return {"defined": {"name": inner}}
        if not isinstance(inner, Mapping) or not isinstance(inner.get("name"), str):
            raise ValueError(f"Invalid IDL defined type: {ty!r}")
        raw_generics = inner.get("generics")
        if raw_generics is not None and not isinstance(raw_generics, list):
            raise ValueError(f"Invalid IDL defined generics: {ty!r}")
        generics = []
        for arg in raw_generics or []:
            if not isinstance(arg, Mapping):
                raise ValueError(f"Invalid IDL generic argument: {arg!r}")
            generics.append(
                {**arg, "type": _normalize_type(arg["type"])}
                if "type" in arg
                else dict(arg)
            )
        return {"defined": {"name": inner["name"], "generics": generics}}
    if kind == "definedWithTypeArgs":
        if (
            not isinstance(inner, Mapping)
            or not isinstance(inner.get("name"), str)
            or not isinstance(inner.get("args"), list)
        ):
            raise ValueError(f"Invalid IDL definedWithTypeArgs type: {ty!r}")
        generics = []
        for arg in inner["args"]:
            if not isinstance(arg, Mapping):
                raise ValueError(f"Invalid IDL generic argument: {arg!r}")
            if "value" in arg:
                generics.append({"kind": "const", "value": arg["value"]})
            else:
                arg_type = arg["type"] if "type" in arg else arg
                generics.append({"kind": "type", "type": _normalize_type(arg_type)})
        return {"defined": {"name": inner["name"], "generics": generics}}
    return dict(ty)


def _normalize_fields(fields: Any, context: str = "fields") -> list[Any]:
    if fields is None:
        return []
    if not isinstance(fields, list):
        raise ValueError(f"IDL {context}: expected a list, got {type(fields).__name__}")
    if not fields:
        return []
    if isinstance(fields[0], Mapping) and "name" in fields[0]:
        names: list[str] = []
        normalized = []
        for field in fields:
            if not isinstance(field, Mapping) or not isinstance(field.get("name"), str):
                raise ValueError(
                    f"IDL {context}: field must be a mapping with a string 'name'"
                )
            if "type" not in field:
                raise ValueError(
                    f"IDL {context}: field {field['name']!r} has no 'type'"
                )
            # Real IDLs do repeat names: `_padding` and `padding` both become "padding".
            base = name = _snake(field["name"])
            count = 1
            while name in names:
                count += 1
                name = f"{base}_{count}"
            names.append(name)
            normalized.append(
                {**field, "name": name, "type": _normalize_type(field["type"])}
            )
        return normalized
    return [_normalize_type(ty) for ty in fields]  # Tuple fields.


def _normalize_typedef(typedef: Any) -> dict[str, Any]:
    if not isinstance(typedef, Mapping) or not isinstance(typedef.get("name"), str):
        raise ValueError(
            f"IDL type entry must be a mapping with a string 'name': {typedef!r}"
        )
    tname = typedef["name"]
    raw_body = typedef.get("type")
    if not isinstance(raw_body, Mapping):
        raise ValueError(f"IDL type {tname!r}: 'type' must be a mapping")
    body = dict(raw_body)
    kind = body.get("kind")
    if kind == "struct":
        body["fields"] = _normalize_fields(body.get("fields"), f"struct {tname!r}")
    elif kind == "enum":
        raw_variants = body.get("variants")
        if not isinstance(raw_variants, list):
            raise ValueError(f"IDL enum {tname!r}: 'variants' must be a list")
        variants = []
        for variant in raw_variants:
            if not isinstance(variant, Mapping) or not isinstance(
                variant.get("name"), str
            ):
                raise ValueError(
                    f"IDL enum {tname!r}: variant must be a mapping with a string 'name'"
                )
            variants.append(
                {
                    **variant,
                    "fields": _normalize_fields(
                        variant.get("fields"),
                        f"enum {tname!r} variant {variant['name']!r}",
                    ),
                }
            )
        body["variants"] = variants
    elif kind in ("type", "alias"):
        if "alias" in body:
            alias = body["alias"]
        elif "value" in body:
            alias = body["value"]
        else:
            raise ValueError(f"IDL type alias {tname!r}: missing 'alias'")
        body = {"kind": "type", "alias": _normalize_type(alias)}
    else:
        raise ValueError(f"IDL type {tname!r}: unsupported kind {kind!r}")
    raw_generics = typedef.get("generics")
    if raw_generics is not None and not isinstance(raw_generics, list):
        raise ValueError(f"IDL type {tname!r}: 'generics' must be a list")
    generics = []
    for generic in raw_generics or []:
        if isinstance(generic, str):
            generics.append({"kind": "type", "name": generic})
        elif isinstance(generic, Mapping) and isinstance(generic.get("name"), str):
            generics.append(dict(generic))
        else:
            raise ValueError(f"IDL type {tname!r}: invalid generic {generic!r}")
    return {**typedef, "generics": generics, "type": body}


def _normalize_seed(seed: Any) -> dict[str, Any]:
    if not isinstance(seed, Mapping) or not isinstance(seed.get("kind"), str):
        raise ValueError(f"Invalid IDL PDA seed: {seed!r}")
    seed = dict(seed)
    kind = seed["kind"]
    if kind in ("arg", "account"):
        if not isinstance(seed.get("path"), str):
            raise ValueError(f"IDL PDA {kind} seed missing string 'path': {seed!r}")
    elif kind == "const":
        if "value" not in seed:
            raise ValueError(f"IDL PDA const seed missing 'value': {seed!r}")
    if "path" in seed:
        if not isinstance(seed["path"], str):
            raise ValueError(f"IDL PDA seed 'path' must be a string: {seed!r}")
        seed["path"] = _snake_path(seed["path"])
    if "type" in seed:
        seed["type"] = _normalize_type(seed["type"])
    return seed


def _account_flag(item: Mapping[str, Any], name: str, modern: str, legacy: str) -> bool:
    has_modern = modern in item
    has_legacy = legacy in item
    if has_modern and type(item[modern]) is not bool:
        raise ValueError(f"IDL account {name!r}: {modern!r} must be a bool")
    if has_legacy and type(item[legacy]) is not bool:
        raise ValueError(f"IDL account {name!r}: {legacy!r} must be a bool")
    if has_modern and has_legacy and item[modern] != item[legacy]:
        raise ValueError(
            f"IDL account {name!r}: contradictory {modern!r} and {legacy!r}"
        )
    if has_modern:
        return bool(item[modern])
    if has_legacy:
        return bool(item[legacy])
    return False


def _normalize_account_item(item: Any) -> dict[str, Any]:
    if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
        raise ValueError(
            f"IDL account entry must be a mapping with a string 'name': {item!r}"
        )
    name = _snake(item["name"])
    if "accounts" in item:
        if not isinstance(item["accounts"], list):
            raise ValueError(f"IDL account group {name!r}: 'accounts' must be a list")
        nested = [_normalize_account_item(child) for child in item["accounts"]]
        return {"name": name, "accounts": nested}
    docs = item.get("docs")
    if docs is not None and not isinstance(docs, list):
        raise ValueError(f"IDL account {name!r}: 'docs' must be a list")
    relations = item.get("relations")
    if relations is not None and (
        not isinstance(relations, list)
        or not all(isinstance(r, str) for r in relations)
    ):
        raise ValueError(f"IDL account {name!r}: 'relations' must be a list of strings")
    result: dict[str, Any] = {
        "name": name,
        "docs": docs or [],
        "writable": _account_flag(item, name, "writable", "isMut"),
        "signer": _account_flag(item, name, "signer", "isSigner"),
        "optional": _account_flag(item, name, "optional", "isOptional"),
        "relations": [_snake_path(path) for path in relations or []],
    }
    if item.get("address") is not None:
        if not isinstance(item["address"], str):
            raise ValueError(f"IDL account {name!r}: 'address' must be a string")
        result["address"] = item["address"]
    if item.get("pda") is not None:
        pda = item["pda"]
        if not isinstance(pda, Mapping) or not isinstance(pda.get("seeds"), list):
            raise ValueError(
                f"IDL account {name!r}: 'pda' must be a mapping with a 'seeds' list"
            )
        result["pda"] = {"seeds": [_normalize_seed(seed) for seed in pda["seeds"]]}
        program = pda.get("program", pda.get("programId"))
        if program is not None:
            result["pda"]["program"] = _normalize_seed(program)
    return result


def _normalize_idl(raw: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """Return the IDL in the 0.30+ shape and whether it came from a legacy IDL."""
    if not isinstance(raw, Mapping):
        raise ValueError("Not an Anchor IDL: expected a JSON object")
    if raw.get("kind") == "rootNode":
        raise ValueError("This is a Codama IDL. Program needs an Anchor IDL.")
    if not isinstance(raw.get("instructions"), list):
        raise ValueError("Not an Anchor IDL: it has no 'instructions' list")
    raw_metadata = raw.get("metadata")
    if raw_metadata is not None and not isinstance(raw_metadata, Mapping):
        raise ValueError("IDL 'metadata' must be a mapping")
    metadata = dict(raw_metadata or {})
    legacy = "spec" not in metadata and not isinstance(raw.get("address"), str)
    shank = metadata.get("origin") == "shank"  # Shank programs are not Anchor's.

    def discriminator(
        item: Mapping[str, Any], compute: Callable[[str], bytes]
    ) -> list[int]:
        if item.get("discriminator") is not None:
            return _normalize_discriminator(
                item["discriminator"], f"IDL entry {item['name']!r}"
            )
        if not legacy:
            raise ValueError(f"IDL entry {item['name']!r} has no 'discriminator'")
        return [] if shank else list(compute(item["name"]))

    raw_types = raw.get("types")
    if raw_types is not None and not isinstance(raw_types, list):
        raise ValueError("IDL 'types' must be a list")
    types: dict[str, dict[str, Any]] = {}
    for t in raw_types or []:
        normalized_t = _normalize_typedef(t)
        types[normalized_t["name"]] = normalized_t

    def entry(item: Any, kind: str, compute: Callable[[str], bytes]) -> dict[str, Any]:
        """Move an inline account or event layout into ``types``."""
        if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
            raise ValueError(
                f"IDL {kind} entry must be a mapping with a string 'name': {item!r}"
            )
        result = {"name": item["name"], "discriminator": discriminator(item, compute)}
        if "type" in item:
            body = {"name": item["name"], "type": item["type"]}
        elif "fields" in item:
            body = {
                "name": item["name"],
                "type": {"kind": "struct", "fields": item["fields"]},
            }
        else:
            return result
        typedef = _normalize_typedef(body)
        if types.setdefault(item["name"], typedef)["type"] != typedef["type"]:
            # An unrelated type has the same name.
            result["type_name"] = f"{kind}::{item['name']}"
            types[result["type_name"]] = {**typedef, "name": result["type_name"]}
        return result

    raw_accounts = raw.get("accounts")
    if raw_accounts is not None and not isinstance(raw_accounts, list):
        raise ValueError("IDL 'accounts' must be a list")
    accounts = [
        entry(item, "account", anchor_account_discriminator)
        for item in raw_accounts or []
    ]
    raw_events = raw.get("events")
    if raw_events is not None and not isinstance(raw_events, list):
        raise ValueError("IDL 'events' must be a list")
    events = [
        entry(item, "event", anchor_event_discriminator) for item in raw_events or []
    ]
    instructions = []
    for ix in raw["instructions"]:
        if not isinstance(ix, Mapping) or not isinstance(ix.get("name"), str):
            raise ValueError(
                f"IDL instruction must be a mapping with a string 'name': {ix!r}"
            )
        name = _snake(ix["name"])
        if not isinstance(ix.get("accounts"), list):
            raise ValueError(f"IDL instruction {name!r}: 'accounts' must be a list")
        if ix.get("docs") is not None and not isinstance(ix["docs"], list):
            raise ValueError(f"IDL instruction {name!r}: 'docs' must be a list")
        if "discriminant" in ix:  # Shank
            tag = ix["discriminant"]
            if not isinstance(tag, Mapping) or "type" not in tag or "value" not in tag:
                raise ValueError(
                    f"IDL instruction {name!r}: invalid Shank 'discriminant'"
                )
            data = _seed_bytes(_normalize_type(tag["type"]), tag["value"])
        else:
            data = bytes(
                discriminator({**ix, "name": name}, anchor_instruction_discriminator)
            )
        returns = ix.get("returns")
        instructions.append(
            {
                "name": name,
                "docs": ix.get("docs") or [],
                "discriminator": list(data),
                "accounts": [_normalize_account_item(a) for a in ix["accounts"]],
                "args": _normalize_fields(ix.get("args"), f"instruction {name!r} args"),
                "returns": _normalize_type(returns) if returns is not None else None,
            }
        )
    raw_errors = raw.get("errors")
    if raw_errors is not None and not isinstance(raw_errors, list):
        raise ValueError("IDL 'errors' must be a list")
    for err in raw_errors or []:
        if (
            not isinstance(err, Mapping)
            or type(err.get("code")) is not int
            or not isinstance(err.get("name"), str)
        ):
            raise ValueError(f"Invalid IDL error entry: {err!r}")
    raw_constants = raw.get("constants")
    if raw_constants is not None and not isinstance(raw_constants, list):
        raise ValueError("IDL 'constants' must be a list")
    metadata.setdefault("name", raw.get("name", ""))
    metadata.setdefault("version", raw.get("version", ""))
    idl = {
        "address": raw.get("address") or metadata.get("address") or "",
        "metadata": metadata,
        "instructions": instructions,
        "accounts": accounts,
        "events": events,
        "errors": list(raw_errors or []),
        "types": list(types.values()),
        "constants": list(raw_constants or []),
    }
    return idl, legacy


# --------------------------------------------------------------------------
# Type coder: turns IDL types into encode/decode functions
# --------------------------------------------------------------------------


class _Codec:
    """Encode and decode functions for one concrete IDL type."""

    __slots__ = ("encode", "decode")

    encode: Callable[[BorshWriter, Any], object]
    decode: Callable[[BorshReader], Any]

    def __init__(
        self,
        encode: Callable[[BorshWriter, Any], object],
        decode: Callable[[BorshReader], Any],
    ) -> None:
        self.encode = encode
        self.decode = decode


class _Layout(NamedTuple):
    """A codec with the C size and alignment of its type."""

    size: int
    align: int
    codec: _Codec


_INT_BYTES = {
    f"{sign}{bits}": bits // 8 for sign in "ui" for bits in (8, 16, 32, 64, 128, 256)
}


def _int_codec(name: str) -> _Codec:
    size = _INT_BYTES[name]
    signed = name[0] == "i"
    low = -(1 << (size * 8 - 1)) if signed else 0
    high = (1 << (size * 8 - signed)) - 1

    def encode(writer: BorshWriter, value: Any) -> None:
        if not isinstance(value, int) or isinstance(value, bool):
            raise _wrong_type(f"{name} (int)", value)
        if not low <= value <= high:
            raise ValueError(f"{value} is out of range for {name} ({low} to {high})")
        writer.write_fixed_bytes(value.to_bytes(size, "little", signed=signed))

    if size <= 16:
        decode = getattr(BorshReader, f"read_{name}")
    else:

        def decode(reader: BorshReader) -> int:
            raw = reader.read_fixed_bytes(size)
            return int.from_bytes(raw, "little", signed=signed)

    return _Codec(encode, decode)


def _encode_bool(writer: BorshWriter, value: Any) -> None:
    if not isinstance(value, bool):
        raise _wrong_type("bool", value)
    writer.write_bool(value)


def _encode_string(writer: BorshWriter, value: Any) -> None:
    if not isinstance(value, str):
        raise _wrong_type("string (str)", value)
    writer.write_string(value)


def _as_public_key(value: Any) -> PublicKey:
    if isinstance(value, PublicKey):
        return value
    if isinstance(value, (str, bytes)):
        try:
            return PublicKey(value)
        except ValueError as error:
            raise ValueError(f"{error} ({value!r})") from error
    raise _wrong_type("a PublicKey or Base58 str", value)


def _encode_pubkey(writer: BorshWriter, value: Any) -> None:
    writer.write_pubkey(_as_public_key(value))


def _as_bytes(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, (list, tuple)):
        try:
            return bytes(value)
        except (TypeError, ValueError):
            pass
    raise _wrong_type("bytes or a list of ints from 0 to 255", value)


def _float_codec(name: str) -> _Codec:
    write = getattr(BorshWriter, f"write_{name}")

    def encode(writer: BorshWriter, value: Any) -> None:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise _wrong_type(f"{name} (float)", value)
        write(writer, value)

    return _Codec(encode, getattr(BorshReader, f"read_{name}"))


def _raw_float_codec(name: str) -> _Codec:
    """Like `_float_codec`, but zero-copy accounts may hold NaN."""
    layout = struct.Struct("<f" if name == "f32" else "<d")
    checked = _float_codec(name).encode

    def encode(writer: BorshWriter, value: Any) -> None:
        if value != value:
            writer.write_fixed_bytes(layout.pack(value))
        else:
            checked(writer, value)

    return _Codec(encode, lambda r: layout.unpack(r.read_fixed_bytes(layout.size))[0])


_PRIMITIVES: dict[str, _Codec] = {
    **{name: _int_codec(name) for name in _INT_BYTES},
    "f32": _float_codec("f32"),
    "f64": _float_codec("f64"),
    "bool": _Codec(_encode_bool, BorshReader.read_bool),
    "string": _Codec(_encode_string, BorshReader.read_string),
    "bytes": _Codec(lambda w, v: w.write_bytes(_as_bytes(v)), BorshReader.read_bytes),
    "pubkey": _Codec(_encode_pubkey, BorshReader.read_pubkey),
}
_FIXED_SIZES = {**_INT_BYTES, "f32": 4, "f64": 8, "bool": 1, "pubkey": 32}


def _option_codec(inner: _Codec, *, nested: bool = False) -> _Codec:
    if not nested:
        return _Codec(
            lambda writer, value: writer.write_option(value, inner.encode),
            lambda reader: reader.read_option(inner.decode),
        )

    def encode(writer: BorshWriter, value: Any) -> None:
        if value is None:
            writer.write_u8(0)
        elif isinstance(value, Some):
            writer.write_u8(1)
            inner.encode(writer, value.value)
        else:
            raise _wrong_type("None or Some(...)", value)

    def decode(reader: BorshReader) -> Any:
        if not reader.read_bool():
            return None
        return Some(inner.decode(reader))

    return _Codec(encode, decode)


def _coption_codec(inner: _Codec, size: int, *, nested: bool = False) -> _Codec:
    """SPL ``COption`` in account data: a 4-byte tag, then a value even when None."""

    def encode(writer: BorshWriter, value: Any) -> None:
        if value is None:
            writer.write_u32(0)
            writer.write_fixed_bytes(bytes(size))
            return
        if nested:
            if not isinstance(value, Some):
                raise _wrong_type("None or Some(...)", value)
            inner_value = value.value
        else:
            inner_value = value
        writer.write_u32(1)
        inner.encode(writer, inner_value)

    def decode(reader: BorshReader) -> Any:
        tag = reader.read_u32()
        if tag > 1:
            raise ValueError(f"Invalid COption tag: {tag}")
        if tag:
            decoded = inner.decode(reader)
            return Some(decoded) if nested else decoded
        reader.read_fixed_bytes(size)
        return None

    return _Codec(encode, decode)


def _encode_items(writer: BorshWriter, items: Sequence[Any], item: _Codec) -> None:
    for index, value in enumerate(items):
        try:
            item.encode(writer, value)
        except ValueError as error:
            raise _located(f"[{index}]", error) from error


def _vec_codec(item: _Codec) -> _Codec:
    def encode(writer: BorshWriter, value: Any) -> None:
        if not isinstance(value, (list, tuple)):
            raise _wrong_type("a list", value)
        writer.write_u32(len(value))
        _encode_items(writer, value, item)

    return _Codec(encode, lambda reader: reader.read_vec(item.decode))


def _array_codec(item: _Codec, length: int, *, min_item_size: int = 0) -> _Codec:
    def encode(writer: BorshWriter, value: Any) -> None:
        if not isinstance(value, (list, tuple)):
            raise _wrong_type(f"a list of {length} items", value)
        if len(value) != length:
            raise ValueError(f"expected exactly {length} items, got {len(value)}")
        _encode_items(writer, value, item)

    def decode(reader: BorshReader) -> list[Any]:
        if min_item_size and length * min_item_size > reader.remaining:
            raise ValueError(
                f"Borsh buffer underflow: needed at least {length * min_item_size} bytes "
                f"at offset {reader.offset}, only {reader.remaining} remaining"
            )
        items: list[Any] = []
        zero_width = 0
        for _ in range(length):
            start = reader.offset
            items.append(item.decode(reader))
            if reader.offset == start:
                zero_width += 1
                if zero_width > _MAX_ZERO_WIDTH_ELEMENTS:
                    raise ValueError(
                        "Fixed array of zero-sized elements exceeds maximum length"
                    )
        return items

    return _Codec(encode, decode)


def _byte_array_codec(length: int) -> _Codec:
    def encode(writer: BorshWriter, value: Any) -> None:
        raw = _as_bytes(value)
        if len(raw) != length:
            raise ValueError(f"expected exactly {length} bytes, got {len(raw)}")
        writer.write_fixed_bytes(raw)

    return _Codec(encode, lambda reader: reader.read_fixed_bytes(length))


def _is_named(fields: list[Any]) -> bool:
    return bool(fields) and isinstance(fields[0], dict) and "name" in fields[0]


_OMITTED = object()


def _match_fields(
    value: Any,
    names: Sequence[str],
    optional: Iterable[str],
    what: str = "field",
    default: Any = None,
) -> dict[str, Any]:
    """Match a mapping to field names in any casing.

    Omitted ``optional`` fields get the ``default``; other omitted fields raise.
    """
    if not isinstance(value, Mapping):
        raise _wrong_type(f"a dict with {what}s {', '.join(names) or '(none)'}", value)
    found: dict[str, Any] = {}
    for key, item in value.items():
        name = key if key in names else _snake(str(key))
        if name not in names and f"_{name}" in names:
            name = f"_{name}"  # Rust's prefix for unused arguments: `_params`.
        if name not in names:
            raise ValueError(f"unknown {what} {key!r}.{_suggest(key, names)}")
        if name in found:
            raise ValueError(f"{what} {name!r} was given twice")
        found[name] = item
    missing = [n for n in names if n not in found and n not in optional]
    if missing:
        raise ValueError(
            f"missing required {what}{'s' if len(missing) > 1 else ''}: "
            f"{', '.join(missing)}. Expected {what}s: {', '.join(names)}."
        )
    return {name: found.get(name, default) for name in names}


def _struct_codec(
    names: list[str] | None,
    codecs: list[_Codec],
    optional: frozenset[str] = frozenset(),
    pads: list[int] | None = None,
) -> _Codec:
    """Codec for named fields (dict) or, when ``names`` is None, a tuple (list).

    ``pads[i]`` is the number of padding bytes after field ``i``.
    """
    steps = (
        [f"[{index}]" for index in range(len(codecs))]
        if names is None
        else [f".{name}" for name in names]
    )
    plan = list(zip(steps, codecs, pads or [0] * len(codecs), strict=True))

    def encode(writer: BorshWriter, value: Any) -> None:
        if names is None:
            if not isinstance(value, (list, tuple)):
                raise _wrong_type(f"a list of {len(codecs)} items", value)
            if len(value) != len(codecs):
                raise ValueError(f"expected {len(codecs)} items, got {len(value)}")
            values = value
        elif not names and value is None:
            return
        else:
            values = _match_fields(value, names, optional).values()
        for (step, codec, pad), item in zip(plan, values, strict=True):
            try:
                codec.encode(writer, item)
            except ValueError as error:
                raise _located(step, error) from error
            if pad:
                writer.write_fixed_bytes(bytes(pad))

    def decode(reader: BorshReader) -> Any:
        values = []
        for step, codec, pad in plan:
            try:
                values.append(codec.decode(reader))
                if pad:
                    reader.read_fixed_bytes(pad)
            except ValueError as error:
                raise _located(step, error) from error
        return values if names is None else dict(zip(names, values, strict=True))

    return _Codec(encode, decode)


def _enum_codec(variants: list[tuple[str, _Codec | None]]) -> _Codec:
    """Codec for ``(name, fields codec)`` variants; the codec is None for units."""
    indexes = {name: index for index, (name, _) in enumerate(variants)}

    def encode(writer: BorshWriter, value: Any) -> None:
        fields: Any = None
        if isinstance(value, Mapping) and len(value) == 1:
            name, fields = next(iter(value.items()))
        else:
            name = value
        if not isinstance(name, str):
            raise _wrong_type(
                "an enum value ('Variant' or {'Variant': fields})"
                f" of {', '.join(indexes)}",
                value,
            )
        name = _lookup(indexes, name, "enum variant")
        codec = variants[indexes[name]][1]
        writer.write_u8(indexes[name])
        if codec is None:
            if fields:
                raise ValueError(f"enum variant {name!r} takes no fields")
            return
        try:
            codec.encode(writer, fields)
        except ValueError as error:
            raise _located(f".{name}", error) from error

    def decode(reader: BorshReader) -> Any:
        index = reader.read_u8()
        if index >= len(variants):
            raise ValueError(f"invalid enum variant {index}")
        name, codec = variants[index]
        if codec is None:
            return name
        try:
            return {name: codec.decode(reader)}
        except ValueError as error:
            raise _located(f".{name}", error) from error

    return _Codec(encode, decode)


class _TypeCoder:
    """Builds and caches codecs for the types of one IDL."""

    def __init__(self, types: Iterable[dict[str, Any]]) -> None:
        self.types = {typedef["name"]: typedef for typedef in types}
        self._cache: dict[str, _Codec] = {}

    # Generics -----------------------------------------------------------

    def substitute(self, ty: Any, env: Mapping[str, dict[str, Any]]) -> Any:
        """Replace generic parameters in ``ty`` with the arguments in ``env``."""
        if isinstance(ty, str) or not env:
            return ty
        if not isinstance(ty, Mapping) or len(ty) != 1:
            raise ValueError(f"Invalid IDL type: {ty!r}")
        kind, inner = next(iter(ty.items()))
        if kind in ("option", "coption", "vec"):
            return {kind: self.substitute(inner, env)}
        if kind == "array":
            if not isinstance(inner, (list, tuple)) or len(inner) != 2:
                raise ValueError(f"Invalid IDL array type: {ty!r}")
            item, length = inner
            if isinstance(length, dict) and "generic" in length:
                arg = env.get(length["generic"], {})
                if "value" in arg:
                    try:
                        length = int(arg["value"])
                    except (TypeError, ValueError) as error:
                        raise ValueError(
                            f"Invalid generic array length {arg['value']!r}"
                        ) from error
            return {"array": [self.substitute(item, env), length]}
        if kind == "generic":
            arg = env.get(inner, {})
            return arg["type"] if "type" in arg else ty
        if kind == "defined" and isinstance(inner, Mapping) and inner.get("generics"):
            generics = []
            for arg in inner["generics"]:
                if not isinstance(arg, Mapping) or "kind" not in arg:
                    raise ValueError(f"Invalid generic argument: {arg!r}")
                if arg["kind"] == "const":
                    if "value" not in arg:
                        raise ValueError(
                            f"Const generic argument missing 'value': {arg!r}"
                        )
                    arg = env.get(arg["value"], arg)
                elif "type" not in arg:
                    raise ValueError(f"Type generic argument missing 'type': {arg!r}")
                elif isinstance(arg["type"], dict) and "generic" in arg["type"]:
                    arg = env.get(arg["type"]["generic"], arg)
                else:
                    arg = {"kind": "type", "type": self.substitute(arg["type"], env)}
                generics.append(arg)
            return {"defined": {"name": inner["name"], "generics": generics}}
        return ty

    def typedef(self, ty: dict[str, Any]) -> dict[str, Any]:
        """Return the definition a ``defined`` type refers to, generics applied."""
        defined = ty.get("defined")
        if not isinstance(defined, Mapping) or not isinstance(defined.get("name"), str):
            raise ValueError(f"Invalid defined type: {ty!r}")
        name = defined["name"]
        typedef = self.types.get(name)
        if typedef is None:
            raise ValueError(f"Type {name!r} is not defined in the IDL")
        params = typedef.get("generics") or []
        args = defined.get("generics") or []
        if len(params) != len(args):
            raise ValueError(
                f"Type {name!r} takes {len(params)} generic arguments, got {len(args)}"
            )
        if not params:
            return typedef
        env = {param["name"]: arg for param, arg in zip(params, args, strict=True)}

        def apply(fields: list[Any]) -> list[Any]:
            if _is_named(fields):
                return [{**f, "type": self.substitute(f["type"], env)} for f in fields]
            return [self.substitute(field, env) for field in fields]

        body = dict(typedef["type"])
        if body["kind"] == "struct":
            body["fields"] = apply(body["fields"])
        elif body["kind"] == "enum":
            body["variants"] = [
                {**variant, "fields": apply(variant["fields"])}
                for variant in body["variants"]
            ]
        else:
            body["alias"] = self.substitute(body["alias"], env)
        return {**typedef, "type": body}

    def resolve_alias(self, ty: Any) -> Any:
        """Follow type aliases until reaching a type that is not one."""
        for _ in range(32):
            if not (isinstance(ty, dict) and "defined" in ty):
                return ty
            body = self.typedef(ty)["type"]
            if body["kind"] != "type":
                return ty
            ty = body["alias"]
        raise ValueError(f"Type alias never resolves: {json.dumps(ty)}")

    def _is_option(self, ty: Any) -> bool:
        ty = self.resolve_alias(ty)
        return isinstance(ty, dict) and "option" in ty

    def _is_option_like(self, ty: Any) -> bool:
        ty = self.resolve_alias(ty)
        return isinstance(ty, dict) and ("option" in ty or "coption" in ty)

    # Borsh --------------------------------------------------------------

    def borsh(self, ty: Any) -> _Codec:
        """Return the Borsh codec for a type."""
        if isinstance(ty, str) and ty in _PRIMITIVES:
            return _PRIMITIVES[ty]
        key = json.dumps(ty)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        # Register before building, so that recursive types find themselves.
        def unbuilt(*_: Any) -> Any:
            raise RuntimeError("codec used while being built")

        codec = self._cache[key] = _Codec(unbuilt, unbuilt)
        try:
            built = self._build_borsh(ty)
        except Exception:
            self._cache.clear()  # Other codecs may refer to the unfinished one.
            raise
        codec.encode, codec.decode = built.encode, built.decode
        return codec

    def _build_borsh(self, ty: Any) -> _Codec:
        if isinstance(ty, dict):
            if "option" in ty:
                inner = ty["option"]
                return _option_codec(
                    self.borsh(inner), nested=self._is_option_like(inner)
                )
            if "coption" in ty:
                inner = ty["coption"]
                return _coption_codec(
                    self.borsh(inner),
                    self.space(inner),
                    nested=self._is_option_like(inner),
                )
            if "vec" in ty:
                if ty["vec"] == "u8":
                    return _PRIMITIVES["bytes"]
                return _vec_codec(self.borsh(ty["vec"]))
            if "array" in ty:
                item, length, min_item_bytes = self._validate_array(ty)
                if item == "u8":
                    return _byte_array_codec(length)
                return _array_codec(
                    self.borsh(item), length, min_item_size=min_item_bytes
                )
            if "defined" in ty:
                typedef = self.typedef(ty)
                if isinstance(typedef.get("serialization"), dict):
                    raise NotImplementedError(
                        f"Type {typedef['name']!r} uses the custom serialization "
                        f"{typedef['serialization']}, which the IDL does not describe"
                    )
                body = typedef["type"]
                if body["kind"] == "struct":
                    return self.fields(body["fields"])
                if body["kind"] == "enum":
                    return _enum_codec(
                        [
                            (
                                v["name"],
                                self.fields(v["fields"]) if v["fields"] else None,
                            )
                            for v in body["variants"]
                        ]
                    )
                if body["kind"] == "type":
                    return self.borsh(body["alias"])
        raise NotImplementedError(f"Unsupported IDL type: {json.dumps(ty)}")

    def fields(self, fields: list[Any]) -> _Codec:
        """Return the Borsh codec for a list of named or tuple fields."""
        if fields and not _is_named(fields):
            return _struct_codec(None, [self.borsh(ty) for ty in fields])
        return _struct_codec(
            [field["name"] for field in fields],
            [self.borsh(field["type"]) for field in fields],
            self.optional_names(fields),
        )

    def optional_names(self, fields: list[Any]) -> frozenset[str]:
        return frozenset(f["name"] for f in fields if self._is_option(f["type"]))

    @staticmethod
    def _array(ty: dict[str, Any]) -> tuple[Any, int]:
        arr = ty["array"]
        if not isinstance(arr, (list, tuple)) or len(arr) != 2:
            raise ValueError(f"Invalid array type: {json.dumps(ty)}")
        item, length = arr
        if isinstance(length, dict) and "generic" in length:
            raise ValueError(f"Generic array length is not bound: {json.dumps(ty)}")
        if type(length) is not int or length < 0:
            raise ValueError(f"Invalid array length {length!r} in {json.dumps(ty)}")
        if length > _MAX_ARRAY_LENGTH:
            raise ValueError(
                f"Array length {length} exceeds maximum {_MAX_ARRAY_LENGTH}"
            )
        return item, length

    def _min_size(self, ty: Any, parents: frozenset[str] = frozenset()) -> int:
        return self._array_expansion(ty, parents)[2]

    def _array_expansion(
        self, ty: Any, parents: frozenset[str] = frozenset()
    ) -> tuple[int, int, int]:
        """Return ``(elements, zero_width_elements, min_bytes)`` for nested arrays."""
        if isinstance(ty, str):
            if ty in _FIXED_SIZES:
                return (1, 0, _FIXED_SIZES[ty])
            if ty in ("string", "bytes"):
                return (1, 0, 4)
            return (1, 0, 0)
        if isinstance(ty, dict):
            if "option" in ty:
                return (1, 0, 1)
            if "vec" in ty:
                return (1, 0, 4)
            if "coption" in ty:
                elems, _, min_b = self._array_expansion(ty["coption"], parents)
                return (max(1, elems), 0, 4 + min_b)
            if "array" in ty:
                item, length = self._array(ty)
                if item == "u8":
                    return (max(1, length), 1 if length == 0 else 0, length)
                elems, zw, min_b = self._array_expansion(item, parents)
                total_elems = length * elems
                total_zw = length * zw
                total_bytes = length * min_b
                if total_elems > _MAX_ARRAY_ELEMENTS:
                    raise ValueError(
                        f"Fixed array element count {total_elems} exceeds maximum "
                        f"{_MAX_ARRAY_ELEMENTS}"
                    )
                if total_zw > _MAX_ZERO_WIDTH_ELEMENTS:
                    raise ValueError(
                        "Fixed array of zero-sized elements exceeds maximum length "
                        f"{_MAX_ZERO_WIDTH_ELEMENTS}"
                    )
                if total_bytes > _MAX_IDL_SIZE:
                    raise ValueError(
                        f"Fixed array byte size {total_bytes} exceeds maximum "
                        f"{_MAX_IDL_SIZE}"
                    )
                return (max(1, total_elems), total_zw, total_bytes)
            if "defined" in ty:
                key = json.dumps(ty, sort_keys=True)
                if key in parents:
                    return (1, 0, 0)
                next_parents = parents | {key}
                body = self.typedef(ty)["type"]
                if body["kind"] == "type":
                    return self._array_expansion(body["alias"], next_parents)
                if body["kind"] == "struct":
                    fields = body["fields"]
                    named = _is_named(fields)
                    parts = [
                        self._array_expansion(f["type"] if named else f, next_parents)
                        for f in fields
                    ]
                    total_elems = max(1, sum(p[0] for p in parts))
                    total_bytes = sum(p[2] for p in parts)
                    total_zw = (
                        max(1, sum(p[1] for p in parts)) if total_bytes == 0 else 0
                    )
                    return (total_elems, total_zw, total_bytes)
                if body["kind"] == "enum":
                    variants = body["variants"]
                    if not variants:
                        return (1, 0, 1)
                    variant_parts = []
                    for v in variants:
                        vf = v["fields"]
                        named = _is_named(vf)
                        vp = [
                            self._array_expansion(
                                f["type"] if named else f, next_parents
                            )
                            for f in vf
                        ]
                        variant_parts.append(
                            (max(1, sum(p[0] for p in vp)), sum(p[2] for p in vp))
                        )
                    return (
                        max(p[0] for p in variant_parts),
                        0,
                        1 + min(p[1] for p in variant_parts),
                    )
        return (1, 0, 0)

    def _validate_array(self, ty: dict[str, Any]) -> tuple[Any, int, int]:
        item, length = self._array(ty)
        if item == "u8":
            return item, length, 1
        elems, zw, min_item_bytes = self._array_expansion(item)
        total_elems = length * elems
        total_zw = length * zw
        total_bytes = length * min_item_bytes
        if total_elems > _MAX_ARRAY_ELEMENTS:
            raise ValueError(
                f"Fixed array element count {total_elems} exceeds maximum "
                f"{_MAX_ARRAY_ELEMENTS}"
            )
        if total_zw > _MAX_ZERO_WIDTH_ELEMENTS:
            raise ValueError(
                "Fixed array of zero-sized elements exceeds maximum length "
                f"{_MAX_ZERO_WIDTH_ELEMENTS}"
            )
        if total_bytes > _MAX_IDL_SIZE:
            raise ValueError(
                f"Fixed array byte size {total_bytes} exceeds maximum {_MAX_IDL_SIZE}"
            )
        return item, length, min_item_bytes

    def space(self, ty: Any, parents: tuple[str, ...] = ()) -> int:
        """Return the largest Borsh size of a type; ValueError if it is unbounded."""
        if isinstance(ty, str) and ty in _FIXED_SIZES:
            return _FIXED_SIZES[ty]
        if isinstance(ty, dict):
            if "option" in ty:
                size = 1 + self.space(ty["option"], parents)
            elif "coption" in ty:
                size = 4 + self.space(ty["coption"], parents)
            elif "array" in ty:
                item, length, _ = self._validate_array(ty)
                size = length * self.space(item, parents)
            elif "defined" in ty:
                key = json.dumps(ty)
                if key in parents:
                    raise ValueError(f"{ty['defined']['name']} is recursive")
                parents += (key,)
                body = self.typedef(ty)["type"]
                if body["kind"] == "type":
                    size = self.space(body["alias"], parents)
                else:

                    def total(fields: list[Any]) -> int:
                        named = _is_named(fields)
                        return sum(
                            self.space(f["type"] if named else f, parents)
                            for f in fields
                        )

                    if body["kind"] == "struct":
                        size = total(body["fields"])
                    else:
                        size = 1 + max(
                            (total(v["fields"]) for v in body["variants"]), default=0
                        )
            else:
                raise ValueError(f"it contains the variable-size type {json.dumps(ty)}")
            if size > _MAX_IDL_SIZE:
                raise ValueError(f"Type size {size} exceeds maximum {_MAX_IDL_SIZE}")
            return size
        raise ValueError(f"it contains the variable-size type {json.dumps(ty)}")

    # Zero-copy (bytemuck) ----------------------------------------------

    def zero_copy(self, ty: Any, parents: frozenset[str] = frozenset()) -> _Layout:
        """Return the in-memory ``repr(C)`` layout of a type on Solana's SBF target."""
        if isinstance(ty, str) and ty in _FIXED_SIZES:
            size = _FIXED_SIZES[ty]
            # SBF aligns u128 to 8 bytes. A pubkey is a [u8; 32].
            align = 1 if ty == "pubkey" else min(size, 8)
            codec = _raw_float_codec(ty) if ty in ("f32", "f64") else _PRIMITIVES[ty]
            return _Layout(size, align, codec)
        if isinstance(ty, dict) and "array" in ty:
            item, length, _ = self._validate_array(ty)
            if item == "u8":
                return _Layout(length, 1, _byte_array_codec(length))
            inner = self.zero_copy(item, parents)
            if inner.size == 0 and length > _MAX_ZERO_WIDTH_ELEMENTS:
                raise ValueError(
                    "Fixed array of zero-sized elements exceeds maximum length "
                    f"{_MAX_ZERO_WIDTH_ELEMENTS}"
                )
            total_size = inner.size * length
            if total_size > _MAX_IDL_SIZE:
                raise ValueError(
                    f"Zero-copy array size {total_size} exceeds maximum {_MAX_IDL_SIZE}"
                )
            codec = _array_codec(inner.codec, length, min_item_size=inner.size)
            return _Layout(total_size, inner.align, codec)
        if not (isinstance(ty, dict) and "defined" in ty):
            raise NotImplementedError(f"{json.dumps(ty)} has no fixed memory layout")
        key = json.dumps(ty, sort_keys=True)
        if key in parents:
            raise ValueError(f"{ty['defined']['name']} is recursive")
        next_parents = parents | {key}
        typedef = self.typedef(ty)
        body = typedef["type"]
        if body["kind"] == "type":
            return self.zero_copy(body["alias"], next_parents)
        repr_ = typedef.get("repr") or {}
        if body["kind"] == "enum":
            if repr_.get("kind") == "c" or any(v["fields"] for v in body["variants"]):
                raise NotImplementedError(
                    f"the memory layout of enum {typedef['name']!r} is not supported"
                )
            return _Layout(
                1, 1, _enum_codec([(v["name"], None) for v in body["variants"]])
            )
        fields = body["fields"]
        packed = bool(repr_.get("packed"))
        if repr_.get("kind") not in ("c", "transparent") and not packed and fields:
            raise NotImplementedError(
                f"struct {typedef['name']!r} is not repr(C), so its layout is unknown"
            )
        named = _is_named(fields)
        layouts = [
            self.zero_copy(f["type"] if named else f, next_parents) for f in fields
        ]
        aligns = [1 if packed else layout.align for layout in layouts]
        align = max([repr_.get("align") or 1, *aligns])
        offset = 0
        pads = []
        for layout, next_align in zip(layouts, [*aligns, align][1:], strict=True):
            offset += layout.size
            pads.append(-offset % next_align)
            offset += pads[-1]
        if offset > _MAX_IDL_SIZE:
            raise ValueError(
                f"Zero-copy type size {offset} exceeds maximum {_MAX_IDL_SIZE}"
            )
        names = [field["name"] for field in fields] if named or not fields else None
        codec = _struct_codec(names, [layout.codec for layout in layouts], pads=pads)
        return _Layout(offset, align, codec)


def _seed_bytes(ty: Any, value: Any) -> bytes:
    """Convert a value to the raw bytes Rust programs use as a PDA seed."""
    if ty == "string" and isinstance(value, str):
        return value.encode()
    if ty == "bytes" or (isinstance(ty, dict) and ty.get("vec") == "u8"):
        return _as_bytes(value)
    if (
        isinstance(ty, dict)
        and isinstance(ty.get("array"), (list, tuple))
        and len(ty["array"]) == 2
        and ty["array"][0] == "u8"
    ):
        raw = _as_bytes(value)
        length = ty["array"][1]
        if type(length) is int and len(raw) != length:
            raise ValueError(
                f"expected exactly {length} bytes for seed, got {len(raw)}"
            )
        return raw
    if isinstance(ty, str) and (ty == "pubkey" or ty in _INT_BYTES):
        writer = BorshWriter()
        _PRIMITIVES[ty].encode(writer, value)
        return writer.to_bytes()
    raise ValueError(f"a {json.dumps(ty)} value cannot be turned into a seed")


# --------------------------------------------------------------------------
# Program
# --------------------------------------------------------------------------


class _Slot:
    """One account of an instruction while its address is being worked out."""

    __slots__ = ("item", "value", "explicit_none", "reason")

    def __init__(
        self, item: dict[str, Any], value: PublicKey | None, explicit_none: bool
    ):
        self.item = item
        self.value = value
        self.explicit_none = explicit_none
        self.reason = ""


class _Entry(NamedTuple):
    """A discriminated account or event."""

    discriminator: bytes
    type_name: str


def _match_discriminator(
    table: Iterable[tuple[str, bytes]], data: bytes
) -> tuple[str, bytes] | None:
    """Return the longest discriminator that ``data`` starts with, and its name."""
    matches = [(n, disc) for n, disc in table if disc and data.startswith(disc)]
    return max(matches, key=lambda match: len(match[1]), default=None)


class Program:
    """An Anchor program described by its IDL.

    Args:
        idl: The IDL as a dict, a JSON string, or a path to a ``.json`` file. Both the
            Anchor 0.30+ format and the older format are accepted.
        program_id: The program's address. Defaults to the address in the IDL, and is
            required when the IDL has none (common for legacy IDLs).

    Raises:
        ValueError: The IDL is not an Anchor IDL, or no program address is known.

    Attributes:
        program_id: The program's `PublicKey`.
        name: The program's name from the IDL.
        idl: The IDL normalized to the 0.30+ format with snake_case names.

    Example:
        >>> program = Program("target/idl/my_program.json")
        >>> program = Program.fetch(client, "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
    """

    def __init__(
        self,
        idl: Mapping[str, Any] | str | os.PathLike[str],
        program_id: PublicKeyLike | None = None,
    ) -> None:
        if not isinstance(idl, Mapping):
            if isinstance(idl, os.PathLike):
                text = Path(idl).read_text(encoding="utf-8")
            elif isinstance(idl, str):
                text = (
                    idl
                    if idl.lstrip().startswith("{")
                    else Path(idl).read_text(encoding="utf-8")
                )
            else:
                raise ValueError(
                    "Not an Anchor IDL: expected a dict, JSON string, or path"
                )
            try:
                idl = json.loads(text)
            except ValueError as error:
                raise ValueError(
                    f"Not an Anchor IDL: invalid JSON ({error})"
                ) from error
            if not isinstance(idl, dict):
                raise ValueError("Not an Anchor IDL: expected a JSON object")
        self.idl, self._legacy = _normalize_idl(idl)
        self.name: str = self.idl["metadata"]["name"]
        address = program_id or self.idl["address"]
        if not address:
            raise ValueError(
                "The IDL does not contain the program address. "
                "Pass it: Program(idl, program_id=...)"
            )
        self.program_id = _as_public_key(address)
        self._coder = _TypeCoder(self.idl["types"])
        self._instructions = {ix["name"]: ix for ix in self.idl["instructions"]}
        self._accounts = self._entries("accounts")
        self._events = self._entries("events")

    def _entries(self, key: str) -> dict[str, _Entry]:
        return {
            item["name"]: _Entry(
                bytes(item["discriminator"]), item.get("type_name", item["name"])
            )
            for item in self.idl[key]
        }

    def __repr__(self) -> str:
        return f"Program(name={self.name!r}, program_id='{self.program_id}')"

    # Instructions -------------------------------------------------------

    def instruction(
        self,
        name: str,
        args: Mapping[str, Any] | None = None,
        accounts: Mapping[str, Any] | None = None,
        remaining_accounts: Sequence[AccountMeta] = (),
    ) -> Instruction:
        """Build an instruction, ready to add to a transaction.

        These accounts are filled in when you leave them out: accounts with a fixed
        address in the IDL, PDAs whose seeds come from constants, ``args`` or other
        accounts, the ``event_authority``/``program`` pair of ``emit_cpi!``, and in
        legacy IDLs ``system_program``, ``token_program`` (the original one, not
        Token-2022), ``associated_token_program``, ``rent`` and ``clock``. An address
        you pass always wins. Signers are never filled in.

        Args:
            name: Instruction name, in snake_case or camelCase.
            args: Argument values by name. ``option`` arguments may be left out.
            accounts: Addresses by account name (`PublicKey` or Base58 ``str``). Pass
                a nested dict for an account group: ``{"group": {"vault": key}}``.
                Optional accounts may be left out or set to None.
            remaining_accounts: Extra `AccountMeta` items appended at the end.

        Returns:
            The `Instruction`.

        Raises:
            ValueError: Unknown instruction, or missing, unknown or invalid arguments
                or accounts. The message names each one and lists the expected names.

        Example:
            >>> ix = program.instruction(
            ...     "transfer",
            ...     args={"amount": 1_000},
            ...     accounts={"from": payer.public_key, "to": recipient},
            ... )
            >>> transaction = Transaction(instructions=[ix], signers=[payer])
        """
        name = _lookup(self._instructions, name, "instruction")
        ix = self._instructions[name]
        fields = ix["args"]
        writer = BorshWriter()
        writer.write_fixed_bytes(bytes(ix["discriminator"]))
        try:
            values = _match_fields(
                {} if args is None else args,
                [field["name"] for field in fields],
                self._coder.optional_names(fields),
                "argument",
            )
            self._coder.fields(fields).encode(writer, values)
        except ValueError as error:
            raise ValueError(f"Instruction {name!r}: {error}") from error
        keys = self._account_metas(ix, values, {} if accounts is None else accounts)
        for meta in remaining_accounts:
            if not isinstance(meta, AccountMeta):
                raise ValueError(
                    f"Instruction {name!r}: remaining_accounts must hold AccountMeta "
                    f"items, got {type(meta).__name__}"
                )
            keys.append(meta)
        return Instruction(keys, self.program_id, writer.to_bytes())

    def _account_metas(
        self, ix: dict[str, Any], args: dict[str, Any], given: Mapping[str, Any]
    ) -> list[AccountMeta]:
        slots: dict[tuple[str, ...], _Slot] = {}
        try:
            self._collect_accounts(ix["accounts"], given, (), slots)
        except ValueError as error:
            raise ValueError(f"Instruction {ix['name']!r}: {error}") from error
        self._fill_fixed_accounts(slots)
        # PDAs can be seeds of each other in any order: repeat until nothing changes.
        progress = True
        while progress:
            progress = False
            for path, slot in slots.items():
                if slot.value or slot.item["optional"] or "pda" not in slot.item:
                    continue
                try:
                    slot.value = self._derive_pda(
                        slot.item["pda"], path, slots, ix, args
                    )
                    progress = True
                except ValueError as error:
                    slot.reason = str(error)

        metas = []
        missing = []
        for path, slot in slots.items():
            item = slot.item
            address = slot.value
            if address is None and item["optional"]:
                address = self.program_id
            if address is None:
                reason = f" (PDA not derived: {slot.reason})" if slot.reason else ""
                missing.append(".".join(path) + reason)
                continue
            # Anchor reads the program ID in place of an optional account as None.
            absent = item["optional"] and address == self.program_id
            metas.append(
                AccountMeta(
                    address,
                    is_signer=item["signer"] and not absent,
                    is_writable=item["writable"] and not absent,
                )
            )
        if missing:
            names = ", ".join(".".join(path) for path in slots)
            groups = any(len(path) > 1 for path in slots)
            raise ValueError(
                f"Instruction {ix['name']!r}: missing required "
                f"account{'s' if len(missing) > 1 else ''}: {', '.join(missing)}. "
                f"Expected accounts: {names}."
                + (' Pass "group.name" as {"group": {"name": key}}.' if groups else "")
            )
        return metas

    def _collect_accounts(
        self,
        items: list[dict[str, Any]],
        given: Any,
        prefix: tuple[str, ...],
        slots: dict[tuple[str, ...], _Slot],
    ) -> None:
        """Flatten account groups into ``slots``, in instruction order."""
        names = [item["name"] for item in items]
        values = _match_fields(given, names, names, "account", _OMITTED)
        for item in items:
            name = item["name"]
            path = (*prefix, name)
            explicit_none = values[name] is None
            value = None if values[name] is _OMITTED else values[name]
            if "accounts" in item:
                try:
                    self._collect_accounts(
                        item["accounts"], {} if value is None else value, path, slots
                    )
                except ValueError as error:
                    raise _located(f".{name}", error) from error
                continue
            if value is not None:
                try:
                    value = _as_public_key(value)
                except ValueError as error:
                    raise _located(f"account {'.'.join(path)}", error) from error
            slots[path] = _Slot(item, value, explicit_none)

    def _fill_fixed_accounts(self, slots: dict[tuple[str, ...], _Slot]) -> None:
        previous: tuple[str, ...] = ()
        for path, slot in slots.items():
            # `emit_cpi!` appends these two accounts, always next to each other.
            is_event_program = path[-1] == "program" and previous == (
                *path[:-1],
                "event_authority",
            )
            if is_event_program and slots[previous].value is None:
                slots[previous].value = PublicKey.find_program_address(
                    [b"__event_authority"], self.program_id
                )[0]
            previous = path
            if slot.value or (slot.item["optional"] and slot.explicit_none):
                continue
            address = slot.item.get("address")
            if address is None and self._legacy and not slot.item["signer"]:
                address = _WELL_KNOWN_ACCOUNTS.get(path[-1])
            if address is not None:
                slot.value = _as_public_key(address)
            elif is_event_program:
                slot.value = self.program_id

    def _derive_pda(
        self,
        pda: dict[str, Any],
        path: tuple[str, ...],
        slots: dict[tuple[str, ...], _Slot],
        ix: dict[str, Any],
        args: dict[str, Any],
    ) -> PublicKey:
        def seed_bytes(seed: dict[str, Any]) -> bytes:
            if seed["kind"] == "const":
                return _seed_bytes(seed.get("type", "bytes"), seed["value"])
            parts = seed["path"].split(".")
            if seed["kind"] == "arg":
                return self._arg_seed(parts, ix, args)
            if seed["kind"] != "account":
                raise ValueError(f"unsupported seed kind {seed['kind']!r}")
            for base in (path[:-1], ()):  # Same group first, then the top level.
                for end in range(1, len(parts) + 1):
                    slot = slots.get((*base, *parts[:end]))
                    if slot is None:
                        continue
                    if end < len(parts):
                        raise ValueError(
                            f"seed {seed['path']!r} is stored in on-chain account data, "
                            "pass the address yourself"
                        )
                    if slot.value is None:
                        raise ValueError(f"it needs account {seed['path']!r}")
                    return bytes(slot.value)
            raise ValueError(f"seed {seed['path']!r} is not an account in the IDL")

        seeds = [seed_bytes(seed) for seed in pda["seeds"]]
        program = self.program_id
        if "program" in pda:
            program = PublicKey(seed_bytes(pda["program"]))
        return PublicKey.find_program_address(seeds, program)[0]

    def _arg_seed(
        self, parts: list[str], ix: dict[str, Any], args: dict[str, Any]
    ) -> bytes:
        value: Any = args
        fields = ix["args"]
        ty: Any = None
        for depth, part in enumerate(parts):
            if depth:
                ty = self._coder.resolve_alias(ty)
                body = (
                    self._coder.typedef(ty)["type"]
                    if isinstance(ty, dict) and "defined" in ty
                    else {}
                )
                fields = body.get("fields") or []
            names = [f["name"] for f in fields] if _is_named(fields) else []
            if part not in names or not isinstance(value, Mapping):
                raise ValueError(f"seed argument {'.'.join(parts)!r} was not found")
            value = _match_fields(value, names, names).get(part)
            ty = fields[names.index(part)]["type"]
        if value is None:
            raise ValueError(f"it needs argument {'.'.join(parts)!r}")
        return _seed_bytes(self._coder.resolve_alias(ty), value)

    def decode_instruction(self, data: bytes) -> DecodedInstruction:
        """Decode the data of one of this program's instructions.

        Args:
            data: Raw instruction data, discriminator included. RPC responses in
                ``json`` encoding hold it as Base58: use
                ``solathon.core.base58.b58decode``.

        Returns:
            A ``(name, args)`` named tuple.

        Raises:
            ValueError: No instruction has this discriminator, or the data is cut short.

        Example:
            >>> name, args = program.decode_instruction(ix.data)
        """
        data = bytes(data)
        match = _match_discriminator(
            ((n, bytes(ix["discriminator"])) for n, ix in self._instructions.items()),
            data,
        )
        if match is None:
            raise ValueError(
                f"No instruction of program {self.name!r} starts with {data[:8].hex()}"
            )
        name, discriminator = match
        codec = self._coder.fields(self._instructions[name]["args"])
        args = _decode(codec, data, len(discriminator), f"instruction {name!r}")
        return DecodedInstruction(name, args)

    # Accounts -----------------------------------------------------------

    def _account(self, name: str) -> tuple[str, _Entry]:
        name = _lookup(self._accounts, name, "account")
        return name, self._accounts[name]

    def _codec(self, name: str, entry: _Entry) -> _Codec:
        ty = {"defined": {"name": entry.type_name}}
        if self._is_zero_copy(entry):
            return self._zero_copy(name, ty).codec
        return self._coder.borsh(ty)

    def _is_zero_copy(self, entry: _Entry) -> bool:
        typedef = self._coder.types.get(entry.type_name, {})
        return typedef.get("serialization") in ("bytemuck", "bytemuckunsafe")

    def _zero_copy(self, name: str, ty: dict[str, Any]) -> _Layout:
        try:
            return self._coder.zero_copy(ty)
        except NotImplementedError as error:
            raise NotImplementedError(f"Zero-copy account {name!r}: {error}") from error

    def decode_account(self, name: str, data: bytes) -> Any:
        """Decode the data of an account of a known type.

        Args:
            name: Account type name from the IDL, such as ``"PoolState"``.
            data: Raw account data, discriminator included. Get it from
                ``client.get_account_info(address).decoded_data``.

        Returns:
            A dict of the account's fields with snake_case keys.

        Raises:
            ValueError: Unknown account name, wrong discriminator, or data cut short.
            NotImplementedError: The account's memory layout is not described well
                enough by the IDL (some zero-copy accounts).

        Example:
            >>> info = client.get_account_info(address)
            >>> program.decode_account("Counter", info.decoded_data)
            {'authority': PublicKey('...'), 'count': 5}
        """
        name, entry = self._account(name)
        data = bytes(data)
        if not data.startswith(entry.discriminator):
            other = self._match_account(data)
            raise ValueError(
                f"Not a {name!r} account: data starts with {data[:8].hex() or 'nothing'}, "
                f"expected {entry.discriminator.hex()}"
                + (f". It is a {other!r} account" if other else "")
            )
        codec = self._codec(name, entry)
        return _decode(codec, data, len(entry.discriminator), f"account {name!r}")

    def _match_account(self, data: bytes) -> str | None:
        table = ((name, entry.discriminator) for name, entry in self._accounts.items())
        match = _match_discriminator(table, data)
        return match[0] if match else None

    def decode_account_any(self, data: bytes) -> DecodedAccount:
        """Decode account data, picking the account type by its discriminator.

        Args:
            data: Raw account data, discriminator included.

        Returns:
            A ``(name, data)`` named tuple.

        Raises:
            ValueError: No account type has this discriminator, or data is cut short.

        Example:
            >>> name, fields = program.decode_account_any(data)
        """
        data = bytes(data)
        name = self._match_account(data)
        if name is None:
            raise ValueError(
                f"No account type of program {self.name!r} starts with {data[:8].hex()}"
            )
        return DecodedAccount(name, self.decode_account(name, data))

    def encode_account(self, name: str, value: Any) -> bytes:
        """Encode an account, discriminator included. Useful for test fixtures.

        Args:
            name: Account type name from the IDL.
            value: The account's fields, in the shape `decode_account` returns.

        Returns:
            The raw account data.

        Raises:
            ValueError: Unknown account name, or missing or invalid fields.

        Example:
            >>> data = program.encode_account("Counter", {"count": 5})
        """
        name, entry = self._account(name)
        writer = BorshWriter()
        writer.write_fixed_bytes(entry.discriminator)
        try:
            self._codec(name, entry).encode(writer, value)
        except ValueError as error:
            raise ValueError(f"Account {name!r}: {error}") from error
        return writer.to_bytes()

    def account_size(self, name: str) -> int:
        """Return the space an account needs in bytes, discriminator included.

        ``option`` and enum fields count at their largest size, like Anchor's
        ``InitSpace``.

        Args:
            name: Account type name from the IDL.

        Returns:
            The size in bytes, for `Client.get_minimum_balance_for_rent_exemption`.

        Raises:
            ValueError: Unknown account name, or the size depends on the content
                because of a ``string``, ``bytes`` or ``vec`` field.

        Example:
            >>> program.account_size("Counter")
            48
        """
        name, entry = self._account(name)
        ty = {"defined": {"name": entry.type_name}}
        try:
            size = (
                self._zero_copy(name, ty).size
                if self._is_zero_copy(entry)
                else self._coder.space(ty)
            )
        except ValueError as error:
            raise ValueError(f"Account {name!r} has no fixed size: {error}") from error
        return len(entry.discriminator) + size

    def account_filter(self, name: str) -> dict[str, Any]:
        """Return the ``get_program_accounts`` filter that selects one account type.

        Args:
            name: Account type name from the IDL.

        Returns:
            A ``memcmp`` filter on the account's discriminator.

        Raises:
            ValueError: Unknown account name, or the IDL has no discriminator for it.

        Example:
            >>> client.get_program_accounts(
            ...     program.program_id, filters=[program.account_filter("Counter")]
            ... )
        """
        name, entry = self._account(name)
        if not entry.discriminator:
            raise ValueError(f"Account {name!r} has no discriminator to filter by")
        return {"memcmp": {"offset": 0, "bytes": b58encode_str(entry.discriminator)}}

    # Events -------------------------------------------------------------

    def decode_event(self, data: bytes) -> Event:
        """Decode one event from its raw bytes.

        Use this for ``emit_cpi!`` events, which programs send as the data of an inner
        instruction to themselves. For ``emit!`` events use `decode_events`.

        Args:
            data: The event bytes, or the data of an ``emit_cpi!`` inner instruction.

        Returns:
            The `Event`.

        Raises:
            ValueError: No event has this discriminator, or the data is cut short.

        Example:
            >>> program.decode_event(b58decode(inner_ix["data"]))
            Event(name='Incremented', data={'count': 5})
        """
        data = bytes(data).removeprefix(_EVENT_CPI_TAG)
        event = self._decode_event(data)
        if event is None:
            raise ValueError(
                f"No event of program {self.name!r} starts with {data[:8].hex()}"
            )
        return event

    def _decode_event(self, data: bytes) -> Event | None:
        table = ((name, entry.discriminator) for name, entry in self._events.items())
        match = _match_discriminator(table, data)
        if match is None:
            return None
        name, discriminator = match
        codec = self._coder.borsh({"defined": {"name": self._events[name].type_name}})
        value = _decode(codec, data, len(discriminator), f"event {name!r}")
        return Event(name, value)

    def decode_events(self, log_lines: Iterable[str]) -> list[Event]:
        """Decode the ``emit!`` events in a transaction's logs.

        Events that other programs logged in the same transaction are skipped, as are
        events missing from the IDL.

        Args:
            log_lines: The transaction's ``logMessages``, or only its
                ``Program data: ...`` lines.

        Returns:
            The events in the order they were emitted.

        Raises:
            ValueError: An event of this program does not match its layout in the IDL.

        Example:
            >>> tx = client.get_transaction(signature)
            >>> program.decode_events(tx.meta.log_messages)
            [Event(name='Incremented', data={'count': 5})]
        """
        if isinstance(log_lines, str):
            raise ValueError("log_lines must be a list of log lines, not one str")
        program = str(self.program_id)
        stack: list[str] = []
        events = []
        for line in log_lines:
            if match := _INVOKE_LINE.match(line):
                del stack[int(match[2]) - 1 :]
                stack.append(match[1])
            elif line.startswith("Program data: "):
                if stack and stack[-1] != program:
                    continue
                try:
                    data = base64.b64decode(line[14:], validate=True)
                except binascii.Error:
                    continue
                if event := self._decode_event(data):
                    events.append(event)
            elif stack and _EXIT_LINE.match(line):
                stack.pop()
        return events

    # Errors -------------------------------------------------------------

    def error(self, code: int) -> ErrorInfo | None:
        """Explain a custom program error code.

        Args:
            code: The error number, such as ``6000`` (``0x1770`` in logs).

        Returns:
            The error from the IDL, or from Anchor's own errors (100 to 5000), or None
            when the code is in neither.

        Example:
            >>> program.error(2006)
            ErrorInfo(code=2006, name='ConstraintSeeds', message='A seeds ...')
        """
        for item in self.idl["errors"]:
            if item["code"] == code:
                return ErrorInfo(code, item["name"], item.get("msg") or item["name"])
        for line in _FRAMEWORK_ERRORS.strip().splitlines():
            number, name, message = line.split(" ", 2)
            if int(number) == code:
                return ErrorInfo(code, name, message)
        return None

    def parse_error(self, source: Any) -> ErrorInfo | None:
        """Find and explain this program's error in a failed transaction.

        Args:
            source: The `RPCRequestError` raised by the client, a
                ``simulate_transaction`` result, a transaction's ``meta.err``, or a list
                of log lines. Logs tell which program failed. Without logs the code is
                assumed to be from this program.

        Returns:
            The error, or None if there is no custom error code, the code is unknown,
            or the logs show that another program failed.

        Example:
            >>> try:
            ...     client.send_transaction(transaction)
            ... except RPCRequestError as error:
            ...     print(program.parse_error(error))
            ErrorInfo(code=6000, name='Unauthorized', message='...')
        """
        if isinstance(source, BaseException):
            parts = [getattr(source, name, None) for name in ("data", "error")]
            source = [*parts, str(source)]
        lines = _error_lines(source)
        for line in lines:
            # The first program to fail is the origin: its callers repeat the code.
            stripped = line.strip()
            if match := _FAILED_LINE.match(stripped):
                if match[1] != str(self.program_id):
                    return None
                return self.error(int(match[2], 16))
            if match := _ANY_FAILED_LINE.match(stripped):
                if match[1] != str(self.program_id):
                    return None
        for line in lines:
            if match := _CUSTOM_ERROR.search(line):
                return self.error(int(match[1], 16) if match[1] else int(match[2]))
        return None

    # Network ------------------------------------------------------------

    @classmethod
    def fetch(cls, client: Client, program_id: PublicKeyLike) -> Program:
        """Load a program using the IDL published on chain.

        Args:
            client: A `solathon.Client`.
            program_id: The program's address.

        Returns:
            The `Program`.

        Raises:
            ValueError: The program has not published an IDL.

        Example:
            >>> client = Client("https://api.mainnet-beta.solana.com")
            >>> pump_fun = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
            >>> program = Program.fetch(client, pump_fun)
        """
        return cls._from_fetched(fetch_idl(client, program_id), program_id)

    @classmethod
    async def fetch_async(
        cls, client: AsyncClient, program_id: PublicKeyLike
    ) -> Program:
        """Load a program using the IDL published on chain, with an `AsyncClient`.

        Args:
            client: A `solathon.AsyncClient`.
            program_id: The program's address.

        Returns:
            The `Program`.

        Raises:
            ValueError: The program has not published an IDL.

        Example:
            >>> program = await Program.fetch_async(client, address)
        """
        return cls._from_fetched(await fetch_idl_async(client, program_id), program_id)

    @classmethod
    def _from_fetched(
        cls, idl: dict[str, Any] | None, program_id: PublicKeyLike
    ) -> Program:
        if idl is None:
            raise ValueError(
                f"Program {_as_public_key(program_id)} has no IDL on chain. Get the IDL "
                "file from the project's repository and use Program(idl, program_id)"
            )
        return cls(idl, program_id)

    def fetch_account(
        self,
        client: Client,
        name: str,
        address: PublicKeyLike,
        *,
        commitment: str | None = "confirmed",
    ) -> Any:
        """Fetch an account and decode it.

        Args:
            client: A `solathon.Client`.
            name: Account type name from the IDL, such as ``"PoolState"``.
            address: The account's address.
            commitment: Commitment to read at. ``"confirmed"`` by default, so
                an account written a moment ago is visible.

        Returns:
            A dict of the account's fields, as from `decode_account`.

        Raises:
            ValueError: The account does not exist, belongs to another program, or has
                another type.

        Example:
            >>> program.fetch_account(client, "Counter", address)
            {'authority': PublicKey('...'), 'count': 5}
        """
        name = self._account(name)[0]
        key = _as_public_key(address)
        return self._decode_fetched(
            name, key, client.get_multiple_accounts([key], commitment=commitment)
        )

    async def fetch_account_async(
        self,
        client: AsyncClient,
        name: str,
        address: PublicKeyLike,
        *,
        commitment: str | None = "confirmed",
    ) -> Any:
        """Fetch an account with an `AsyncClient` and decode it.

        Args:
            client: A `solathon.AsyncClient`.
            name: Account type name from the IDL, such as ``"PoolState"``.
            address: The account's address.
            commitment: Commitment to read at (``"confirmed"`` by default).

        Returns:
            A dict of the account's fields, as from `decode_account`.

        Raises:
            ValueError: The account does not exist, belongs to another program, or has
                another type.

        Example:
            >>> await program.fetch_account_async(client, "Counter", address)
            {'authority': PublicKey('...'), 'count': 5}
        """
        name = self._account(name)[0]
        key = _as_public_key(address)
        response = await client.get_multiple_accounts([key], commitment=commitment)
        return self._decode_fetched(name, key, response)

    def _decode_fetched(self, name: str, address: PublicKey, response: Any) -> Any:
        account = _account_infos(response)[0]
        if account is None:
            raise ValueError(f"Account {address} does not exist")
        if account.owner != str(self.program_id):
            raise ValueError(
                f"Account {address} is owned by {account.owner}, not by "
                f"{self.name!r} ({self.program_id})"
            )
        return self.decode_account(name, account.decoded_data)


_INVOKE_LINE = re.compile(r"^Program (\w+) invoke \[(\d+)\]$")
_EXIT_LINE = re.compile(r"^Program \w+ (success$|failed)")
_PROGRAM_LOG_PREFIXES = ("Program log:", "Program data:", "Program return:")
_FAILED_LINE = re.compile(
    r"^Program ([1-9A-HJ-NP-Za-km-z]+) failed: custom program error: 0x([0-9a-fA-F]+)$"
)
_ANY_FAILED_LINE = re.compile(r"^Program ([1-9A-HJ-NP-Za-km-z]+) failed:")
_CUSTOM_ERROR = re.compile(
    r"custom program error: 0x([0-9a-fA-F]+)|\bCustom\b\D{0,4}(\d+)"
)


def _error_lines(value: Any) -> list[str]:
    lines: list[str] = []
    for text in _strings(value):
        for line in text.splitlines():
            if not line.lstrip().startswith(_PROGRAM_LOG_PREFIXES):
                lines.append(line)
    return lines


def _strings(value: Any) -> Iterable[str]:
    """Yield every string in a nested value, and ``{"Custom": code}`` as text."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        if isinstance(value.get("Custom"), int):
            yield f"Custom: {value['Custom']}"
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _decode(codec: _Codec, data: bytes, offset: int, what: str) -> Any:
    try:
        return codec.decode(BorshReader(data, offset))
    except RecursionError as error:
        raise ValueError(f"Cannot decode {what}: nested too deeply") from error
    except ValueError as error:
        raise ValueError(f"Cannot decode {what}: {error}") from error


# --------------------------------------------------------------------------
# On-chain IDLs
# --------------------------------------------------------------------------


def fetch_idl(client: Client, program_id: PublicKeyLike) -> dict[str, Any] | None:
    """Fetch the IDL a program has published on chain.

    Looks in the Program Metadata program (Anchor 1.0+) first, then in the legacy
    Anchor IDL account.

    Args:
        client: A `solathon.Client`.
        program_id: The program's address.

    Returns:
        The IDL as a dict, or None if the program has not published one.

    Raises:
        ValueError: An IDL account exists but cannot be read.

    Example:
        >>> idl = fetch_idl(client, program_id)
        >>> [ix["name"] for ix in idl["instructions"]]
        ['initialize', 'increment']
    """
    key = _as_public_key(program_id)
    return _read_idl(client.get_multiple_accounts(_idl_addresses(key)), key)


async def fetch_idl_async(
    client: AsyncClient, program_id: PublicKeyLike
) -> dict[str, Any] | None:
    """Fetch the IDL a program has published on chain, with an `AsyncClient`.

    Args:
        client: A `solathon.AsyncClient`.
        program_id: The program's address.

    Returns:
        The IDL as a dict, or None if the program has not published one.

    Raises:
        ValueError: An IDL account exists but cannot be read.

    Example:
        >>> idl = await fetch_idl_async(client, program_id)
    """
    key = _as_public_key(program_id)
    return _read_idl(await client.get_multiple_accounts(_idl_addresses(key)), key)


def _idl_addresses(program_id: PublicKey) -> list[PublicKey | str]:
    # The empty seed marks canonical metadata, which only the program's upgrade
    # authority can create.
    metadata, _ = PublicKey.find_program_address(
        [bytes(program_id), b"", b"idl".ljust(16, b"\0")], PROGRAM_METADATA_PROGRAM_ID
    )
    base, _ = PublicKey.find_program_address([], program_id)
    return [metadata, PublicKey.create_with_seed(base, "anchor:idl", program_id)]


def _account_infos(response: Any) -> list[Any]:
    """Return accounts from a client with or without ``clean_response``."""
    if isinstance(response, list):
        return response
    from .core.rpc import unwrap_rpc_envelope
    from .core.types.account_info import AccountInfo

    accounts = unwrap_rpc_envelope(response)["value"]
    return [AccountInfo(account) if account else None for account in accounts]


def _read_idl(response: Any, program_id: PublicKey) -> dict[str, Any] | None:
    metadata, legacy = _account_infos(response)
    if metadata and metadata.owner == str(PROGRAM_METADATA_PROGRAM_ID):
        return _parse_idl_json(_metadata_content(metadata.decoded_data, program_id))
    if legacy and legacy.owner == str(program_id):
        data = legacy.decoded_data
        if data.startswith(_IDL_ACCOUNT_DISCRIMINATOR) and len(data) >= 44:
            # Discriminator, 32-byte authority, u32 length, zlib data.
            end = 44 + int.from_bytes(data[40:44], "little")
            return _parse_idl_json(_inflate(data[44:end]))
    return None


def _metadata_content(data: bytes, program_id: PublicKey) -> bytes:
    """Return the document in a Program Metadata account (96-byte header)."""
    if len(data) < 96 or data[0] != 2 or data[1:33] != bytes(program_id):
        raise ValueError("The Program Metadata account of this program is not valid")
    encoding, compression, format_, source = data[83:87]
    if source != 0:
        raise ValueError(
            "The program's IDL is not stored on chain: its metadata account only "
            f"points to {data[96:].split(bytes(1))[0]!r}"
        )
    if format_ not in (0, 1) or encoding != 1:
        raise ValueError("The IDL in the Program Metadata account is not UTF-8 JSON")
    content = data[96 : 96 + int.from_bytes(data[87:91], "little")]
    return content if compression == 0 else _inflate(content)


def _inflate(data: bytes) -> bytes:
    """Decompress zlib or gzip data, refusing decompression bombs."""
    inflater = zlib.decompressobj(wbits=47)  # 47: detect a zlib or gzip header.
    try:
        result = inflater.decompress(data, _MAX_IDL_SIZE)
    except zlib.error as error:
        raise ValueError(f"The on-chain IDL is corrupt: {error}") from error
    if inflater.unconsumed_tail:
        raise ValueError("The on-chain IDL is larger than 16 MiB")
    if not inflater.eof:
        raise ValueError("The on-chain IDL is cut short")
    return result


def _parse_idl_json(content: bytes) -> dict[str, Any]:
    try:
        idl = json.loads(content)
    except ValueError as error:
        raise ValueError(f"The on-chain IDL is not valid JSON: {error}") from error
    if not isinstance(idl, dict):
        raise ValueError("The on-chain IDL is not a JSON object")
    return idl


__all__ = [
    "PROGRAM_METADATA_PROGRAM_ID",
    "DecodedAccount",
    "DecodedInstruction",
    "ErrorInfo",
    "Event",
    "Program",
    "Some",
    "fetch_idl",
    "fetch_idl_async",
]
