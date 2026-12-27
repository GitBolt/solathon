"""Pure-Python high-performance Solana versioned messages and transactions.

Implements v0 (Address Lookup Tables) and SIMD-0385 v1 (inline
TransactionConfig, 4096-byte limit) compilation, sanitization, signing,
verification, and binary wire serialization/deserialization in pure Python
with zero ``solders`` or Rust bindings.
"""

from __future__ import annotations

import struct
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

from .core.base58 import b58decode, b58encode_str
from .core.instructions import Instruction
from .core.message import (
    PUBLIC_KEY_LENGTH,
    CompiledInstruction,
    Message,
    MessageHeader,
    _append_shortvec,
    decode_length_at,
    encode_length,
)
from .keypair import Keypair
from .publickey import PublicKey, PublicKeyLike
from .signature import Signature, _signature_bytes
from .transaction import DEFAULT_SIGNATURE, PACKET_DATA_SIZE, SIGNATURE_LENGTH

LOOKUP_TABLE_META_SIZE = 56
LOOKUP_TABLE_MAX_ADDRESSES = 256
_U64_MAX = 0xFFFFFFFFFFFFFFFF
_U32_MAX = 0xFFFFFFFF

# SIMD-0385 v1 protocol constants (Agave 4.2)
V1_MAX_TRANSACTION_SIZE = 4096
V1_MAX_ADDRESSES = 64
V1_MAX_INSTRUCTIONS = 64
V1_MAX_SIGNATURES = 12
V1_MIN_HEAP_SIZE = 32_768
V1_MAX_HEAP_SIZE = 262_144
V1_DEFAULT_HEAP_SIZE = 32_768

# Config mask bit flags (SIMD-0385)
_V1_MASK_PRIORITY_FEE = 0b00011  # bits 0 and 1 (u64 = two 4-byte chunks)
_V1_MASK_COMPUTE_UNIT_LIMIT = 0b00100  # bit 2 (u32)
_V1_MASK_LOADED_ACCOUNTS_DATA_SIZE = 0b01000  # bit 3 (u32)
_V1_MASK_HEAP_SIZE = 0b10000  # bit 4 (u32)
_V1_MASK_KNOWN_BITS = 0b11111

_COMPUTE_BUDGET_PROGRAM_ID = PublicKey("ComputeBudget111111111111111111111111111111")

_PACK_U32 = struct.Struct("<I").pack
_PACK_U64 = struct.Struct("<Q").pack
_UNPACK_U32 = struct.Struct("<I").unpack_from
_UNPACK_U64 = struct.Struct("<Q").unpack_from
_PACK_V1_IX_HEADER = struct.Struct("<BBH").pack
_UNPACK_V1_IX_HEADER = struct.Struct("<BBH").unpack_from
_UNPACK_ALT_META = struct.Struct("<IQQBB").unpack_from


def _bounded_bytes(
    buffer: bytes | bytearray | memoryview, limit: int, name: str
) -> bytes:
    """Check the size of untrusted input before copying it."""
    size = buffer.nbytes if isinstance(buffer, memoryview) else len(buffer)
    if size > limit:
        raise ValueError(f"{name} exceeds the {limit}-byte limit")
    return buffer if type(buffer) is bytes else bytes(buffer)


def _public_key(value: PublicKeyLike) -> PublicKey:
    return value if isinstance(value, PublicKey) else PublicKey(value)


def _compiled_instruction(value: CompiledInstruction) -> CompiledInstruction:
    return CompiledInstruction(
        accounts=value.accounts
        if type(value.accounts) is bytes
        else bytes(value.accounts),
        program_id_index=value.program_id_index,
        data=value.data if type(value.data) is bytes else bytes(value.data),
    )


def _is_compute_budget_instruction(value: Instruction) -> bool:
    return _public_key(value.program_id) == _COMPUTE_BUDGET_PROGRAM_ID


@dataclass(frozen=True, slots=True)
class AddressLookupTableState:
    """Full decoded on-chain Address Lookup Table metadata and addresses."""

    deactivation_slot: int
    last_extended_slot: int
    last_extended_slot_start_index: int
    authority: PublicKey | None
    addresses: tuple[PublicKey, ...]

    @property
    def is_active(self) -> bool:
        """Return True if the lookup table has not been deactivated."""
        return self.deactivation_slot == _U64_MAX

    @classmethod
    def deserialize(
        cls, data: bytes | bytearray | memoryview
    ) -> AddressLookupTableState:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("Address lookup table account data must be bytes-like")
        raw = bytes(data) if type(data) is not bytes else data
        if len(raw) < LOOKUP_TABLE_META_SIZE:
            raise ValueError(
                "Address lookup table account data is shorter than its "
                f"{LOOKUP_TABLE_META_SIZE}-byte metadata region"
            )
        addresses_size = len(raw) - LOOKUP_TABLE_META_SIZE
        if addresses_size % PUBLIC_KEY_LENGTH:
            raise ValueError(
                "Address lookup table account data has a partial 32-byte address"
            )
        address_count = addresses_size // PUBLIC_KEY_LENGTH
        if address_count > LOOKUP_TABLE_MAX_ADDRESSES:
            raise ValueError(
                "Address lookup table account data contains more than "
                f"{LOOKUP_TABLE_MAX_ADDRESSES} addresses"
            )

        (
            type_index,
            deactivation_slot,
            last_extended_slot,
            last_extended_slot_start_index,
            authority_flag,
        ) = _UNPACK_ALT_META(raw, 0)

        if type_index != 1:
            raise ValueError(
                f"Invalid address lookup table account data: "
                f"expected LookupTable state discriminant 1, got {type_index}"
            )
        if authority_flag == 0:
            authority = None
        elif authority_flag == 1:
            authority = PublicKey._from_trusted_bytes(raw[22:54])
        else:
            raise ValueError(
                f"Invalid address lookup table account data: "
                f"invalid authority option tag {authority_flag}"
            )

        addresses = tuple(
            PublicKey._from_trusted_bytes(raw[pos : pos + PUBLIC_KEY_LENGTH])
            for pos in range(LOOKUP_TABLE_META_SIZE, len(raw), PUBLIC_KEY_LENGTH)
        )
        return cls(
            deactivation_slot=deactivation_slot,
            last_extended_slot=last_extended_slot,
            last_extended_slot_start_index=last_extended_slot_start_index,
            authority=authority,
            addresses=addresses,
        )


@dataclass(frozen=True, slots=True)
class AddressLookupTableAccount:
    """An address lookup table ready for v0 message compilation."""

    key: PublicKey
    addresses: Sequence[PublicKey]

    def __post_init__(self) -> None:
        key = _public_key(self.key)
        if isinstance(self.addresses, (str, bytes, bytearray, memoryview)):
            raise TypeError("addresses must be a sequence of public keys")
        addresses = tuple(_public_key(address) for address in self.addresses)
        if len(addresses) > LOOKUP_TABLE_MAX_ADDRESSES:
            raise ValueError(
                "An address lookup table cannot contain more than "
                f"{LOOKUP_TABLE_MAX_ADDRESSES} addresses"
            )
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "addresses", addresses)

    @classmethod
    def from_account_data(
        cls,
        key: PublicKeyLike,
        data: bytes | bytearray | memoryview,
    ) -> AddressLookupTableAccount:
        """Decode the data returned by ``getAccountInfo`` for a lookup table."""
        state = AddressLookupTableState.deserialize(data)
        return cls(_public_key(key), state.addresses)

    @classmethod
    def deserialize(
        cls,
        key: PublicKeyLike,
        data: bytes | bytearray | memoryview,
    ) -> AddressLookupTableAccount:
        """Alias for :meth:`from_account_data`."""
        return cls.from_account_data(key, data)


@dataclass(frozen=True, slots=True)
class MessageAddressTableLookup:
    account_key: PublicKey
    writable_indexes: bytes
    readonly_indexes: bytes

    def __post_init__(self) -> None:
        object.__setattr__(self, "account_key", _public_key(self.account_key))
        if not isinstance(
            self.writable_indexes, (bytes, bytearray, memoryview)
        ) or not isinstance(self.readonly_indexes, (bytes, bytearray, memoryview)):
            raise TypeError("Lookup table indexes must be bytes-like")
        object.__setattr__(self, "writable_indexes", bytes(self.writable_indexes))
        object.__setattr__(self, "readonly_indexes", bytes(self.readonly_indexes))

    def serialize(self) -> bytes:
        return b"".join(
            [
                self.account_key._bytes,
                encode_length(len(self.writable_indexes)),
                self.writable_indexes,
                encode_length(len(self.readonly_indexes)),
                self.readonly_indexes,
            ]
        )


@dataclass(frozen=True, slots=True)
class TransactionConfig:
    """Inline execution configuration for a SIMD-0385 v1 message.

    ``priority_fee`` is the transaction's total priority fee in lamports (not
    micro-lamports per compute unit). An unset limit means zero on chain, so
    :meth:`MessageV1.compile` requires a positive ``compute_unit_limit`` and
    ``loaded_accounts_data_size_limit``.
    """

    priority_fee: int | None = None
    compute_unit_limit: int | None = None
    loaded_accounts_data_size_limit: int | None = None
    heap_size: int | None = None

    def __post_init__(self) -> None:
        if self.priority_fee is not None:
            if isinstance(self.priority_fee, bool) or not isinstance(
                self.priority_fee, int
            ):
                raise TypeError("priority_fee must be an integer")
            if not 0 <= self.priority_fee <= _U64_MAX:
                raise ValueError("priority_fee must fit in u64")
        if self.compute_unit_limit is not None:
            if isinstance(self.compute_unit_limit, bool) or not isinstance(
                self.compute_unit_limit, int
            ):
                raise TypeError("compute_unit_limit must be an integer")
            if not 0 <= self.compute_unit_limit <= _U32_MAX:
                raise ValueError("compute_unit_limit must fit in u32")
        if self.loaded_accounts_data_size_limit is not None:
            if isinstance(self.loaded_accounts_data_size_limit, bool) or not isinstance(
                self.loaded_accounts_data_size_limit, int
            ):
                raise TypeError("loaded_accounts_data_size_limit must be an integer")
            if not 0 <= self.loaded_accounts_data_size_limit <= _U32_MAX:
                raise ValueError("loaded_accounts_data_size_limit must fit in u32")
        if self.heap_size is not None:
            if isinstance(self.heap_size, bool) or not isinstance(self.heap_size, int):
                raise TypeError("heap_size must be an integer")
            if not 0 <= self.heap_size <= _U32_MAX:
                raise ValueError("heap_size must fit in u32")
            if (
                self.heap_size < V1_MIN_HEAP_SIZE
                or self.heap_size > V1_MAX_HEAP_SIZE
                or self.heap_size % 1024 != 0
            ):
                raise ValueError(
                    f"heap_size must be a multiple of 1024 between "
                    f"{V1_MIN_HEAP_SIZE} and {V1_MAX_HEAP_SIZE}"
                )

    @property
    def mask(self) -> int:
        m = 0
        if self.priority_fee is not None:
            m |= _V1_MASK_PRIORITY_FEE
        if self.compute_unit_limit is not None:
            m |= _V1_MASK_COMPUTE_UNIT_LIMIT
        if self.loaded_accounts_data_size_limit is not None:
            m |= _V1_MASK_LOADED_ACCOUNTS_DATA_SIZE
        if self.heap_size is not None:
            m |= _V1_MASK_HEAP_SIZE
        return m

    def serialize_values(self) -> bytes:
        out = bytearray()
        if self.priority_fee is not None:
            out.extend(_PACK_U64(self.priority_fee))
        if self.compute_unit_limit is not None:
            out.extend(_PACK_U32(self.compute_unit_limit))
        if self.loaded_accounts_data_size_limit is not None:
            out.extend(_PACK_U32(self.loaded_accounts_data_size_limit))
        if self.heap_size is not None:
            out.extend(_PACK_U32(self.heap_size))
        return bytes(out)

    @classmethod
    def deserialize_values(
        cls, mask: int, buf: bytes, offset: int
    ) -> tuple[TransactionConfig, int]:
        if mask & ~_V1_MASK_KNOWN_BITS:
            raise ValueError(f"Unknown v1 TransactionConfigMask bits set: {mask:#x}")
        pf_bits = mask & _V1_MASK_PRIORITY_FEE
        if pf_bits not in (0, _V1_MASK_PRIORITY_FEE):
            raise ValueError(
                "Invalid v1 TransactionConfigMask: priority_fee requires both bits 0 and 1"
            )
        buf_len = len(buf)
        priority_fee = None
        compute_unit_limit = None
        loaded_accounts_data_size_limit = None
        heap_size = None

        if pf_bits == _V1_MASK_PRIORITY_FEE:
            if offset + 8 > buf_len:
                raise ValueError("v1 message ended inside priority_fee config")
            (priority_fee,) = _UNPACK_U64(buf, offset)
            offset += 8
        if mask & _V1_MASK_COMPUTE_UNIT_LIMIT:
            if offset + 4 > buf_len:
                raise ValueError("v1 message ended inside compute_unit_limit config")
            (compute_unit_limit,) = _UNPACK_U32(buf, offset)
            offset += 4
        if mask & _V1_MASK_LOADED_ACCOUNTS_DATA_SIZE:
            if offset + 4 > buf_len:
                raise ValueError(
                    "v1 message ended inside loaded_accounts_data_size_limit config"
                )
            (loaded_accounts_data_size_limit,) = _UNPACK_U32(buf, offset)
            offset += 4
        if mask & _V1_MASK_HEAP_SIZE:
            if offset + 4 > buf_len:
                raise ValueError("v1 message ended inside heap_size config")
            (heap_size,) = _UNPACK_U32(buf, offset)
            offset += 4

        return (
            cls(
                priority_fee=priority_fee,
                compute_unit_limit=compute_unit_limit,
                loaded_accounts_data_size_limit=loaded_accounts_data_size_limit,
                heap_size=heap_size,
            ),
            offset,
        )

    def validate_for_execution(self) -> None:
        if self.compute_unit_limit is None or self.compute_unit_limit <= 0:
            raise ValueError(
                "MessageV1 requires an explicit positive compute_unit_limit"
            )
        if (
            self.loaded_accounts_data_size_limit is None
            or self.loaded_accounts_data_size_limit <= 0
        ):
            raise ValueError(
                "MessageV1 requires an explicit positive "
                "loaded_accounts_data_size_limit"
            )


class MessageV0(Message):
    """A pure-Python v0 message with Address Lookup Table (ALT) support."""

    VERSION = 0
    VERSION_PREFIX = b"\x80"

    __slots__ = ("address_table_lookups",)

    def __init__(
        self,
        header: MessageHeader,
        account_keys: Sequence[PublicKeyLike],
        instructions: Sequence[CompiledInstruction],
        recent_blockhash: str,
        address_table_lookups: Sequence[MessageAddressTableLookup],
    ) -> None:
        normalized_instructions = [
            _compiled_instruction(instruction) for instruction in instructions
        ]
        super().__init__(
            header,
            [_public_key(key) for key in account_keys],
            normalized_instructions,
            str(recent_blockhash),
        )
        self.address_table_lookups: list[MessageAddressTableLookup] = list(
            address_table_lookups
        )

    @property
    def static_account_keys(self) -> list[PublicKey]:
        return self.account_keys

    @property
    def _loaded_writable_count(self) -> int:
        return sum(
            len(lookup.writable_indexes) for lookup in self.address_table_lookups
        )

    @property
    def _loaded_readonly_count(self) -> int:
        return sum(
            len(lookup.readonly_indexes) for lookup in self.address_table_lookups
        )

    def is_account_signer(self, index: int) -> bool:
        total = (
            len(self.account_keys)
            + self._loaded_writable_count
            + self._loaded_readonly_count
        )
        if not 0 <= index < total:
            raise IndexError("Account index is outside the message")
        if index >= len(self.account_keys):
            return False
        return super().is_account_signer(index)

    def is_account_writable(self, index: int) -> bool:
        static_count = len(self.account_keys)
        total = static_count + self._loaded_writable_count + self._loaded_readonly_count
        if not 0 <= index < total:
            raise IndexError("Account index is outside the message")
        if index < static_count:
            return super().is_account_writable(index)
        return index < static_count + self._loaded_writable_count

    def sanitize(self) -> None:
        static_count = len(self.account_keys)
        loaded_writable = self._loaded_writable_count
        loaded_readonly = self._loaded_readonly_count
        total_accounts = static_count + loaded_writable + loaded_readonly

        if total_accounts > 256:
            raise ValueError("Invalid MessageV0: total account keys exceed 256")

        h = self.header
        if not (0 <= h.num_required_signatures <= 255):
            raise ValueError("Invalid MessageV0: num_required_signatures out of range")
        if not (0 <= h.num_readonly_signed_accounts <= 255):
            raise ValueError(
                "Invalid MessageV0: num_readonly_signed_accounts out of range"
            )
        if not (0 <= h.num_readonly_unsigned_accounts <= 255):
            raise ValueError(
                "Invalid MessageV0: num_readonly_unsigned_accounts out of range"
            )
        if h.num_required_signatures + h.num_readonly_unsigned_accounts > static_count:
            raise ValueError(
                "Invalid MessageV0: header counts exceed static account keys"
            )
        if h.num_readonly_signed_accounts >= h.num_required_signatures:
            raise ValueError("Invalid MessageV0: fee payer must be a writable signer")
        signer_keys = self.account_keys[: h.num_required_signatures]
        if len(set(signer_keys)) != len(signer_keys):
            raise ValueError("Invalid MessageV0: duplicate required signers")

        for lookup in self.address_table_lookups:
            if not lookup.writable_indexes and not lookup.readonly_indexes:
                raise ValueError(
                    "Invalid MessageV0: address table lookup must reference at least one account"
                )

        for ix in self.instructions:
            if not (0 <= ix.program_id_index < static_count):
                raise ValueError(
                    "Invalid MessageV0: instruction program_id_index is out of bounds"
                )
            if ix.program_id_index == 0:
                raise ValueError(
                    "Invalid MessageV0: fee payer cannot be invoked as a program"
                )
            for acct_idx in ix.accounts:
                if not (0 <= acct_idx < total_accounts):
                    raise ValueError(
                        "Invalid MessageV0: instruction account index is out of bounds"
                    )

    @classmethod
    def compile(
        cls,
        payer: PublicKeyLike,
        instructions: Iterable[Instruction],
        recent_blockhash: str,
        lookup_tables: Iterable[AddressLookupTableAccount] = (),
    ) -> MessageV0:
        payer_key = _public_key(payer)
        instruction_list = list(instructions)
        for ix in instruction_list:
            if not isinstance(ix, Instruction):
                raise TypeError("Instructions must be Instruction objects")

        table_list = list(lookup_tables)
        if not all(
            isinstance(table, AddressLookupTableAccount) for table in table_list
        ):
            raise TypeError(
                "lookup_tables must contain AddressLookupTableAccount objects"
            )
        # Indexes resolve against one on-chain account, so snapshots must agree.
        unique_tables: dict[PublicKey, AddressLookupTableAccount] = {}
        for table in table_list:
            if unique_tables.setdefault(table.key, table).addresses != table.addresses:
                raise ValueError(
                    f"Lookup table {table.key} was supplied more than once with "
                    "different addresses; pass only its latest state"
                )

        # Validate blockhash early
        bh_str = str(recent_blockhash)
        if len(b58decode(bh_str)) != PUBLIC_KEY_LENGTH:
            raise ValueError("Could not compile MessageV0: invalid recent blockhash")

        # Step 1: Collect unique accounts, tracking signer, writable, and invoked status.
        # Matches Solana's CompileKeys canonical ordering & ALT compression rules:
        # - Fee payer, signers, and invoked program IDs MUST stay in static_account_keys.
        # - Non-signer, non-invoked accounts can be compressed into lookup tables.
        is_signer_map: dict[PublicKey, bool] = {payer_key: True}
        is_writable_map: dict[PublicKey, bool] = {payer_key: True}
        is_invoked_map: dict[PublicKey, bool] = {}

        for ix in instruction_list:
            prog_key = _public_key(ix.program_id)
            is_invoked_map[prog_key] = True
            if prog_key not in is_signer_map:
                is_signer_map[prog_key] = False
                is_writable_map[prog_key] = False

            for meta in ix.keys:
                pk = _public_key(meta.public_key)
                if pk in is_signer_map:
                    if meta.is_signer:
                        is_signer_map[pk] = True
                    if meta.is_writable:
                        is_writable_map[pk] = True
                else:
                    is_signer_map[pk] = meta.is_signer
                    is_writable_map[pk] = meta.is_writable

        # Partition accounts (preserving insertion/deterministic order; payer always first).
        writable_signers: list[PublicKey] = [payer_key]
        readonly_signers: list[PublicKey] = []
        writable_non_signers: list[PublicKey] = []
        readonly_non_signers: list[PublicKey] = []

        for pk, signer_flag in is_signer_map.items():
            if pk == payer_key:
                continue
            writable_flag = is_writable_map[pk]
            if signer_flag:
                if writable_flag:
                    writable_signers.append(pk)
                else:
                    readonly_signers.append(pk)
            elif writable_flag:
                writable_non_signers.append(pk)
            else:
                readonly_non_signers.append(pk)

        # Step 2: Match eligible non-signer, non-invoked accounts against lookup tables.
        remaining_writable = {
            pk for pk in writable_non_signers if not is_invoked_map.get(pk, False)
        }
        remaining_readonly = {
            pk for pk in readonly_non_signers if not is_invoked_map.get(pk, False)
        }

        lookups: list[MessageAddressTableLookup] = []
        loaded_writable: list[PublicKey] = []
        loaded_readonly: list[PublicKey] = []

        for table in unique_tables.values():
            if not remaining_writable and not remaining_readonly:
                break
            w_idx = bytearray()
            r_idx = bytearray()
            for idx, addr in enumerate(table.addresses):
                if addr in remaining_writable:
                    w_idx.append(idx)
                    loaded_writable.append(addr)
                    remaining_writable.remove(addr)
                elif addr in remaining_readonly:
                    r_idx.append(idx)
                    loaded_readonly.append(addr)
                    remaining_readonly.remove(addr)
            if w_idx or r_idx:
                lookups.append(
                    MessageAddressTableLookup(
                        account_key=table.key,
                        writable_indexes=bytes(w_idx),
                        readonly_indexes=bytes(r_idx),
                    )
                )

        loaded_set = set(loaded_writable) | set(loaded_readonly)
        static_writable_non_signers = [
            pk for pk in writable_non_signers if pk not in loaded_set
        ]
        static_readonly_non_signers = [
            pk for pk in readonly_non_signers if pk not in loaded_set
        ]

        static_keys = [
            *writable_signers,
            *readonly_signers,
            *static_writable_non_signers,
            *static_readonly_non_signers,
        ]
        all_keys = [*static_keys, *loaded_writable, *loaded_readonly]
        if len(all_keys) > 256:
            raise ValueError(
                "Could not compile MessageV0: transaction exceeds 256 accounts"
            )

        key_index = {pk: idx for idx, pk in enumerate(all_keys)}
        compiled_instructions = [
            CompiledInstruction(
                accounts=bytes(
                    key_index[_public_key(meta.public_key)] for meta in ix.keys
                ),
                program_id_index=key_index[_public_key(ix.program_id)],
                data=ix.data if type(ix.data) is bytes else bytes(ix.data),
            )
            for ix in instruction_list
        ]

        header = MessageHeader(
            num_required_signatures=len(writable_signers) + len(readonly_signers),
            num_readonly_signed_accounts=len(readonly_signers),
            num_readonly_unsigned_accounts=len(static_readonly_non_signers),
        )
        message = cls(
            header=header,
            account_keys=static_keys,
            instructions=compiled_instructions,
            recent_blockhash=bh_str,
            address_table_lookups=lookups,
        )
        message.sanitize()
        return message

    def serialize(self) -> bytes:
        self.sanitize()
        recent_blockhash = b58decode(self.recent_blockhash)
        if len(recent_blockhash) != PUBLIC_KEY_LENGTH:
            raise ValueError("Invalid MessageV0: recent blockhash must be 32 bytes")

        h = self.header
        out = bytearray()
        out.append(0x80)
        out.append(h.num_required_signatures)
        out.append(h.num_readonly_signed_accounts)
        out.append(h.num_readonly_unsigned_accounts)

        _append_shortvec(out, len(self.account_keys))
        for pk in self.account_keys:
            out.extend(pk._bytes)

        out.extend(recent_blockhash)

        _append_shortvec(out, len(self.instructions))
        for ix in self.instructions:
            out.append(ix.program_id_index)
            accounts = ix.accounts if type(ix.accounts) is bytes else bytes(ix.accounts)
            _append_shortvec(out, len(accounts))
            out.extend(accounts)
            data = ix.data if type(ix.data) is bytes else bytes(ix.data)
            _append_shortvec(out, len(data))
            out.extend(data)

        _append_shortvec(out, len(self.address_table_lookups))
        for lookup in self.address_table_lookups:
            out.extend(lookup.account_key._bytes)
            _append_shortvec(out, len(lookup.writable_indexes))
            out.extend(lookup.writable_indexes)
            _append_shortvec(out, len(lookup.readonly_indexes))
            out.extend(lookup.readonly_indexes)

        return bytes(out)

    @classmethod
    def _from_buffer_at(
        cls,
        raw: bytes,
        offset: int,
        *,
        sanitize: bool = True,
    ) -> tuple[MessageV0, int]:
        buf_len = len(raw)
        if offset >= buf_len or raw[offset] != 0x80:
            raise ValueError("Buffer does not contain a v0 message")
        offset += 1

        if offset + 3 > buf_len:
            raise ValueError("Invalid MessageV0: buffer ended inside header")
        header = MessageHeader(raw[offset], raw[offset + 1], raw[offset + 2])
        offset += 3

        num_keys, offset = decode_length_at(raw, offset)
        keys_end = offset + num_keys * PUBLIC_KEY_LENGTH
        if keys_end > buf_len:
            raise ValueError("Invalid MessageV0: buffer ended inside account keys")
        account_keys = [
            PublicKey._from_trusted_bytes(raw[pos : pos + PUBLIC_KEY_LENGTH])
            for pos in range(offset, keys_end, PUBLIC_KEY_LENGTH)
        ]
        offset = keys_end

        if offset + PUBLIC_KEY_LENGTH > buf_len:
            raise ValueError("Invalid MessageV0: buffer ended inside recent blockhash")
        recent_blockhash = b58encode_str(raw[offset : offset + PUBLIC_KEY_LENGTH])
        offset += PUBLIC_KEY_LENGTH

        num_instructions, offset = decode_length_at(raw, offset)
        instructions: list[CompiledInstruction] = []
        for _ in range(num_instructions):
            if offset >= buf_len:
                raise ValueError("Invalid MessageV0: buffer ended inside instruction")
            program_id_index = raw[offset]
            offset += 1

            num_accounts, offset = decode_length_at(raw, offset)
            accounts_end = offset + num_accounts
            if accounts_end > buf_len:
                raise ValueError(
                    "Invalid MessageV0: buffer ended inside instruction accounts"
                )
            accounts = raw[offset:accounts_end]
            offset = accounts_end

            data_len, offset = decode_length_at(raw, offset)
            data_end = offset + data_len
            if data_end > buf_len:
                raise ValueError(
                    "Invalid MessageV0: buffer ended inside instruction data"
                )
            data = raw[offset:data_end]
            offset = data_end

            instructions.append(
                CompiledInstruction(
                    accounts=accounts,
                    program_id_index=program_id_index,
                    data=data,
                )
            )

        num_lookups, offset = decode_length_at(raw, offset)
        lookups: list[MessageAddressTableLookup] = []
        for _ in range(num_lookups):
            if offset + PUBLIC_KEY_LENGTH > buf_len:
                raise ValueError(
                    "Invalid MessageV0: buffer ended inside address table lookup"
                )
            table_key = PublicKey._from_trusted_bytes(
                raw[offset : offset + PUBLIC_KEY_LENGTH]
            )
            offset += PUBLIC_KEY_LENGTH

            w_len, offset = decode_length_at(raw, offset)
            if offset + w_len > buf_len:
                raise ValueError(
                    "Invalid MessageV0: buffer ended inside writable lookup indexes"
                )
            w_idx = raw[offset : offset + w_len]
            offset += w_len

            r_len, offset = decode_length_at(raw, offset)
            if offset + r_len > buf_len:
                raise ValueError(
                    "Invalid MessageV0: buffer ended inside readonly lookup indexes"
                )
            r_idx = raw[offset : offset + r_len]
            offset += r_len

            lookups.append(MessageAddressTableLookup(table_key, w_idx, r_idx))

        message = cls(header, account_keys, instructions, recent_blockhash, lookups)
        if sanitize:
            message.sanitize()
        return message, offset

    @classmethod
    def from_buffer(cls, buffer: bytes | bytearray | memoryview) -> MessageV0:
        if not isinstance(buffer, (bytes, bytearray, memoryview)):
            raise TypeError("Versioned message buffer must be bytes-like")
        raw = _bounded_bytes(buffer, PACKET_DATA_SIZE, "MessageV0 buffer")
        message, end_offset = cls._from_buffer_at(raw, 0, sanitize=True)
        if end_offset != len(raw):
            raise ValueError("Invalid MessageV0: trailing bytes after message")
        return message


class MessageV1(Message):
    """A SIMD-0385 v1 message with inline execution limits.

    V1 messages do not support address lookup tables. :meth:`compile` rejects
    Compute Budget program instructions because v1 carries those settings inline
    via :class:`TransactionConfig`. The cluster accepts them as no-ops, so
    messages parsed from the wire may still contain them.
    """

    VERSION = 1
    VERSION_PREFIX = b"\x81"
    MAX_TRANSACTION_SIZE = V1_MAX_TRANSACTION_SIZE
    MAX_ADDRESSES = V1_MAX_ADDRESSES
    MAX_INSTRUCTIONS = V1_MAX_INSTRUCTIONS
    MAX_SIGNATURES = V1_MAX_SIGNATURES
    MIN_HEAP_SIZE = V1_MIN_HEAP_SIZE
    MAX_HEAP_SIZE = V1_MAX_HEAP_SIZE
    DEFAULT_HEAP_SIZE = V1_DEFAULT_HEAP_SIZE

    __slots__ = ("config",)

    def __init__(
        self,
        header: MessageHeader,
        account_keys: Sequence[PublicKeyLike],
        instructions: Sequence[CompiledInstruction],
        recent_blockhash: str,
        config: TransactionConfig,
        address_table_lookups: Sequence[object] = (),
    ) -> None:
        if address_table_lookups:
            raise ValueError("MessageV1 does not support address lookup tables")
        if not isinstance(config, TransactionConfig):
            raise TypeError("config must be a TransactionConfig")
        normalized_instructions = [
            _compiled_instruction(instruction) for instruction in instructions
        ]
        super().__init__(
            header,
            [_public_key(key) for key in account_keys],
            normalized_instructions,
            str(recent_blockhash),
        )
        self.config = config

    @property
    def static_account_keys(self) -> list[PublicKey]:
        return self.account_keys

    @property
    def lifetime_specifier(self) -> str:
        return self.recent_blockhash

    @property
    def address_table_lookups(self) -> tuple[MessageAddressTableLookup, ...]:
        return ()

    def sanitize(self) -> None:
        num_keys = len(self.account_keys)
        num_ixs = len(self.instructions)
        h = self.header

        if num_keys > self.MAX_ADDRESSES:
            raise ValueError(
                f"Invalid MessageV1: account_keys ({num_keys}) exceeds {self.MAX_ADDRESSES}"
            )
        if num_ixs > self.MAX_INSTRUCTIONS:
            raise ValueError(
                f"Invalid MessageV1: instructions ({num_ixs}) exceeds {self.MAX_INSTRUCTIONS}"
            )
        if not (1 <= h.num_required_signatures <= self.MAX_SIGNATURES):
            raise ValueError(
                f"Invalid MessageV1: num_required_signatures must be 1..{self.MAX_SIGNATURES}"
            )
        if h.num_readonly_signed_accounts >= h.num_required_signatures:
            raise ValueError("Invalid MessageV1: fee payer must be a writable signer")
        if h.num_required_signatures + h.num_readonly_unsigned_accounts > num_keys:
            raise ValueError(
                "Invalid MessageV1: header counts exceed account_keys length"
            )
        if len(set(self.account_keys)) != num_keys:
            raise ValueError("Invalid MessageV1: account_keys contains duplicates")

        for ix in self.instructions:
            if not (0 <= ix.program_id_index < num_keys):
                raise ValueError(
                    "Invalid MessageV1: instruction program_id_index is out of bounds"
                )
            if ix.program_id_index == 0:
                raise ValueError(
                    "Invalid MessageV1: fee payer cannot be invoked as a program"
                )
            if len(ix.accounts) > 255:
                raise ValueError("Invalid MessageV1: instruction accounts exceed 255")
            if len(ix.data) > 65535:
                raise ValueError(
                    "Invalid MessageV1: instruction data exceeds 65535 bytes"
                )
            for acct_idx in ix.accounts:
                if not (0 <= acct_idx < num_keys):
                    raise ValueError(
                        "Invalid MessageV1: instruction account index is out of bounds"
                    )

    @classmethod
    def compile(
        cls,
        payer: PublicKeyLike,
        instructions: Iterable[Instruction],
        recent_blockhash: str,
        config: TransactionConfig,
        lookup_tables: Iterable[object] = (),
    ) -> MessageV1:
        if list(lookup_tables):
            raise ValueError("MessageV1 does not support address lookup tables")
        if not isinstance(config, TransactionConfig):
            raise TypeError("config must be a TransactionConfig")
        config.validate_for_execution()

        instruction_list = list(instructions)
        for ix in instruction_list:
            if not isinstance(ix, Instruction):
                raise TypeError("Instructions must be Instruction objects")
        if any(_is_compute_budget_instruction(item) for item in instruction_list):
            raise ValueError(
                "Compute Budget program instructions are no-ops in MessageV1; "
                "set their values on TransactionConfig instead"
            )

        payer_key = _public_key(payer)
        bh_str = str(recent_blockhash)
        if len(b58decode(bh_str)) != PUBLIC_KEY_LENGTH:
            raise ValueError("Could not compile MessageV1: invalid recent blockhash")

        is_signer_map: dict[PublicKey, bool] = {payer_key: True}
        is_writable_map: dict[PublicKey, bool] = {payer_key: True}

        for ix in instruction_list:
            prog_key = _public_key(ix.program_id)
            if prog_key not in is_signer_map:
                is_signer_map[prog_key] = False
                is_writable_map[prog_key] = False
            for meta in ix.keys:
                pk = _public_key(meta.public_key)
                if pk in is_signer_map:
                    if meta.is_signer:
                        is_signer_map[pk] = True
                    if meta.is_writable:
                        is_writable_map[pk] = True
                else:
                    is_signer_map[pk] = meta.is_signer
                    is_writable_map[pk] = meta.is_writable

        writable_signers: list[PublicKey] = [payer_key]
        readonly_signers: list[PublicKey] = []
        writable_non_signers: list[PublicKey] = []
        readonly_non_signers: list[PublicKey] = []

        for pk, signer_flag in is_signer_map.items():
            if pk == payer_key:
                continue
            writable_flag = is_writable_map[pk]
            if signer_flag:
                if writable_flag:
                    writable_signers.append(pk)
                else:
                    readonly_signers.append(pk)
            elif writable_flag:
                writable_non_signers.append(pk)
            else:
                readonly_non_signers.append(pk)

        account_keys = [
            *writable_signers,
            *readonly_signers,
            *writable_non_signers,
            *readonly_non_signers,
        ]
        key_index = {pk: idx for idx, pk in enumerate(account_keys)}
        compiled_instructions = [
            CompiledInstruction(
                accounts=bytes(
                    key_index[_public_key(meta.public_key)] for meta in ix.keys
                ),
                program_id_index=key_index[_public_key(ix.program_id)],
                data=ix.data if type(ix.data) is bytes else bytes(ix.data),
            )
            for ix in instruction_list
        ]

        header = MessageHeader(
            num_required_signatures=len(writable_signers) + len(readonly_signers),
            num_readonly_signed_accounts=len(readonly_signers),
            num_readonly_unsigned_accounts=len(readonly_non_signers),
        )
        message = cls(
            header=header,
            account_keys=account_keys,
            instructions=compiled_instructions,
            recent_blockhash=bh_str,
            config=config,
        )
        message.sanitize()
        return message

    def serialize(self) -> bytes:
        """Serialize SIMD-0385 v1 message into canonical binary layout."""
        self.sanitize()
        lifetime = b58decode(self.recent_blockhash)
        if len(lifetime) != PUBLIC_KEY_LENGTH:
            raise ValueError("Invalid MessageV1: lifetime_specifier must be 32 bytes")

        h = self.header
        out = bytearray()
        # 1. Version byte (0x81)
        out.append(0x81)
        # 2. Legacy header (3 bytes)
        out.append(h.num_required_signatures)
        out.append(h.num_readonly_signed_accounts)
        out.append(h.num_readonly_unsigned_accounts)
        # 3. TransactionConfigMask (u32 LE)
        out.extend(_PACK_U32(self.config.mask))
        # 4. LifetimeSpecifier (32 bytes)
        out.extend(lifetime)
        # 5. NumInstructions (u8) + NumAddresses (u8)
        out.append(len(self.instructions))
        out.append(len(self.account_keys))
        # 6. Inline addresses
        for pk in self.account_keys:
            out.extend(pk._bytes)
        # 7. ConfigValues (4-byte aligned slots according to popcount(mask))
        out.extend(self.config.serialize_values())
        # 8. InstructionHeaders: [(program_id_index: u8, num_accounts: u8, data_len: u16 LE)]
        payloads = bytearray()
        for ix in self.instructions:
            accounts = ix.accounts if type(ix.accounts) is bytes else bytes(ix.accounts)
            data = ix.data if type(ix.data) is bytes else bytes(ix.data)
            out.extend(
                _PACK_V1_IX_HEADER(ix.program_id_index, len(accounts), len(data))
            )
            payloads.extend(accounts)
            payloads.extend(data)
        # 9. InstructionPayloads
        out.extend(payloads)
        return bytes(out)

    @classmethod
    def _from_buffer_at(
        cls,
        raw: bytes,
        offset: int,
        *,
        sanitize: bool = True,
    ) -> tuple[MessageV1, int]:
        buf_len = len(raw)
        if offset >= buf_len or raw[offset] != 0x81:
            raise ValueError("Buffer does not contain a v1 message")
        # Fixed header size: 1 (ver) + 3 (header) + 4 (mask) + 32 (lifetime) + 2 (counts) = 42
        if offset + 42 > buf_len:
            raise ValueError("Invalid MessageV1: buffer too short for header")

        header = MessageHeader(raw[offset + 1], raw[offset + 2], raw[offset + 3])
        (mask,) = _UNPACK_U32(raw, offset + 4)
        lifetime = b58encode_str(raw[offset + 8 : offset + 40])
        num_instructions = raw[offset + 40]
        num_addresses = raw[offset + 41]
        offset += 42

        if num_addresses > cls.MAX_ADDRESSES:
            raise ValueError(
                f"Invalid MessageV1: address count {num_addresses} exceeds {cls.MAX_ADDRESSES}"
            )
        if num_instructions > cls.MAX_INSTRUCTIONS:
            raise ValueError(
                f"Invalid MessageV1: instruction count {num_instructions} exceeds {cls.MAX_INSTRUCTIONS}"
            )

        keys_end = offset + num_addresses * PUBLIC_KEY_LENGTH
        if keys_end > buf_len:
            raise ValueError("Invalid MessageV1: buffer ended inside addresses")
        account_keys = [
            PublicKey._from_trusted_bytes(raw[pos : pos + PUBLIC_KEY_LENGTH])
            for pos in range(offset, keys_end, PUBLIC_KEY_LENGTH)
        ]
        offset = keys_end

        config, offset = TransactionConfig.deserialize_values(mask, raw, offset)

        ix_headers_end = offset + num_instructions * 4
        if ix_headers_end > buf_len:
            raise ValueError(
                "Invalid MessageV1: buffer ended inside instruction headers"
            )
        ix_headers = [
            _UNPACK_V1_IX_HEADER(raw, pos) for pos in range(offset, ix_headers_end, 4)
        ]
        offset = ix_headers_end

        instructions: list[CompiledInstruction] = []
        for program_id_index, num_accounts, data_len in ix_headers:
            payload_end = offset + num_accounts + data_len
            if payload_end > buf_len:
                raise ValueError(
                    "Invalid MessageV1: buffer ended inside instruction payloads"
                )
            accounts = raw[offset : offset + num_accounts]
            offset += num_accounts
            data = raw[offset : offset + data_len]
            offset += data_len
            instructions.append(
                CompiledInstruction(
                    accounts=accounts,
                    program_id_index=program_id_index,
                    data=data,
                )
            )

        message = cls(header, account_keys, instructions, lifetime, config)
        if sanitize:
            message.sanitize()
        return message, offset

    @classmethod
    def from_buffer(cls, buffer: bytes | bytearray | memoryview) -> MessageV1:
        if not isinstance(buffer, (bytes, bytearray, memoryview)):
            raise TypeError("Versioned message buffer must be bytes-like")
        raw = _bounded_bytes(buffer, cls.MAX_TRANSACTION_SIZE, "MessageV1 buffer")
        message, end_offset = cls._from_buffer_at(raw, 0, sanitize=True)
        if end_offset != len(raw):
            raise ValueError("Invalid MessageV1: trailing bytes after message")
        return message


VersionedMessage = MessageV0 | MessageV1


class VersionedTransaction:
    """A pure-Python signed v0 or v1 transaction."""

    __slots__ = ("message", "signers", "signatures", "_trusted_sigs")

    def __init__(
        self,
        message: VersionedMessage,
        signers: Iterable[Keypair] = (),
    ) -> None:
        if not isinstance(message, (MessageV0, MessageV1)):
            raise TypeError("message must be a v0 or v1 message")
        self.message: VersionedMessage = message
        self.signers: list[Keypair] = list(signers)
        if not all(isinstance(signer, Keypair) for signer in self.signers):
            raise TypeError("signers must contain Keypair objects")
        self.signatures: list[bytes] = [
            DEFAULT_SIGNATURE for _ in range(message.header.num_required_signatures)
        ]
        self._trusted_sigs: tuple[bytes, tuple[bytes, ...]] | None = None

    @property
    def recent_blockhash(self) -> str:
        return self.message.recent_blockhash

    @property
    def version(self) -> int:
        return self.message.VERSION

    def _message_data(self) -> bytes:
        return self.message.serialize()

    def _required_signer_keys(self) -> list[PublicKey]:
        count = self.message.header.num_required_signatures
        return self.message.static_account_keys[:count]

    def _freeze_signatures(self) -> None:
        """Replace mutable buffers so the trust cache compares real snapshots."""
        if any(type(signature) is not bytes for signature in self.signatures):
            self.signatures = [_signature_bytes(value) for value in self.signatures]

    def _check_signature_count(self) -> None:
        if len(self.signatures) != self.message.header.num_required_signatures:
            raise ValueError("Signature count does not match the versioned message")

    def sign(self) -> None:
        self._freeze_signatures()
        self._check_signature_count()
        message_data = self._message_data()
        signer_indices = {
            public_key: index
            for index, public_key in enumerate(self._required_signer_keys())
        }
        fresh: set[int] = set()
        for signer in self.signers:
            index = signer_indices.get(signer.public_key)
            if index is None:
                raise ValueError("Signer is not required by the versioned message")
            self.signatures[index] = signer.sign(message_data).signature
            if type(signer) is Keypair:  # a subclass may sign differently
                fresh.add(index)
        if len(fresh) == len(self.signatures):
            self._trusted_sigs = (message_data, tuple(self.signatures))
        else:
            self._trusted_sigs = None

    def add_signature(
        self,
        public_key: PublicKeyLike,
        signature: bytes | bytearray | memoryview | Signature,
    ) -> None:
        normalized_key = _public_key(public_key)
        raw_signature = _signature_bytes(signature)
        self._check_signature_count()
        if len(raw_signature) != SIGNATURE_LENGTH:
            raise ValueError(f"Signature must contain {SIGNATURE_LENGTH} bytes")
        try:
            index = self._required_signer_keys().index(normalized_key)
        except ValueError as error:
            raise ValueError("Public key is not a required message signer") from error
        message_data = self._message_data()
        try:
            VerifyKey(normalized_key._bytes).verify(message_data, raw_signature)
        except (BadSignatureError, TypeError, ValueError) as error:
            raise ValueError(
                "Signature does not match the versioned message"
            ) from error
        self.signatures[index] = raw_signature
        self._trusted_sigs = None

    def verify_signatures(self) -> bool:
        required_keys = self._required_signer_keys()
        if len(self.signatures) != len(required_keys):
            return False
        try:
            self._freeze_signatures()
            message_data = self._message_data()
        except (TypeError, ValueError):
            return False
        for public_key, signature in zip(required_keys, self.signatures, strict=True):
            if signature == DEFAULT_SIGNATURE or len(signature) != SIGNATURE_LENGTH:
                return False
            try:
                VerifyKey(public_key._bytes).verify(message_data, signature)
            except (BadSignatureError, TypeError, ValueError):
                return False
        return True

    def verify_present_signatures(self) -> bool:
        required_keys = self._required_signer_keys()
        if len(self.signatures) != len(required_keys):
            return False
        try:
            self._freeze_signatures()
            message_data = self._message_data()
        except (TypeError, ValueError):
            return False
        for public_key, signature in zip(required_keys, self.signatures, strict=True):
            if signature == DEFAULT_SIGNATURE:
                continue
            if len(signature) != SIGNATURE_LENGTH:
                return False
            try:
                VerifyKey(public_key._bytes).verify(message_data, signature)
            except (BadSignatureError, TypeError, ValueError):
                return False
        return True

    def serialize(self, require_all_signatures: bool = True) -> bytes:
        self._freeze_signatures()
        self._check_signature_count()
        message_data = self._message_data()

        current_tuple = tuple(self.signatures)
        # The trust cache may hold a partially signed state, so check separately.
        if require_all_signatures and DEFAULT_SIGNATURE in current_tuple:
            raise ValueError(
                "Versioned transaction signatures are invalid or incomplete"
            )
        trusted = self._trusted_sigs
        if trusted is None or trusted != (message_data, current_tuple):
            if require_all_signatures:
                if not self.verify_signatures():
                    raise ValueError(
                        "Versioned transaction signatures are invalid or incomplete"
                    )
            elif not self.verify_present_signatures():
                raise ValueError("A present versioned transaction signature is invalid")
            self._trusted_sigs = (message_data, current_tuple)

        if isinstance(self.message, MessageV1):
            # SIMD-0385 v1 wire format: message bytes followed directly by signatures
            out = bytearray(message_data)
            for sig in self.signatures:
                out.extend(sig)
            limit = V1_MAX_TRANSACTION_SIZE
        else:
            # v0 wire format: shortvec(num_sigs) + signatures + message bytes
            out = bytearray()
            _append_shortvec(out, len(self.signatures))
            for sig in self.signatures:
                out.extend(sig)
            out.extend(message_data)
            limit = PACKET_DATA_SIZE

        if len(out) > limit:
            raise ValueError(
                f"Version {self.version} transaction exceeds the {limit}-byte limit"
            )
        return bytes(out)

    @classmethod
    def populate(
        cls,
        message: VersionedMessage,
        signatures: Sequence[bytes | bytearray | memoryview | Signature],
    ) -> VersionedTransaction:
        transaction = cls(message)
        transaction.signatures = [_signature_bytes(sig) for sig in signatures]
        if len(transaction.signatures) != message.header.num_required_signatures:
            raise ValueError("Signature count does not match the versioned message")
        if any(len(sig) != SIGNATURE_LENGTH for sig in transaction.signatures):
            raise ValueError(f"Each signature must contain {SIGNATURE_LENGTH} bytes")
        return transaction

    @classmethod
    def from_buffer(
        cls, buffer: bytes | bytearray | memoryview
    ) -> VersionedTransaction:
        return cls._from_buffer(buffer, sanitize=True)

    @classmethod
    def _from_buffer(
        cls,
        buffer: bytes | bytearray | memoryview,
        *,
        sanitize: bool,
    ) -> VersionedTransaction:
        if not isinstance(buffer, (bytes, bytearray, memoryview)):
            raise TypeError("Versioned transaction buffer must be bytes-like")
        raw = _bounded_bytes(buffer, V1_MAX_TRANSACTION_SIZE, "Versioned transaction")
        if not raw:
            raise ValueError("Versioned transaction buffer is empty")

        if raw[0] == 0x81:
            # SIMD-0385 v1: message starts at offset 0, signatures at the tail
            if len(raw) > V1_MAX_TRANSACTION_SIZE:
                raise ValueError(
                    f"Version 1 transaction exceeds the {V1_MAX_TRANSACTION_SIZE}-byte limit"
                )
            try:
                message_v1, msg_end = MessageV1._from_buffer_at(
                    raw, 0, sanitize=sanitize
                )
            except ValueError as error:
                raise ValueError(f"Invalid versioned transaction: {error}") from error
            num_sigs = message_v1.header.num_required_signatures
            expected_end = msg_end + num_sigs * SIGNATURE_LENGTH
            if expected_end != len(raw):
                raise ValueError(
                    "Invalid versioned transaction: signature bytes do not match header"
                )
            sigs = [
                raw[pos : pos + SIGNATURE_LENGTH]
                for pos in range(msg_end, expected_end, SIGNATURE_LENGTH)
            ]
            result = cls(message_v1)
            result.signatures = sigs
            return result

        # v0: leading shortvec signature array + 0x80-prefixed message
        if len(raw) > PACKET_DATA_SIZE:
            raise ValueError(
                f"Version 0 transaction exceeds the {PACKET_DATA_SIZE}-byte limit"
            )
        try:
            sig_count, offset = decode_length_at(raw, 0)
        except ValueError as error:
            raise ValueError(
                f"Invalid versioned transaction buffer: {error}"
            ) from error
        sigs_end = offset + sig_count * SIGNATURE_LENGTH
        if sigs_end >= len(raw):
            raise ValueError(
                "Invalid versioned transaction buffer: truncated signatures"
            )
        if raw[sigs_end] != 0x80:
            raise ValueError("Legacy transactions are not versioned transactions")

        sigs = [
            raw[pos : pos + SIGNATURE_LENGTH]
            for pos in range(offset, sigs_end, SIGNATURE_LENGTH)
        ]
        try:
            message_v0, msg_end = MessageV0._from_buffer_at(
                raw, sigs_end, sanitize=sanitize
            )
        except ValueError as error:
            raise ValueError(f"Invalid versioned transaction: {error}") from error
        if msg_end != len(raw):
            raise ValueError("Invalid versioned transaction: trailing bytes")
        if sig_count != message_v0.header.num_required_signatures:
            raise ValueError("Signature count does not match the versioned message")
        result = cls(message_v0)
        result.signatures = sigs
        return result


__all__ = [
    "LOOKUP_TABLE_MAX_ADDRESSES",
    "LOOKUP_TABLE_META_SIZE",
    "AddressLookupTableAccount",
    "AddressLookupTableState",
    "MessageAddressTableLookup",
    "MessageV0",
    "MessageV1",
    "TransactionConfig",
    "VersionedMessage",
    "VersionedTransaction",
]
