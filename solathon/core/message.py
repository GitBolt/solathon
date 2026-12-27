"""Pure-Python high-performance Solana legacy message & shortvec wire codec."""

from __future__ import annotations

from collections.abc import Sequence
from typing import NamedTuple

from ..publickey import PublicKey
from .base58 import b58decode, b58encode_str

PUBLIC_KEY_LENGTH = 32
SHORTVEC_MAX_U16 = 0xFFFF
# A legacy or v0 transaction, signatures included, must fit in one packet.
_MAX_MESSAGE_SIZE = 1232

# Precomputed 1-byte shortvec encodings for lengths 0..127 (99% of all Solana vectors).
_SHORTVEC_SINGLE: tuple[bytes, ...] = tuple(bytes((i,)) for i in range(128))


def decode_length_at(
    buf: bytes | bytearray | memoryview, offset: int
) -> tuple[int, int]:
    """Decode a Solana compact-u16 (shortvec) length starting at ``offset``.

    Returns ``(length, next_offset)`` with strict canonical encoding validation
    (no overlong encodings and max 3 bytes for u16, matching Solana runtime).
    """
    buf_len = len(buf)
    if offset >= buf_len:
        raise ValueError("Short vector ended before its length was decoded")

    b0 = buf[offset]
    if b0 < 0x80:
        return b0, offset + 1

    if offset + 1 >= buf_len:
        raise ValueError("Short vector ended before its length was decoded")
    b1 = buf[offset + 1]
    if b1 == 0:
        raise ValueError("Non-canonical short vector length")
    if b1 < 0x80:
        return (b0 & 0x7F) | (b1 << 7), offset + 2

    if offset + 2 >= buf_len:
        raise ValueError("Short vector ended before its length was decoded")
    b2 = buf[offset + 2]
    if b2 == 0 or b2 > 0x03:
        raise ValueError("Short vector length exceeds 16 bits or is non-canonical")
    return (b0 & 0x7F) | ((b1 & 0x7F) << 7) | (b2 << 14), offset + 3


def decode_length(values: list[int]) -> int:
    """Backward-compatible in-place decoder for a list of byte integers."""
    length, consumed = decode_length_at(bytes(values[:3]), 0)
    del values[:consumed]
    return length


def encode_length(value: int) -> bytes:
    """Encode a non-negative integer as a Solana compact-u16 (shortvec)."""
    if type(value) is int:
        if 0 <= value < 128:
            return _SHORTVEC_SINGLE[value]
        if 128 <= value < 16384:
            return bytes(((value & 0x7F) | 0x80, value >> 7))
        if 16384 <= value <= SHORTVEC_MAX_U16:
            return bytes(
                (
                    (value & 0x7F) | 0x80,
                    ((value >> 7) & 0x7F) | 0x80,
                    value >> 14,
                )
            )
        raise ValueError("Short vector length must fit in 16 bits")
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("Short vector length must be an integer")
    if not 0 <= value <= SHORTVEC_MAX_U16:
        raise ValueError("Short vector length must fit in 16 bits")
    return encode_length(int(value))


def _append_shortvec(out: bytearray, value: int) -> None:
    if value < 0x80:
        out.append(value)
    elif value < 0x4000:
        out.append((value & 0x7F) | 0x80)
        out.append(value >> 7)
    elif value <= SHORTVEC_MAX_U16:
        out.append((value & 0x7F) | 0x80)
        out.append(((value >> 7) & 0x7F) | 0x80)
        out.append(value >> 14)
    else:
        raise ValueError("Short vector length must fit in 16 bits")


def to_uint8_bytes(value: int) -> bytes:
    if type(value) is not int and (
        isinstance(value, bool) or not isinstance(value, int)
    ):
        raise TypeError("Value must be an integer")
    if not 0 <= value <= 255:
        raise ValueError("Value must fit in one byte")
    return bytes((value,))


class CompiledInstruction(NamedTuple):
    accounts: bytes | list[int]
    program_id_index: int
    data: bytes


class MessageHeader(NamedTuple):
    num_required_signatures: int
    num_readonly_signed_accounts: int
    num_readonly_unsigned_accounts: int


class Message:
    """A compiled legacy Solana transaction message (pure Python)."""

    __slots__ = ("header", "account_keys", "recent_blockhash", "instructions")

    def __init__(
        self,
        header: MessageHeader,
        account_keys: Sequence[PublicKey | str | bytes],
        instructions: Sequence[CompiledInstruction],
        recent_blockhash: str,
    ):
        self.header = header
        self.account_keys: list[PublicKey] = [
            key if isinstance(key, PublicKey) else PublicKey(key)
            for key in account_keys
        ]
        self.recent_blockhash = recent_blockhash
        self.instructions: list[CompiledInstruction] = list(instructions)

    def sanitize(self) -> None:
        """Validate all Solana runtime invariants for a legacy message."""
        num_keys = len(self.account_keys)
        if num_keys > 256:
            raise ValueError("Legacy message cannot exceed 256 account keys")

        h = self.header
        if not (0 <= h.num_required_signatures <= 255):
            raise ValueError("num_required_signatures must fit in u8")
        if not (0 <= h.num_readonly_signed_accounts <= 255):
            raise ValueError("num_readonly_signed_accounts must fit in u8")
        if not (0 <= h.num_readonly_unsigned_accounts <= 255):
            raise ValueError("num_readonly_unsigned_accounts must fit in u8")

        if h.num_required_signatures + h.num_readonly_unsigned_accounts > num_keys:
            raise ValueError("Message header account counts exceed account_keys length")
        if h.num_readonly_signed_accounts >= h.num_required_signatures:
            raise ValueError("Fee payer must be a writable signer")
        signer_keys = self.account_keys[: h.num_required_signatures]
        if len(set(signer_keys)) != len(signer_keys):
            raise ValueError("Message contains duplicate required signers")

        for ix in self.instructions:
            if not (0 <= ix.program_id_index < num_keys):
                raise ValueError("Instruction program_id_index is out of bounds")
            if ix.program_id_index == 0:
                raise ValueError("Fee payer cannot be invoked as a program")
            for acct_idx in ix.accounts:
                if not (0 <= acct_idx < num_keys):
                    raise ValueError("Instruction account index is out of bounds")

    def encode_message(self) -> bytes:
        recent_blockhash = b58decode(self.recent_blockhash)
        if len(recent_blockhash) != PUBLIC_KEY_LENGTH:
            raise ValueError("Recent blockhash must decode to 32 bytes")
        out = bytearray()
        out.append(self.header.num_required_signatures)
        out.append(self.header.num_readonly_signed_accounts)
        out.append(self.header.num_readonly_unsigned_accounts)
        _append_shortvec(out, len(self.account_keys))
        for pk in self.account_keys:
            out.extend(pk._bytes)
        out.extend(recent_blockhash)
        return bytes(out)

    @staticmethod
    def encode_instruction(instruction: CompiledInstruction) -> bytes:
        accounts = (
            instruction.accounts
            if type(instruction.accounts) is bytes
            else bytes(instruction.accounts)
        )
        data = (
            instruction.data
            if type(instruction.data) is bytes
            else bytes(instruction.data)
        )
        out = bytearray()
        out.append(instruction.program_id_index)
        _append_shortvec(out, len(accounts))
        out.extend(accounts)
        _append_shortvec(out, len(data))
        out.extend(data)
        return bytes(out)

    def is_account_signer(self, index: int) -> bool:
        if not 0 <= index < len(self.account_keys):
            raise IndexError("Account index is outside the message")
        return index < self.header.num_required_signatures

    def is_account_writable(self, index: int) -> bool:
        if not 0 <= index < len(self.account_keys):
            raise IndexError("Account index is outside the message")
        writable_signer_count = (
            self.header.num_required_signatures
            - self.header.num_readonly_signed_accounts
        )
        writable_unsigned_limit = (
            len(self.account_keys) - self.header.num_readonly_unsigned_accounts
        )
        return index < writable_signer_count or (
            self.header.num_required_signatures <= index < writable_unsigned_limit
        )

    def serialize(self) -> bytes:
        """Serialize the legacy message directly into canonical Solana wire bytes."""
        recent_blockhash = b58decode(self.recent_blockhash)
        if len(recent_blockhash) != PUBLIC_KEY_LENGTH:
            raise ValueError("Recent blockhash must decode to 32 bytes")

        h = self.header
        out = bytearray()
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
            accounts = ix.accounts
            if type(accounts) is not bytes:
                accounts = bytes(accounts)
            _append_shortvec(out, len(accounts))
            out.extend(accounts)
            data = ix.data
            if type(data) is not bytes:
                data = bytes(data)
            _append_shortvec(out, len(data))
            out.extend(data)

        return bytes(out)

    @classmethod
    def _from_buffer_at(
        cls,
        buf: bytes | bytearray | memoryview,
        offset: int,
        *,
        sanitize: bool = True,
    ) -> tuple[Message, int]:
        """Parse a legacy message from ``buf`` starting at ``offset``."""
        buf_len = len(buf)
        if offset >= buf_len:
            raise ValueError("Message buffer is empty")
        if buf[offset] & 0x80:
            raise ValueError("Versioned messages must be deserialized separately")
        if offset + 3 > buf_len:
            raise ValueError("Message buffer ended inside header")

        header = MessageHeader(buf[offset], buf[offset + 1], buf[offset + 2])
        offset += 3

        num_keys, offset = decode_length_at(buf, offset)
        keys_end = offset + num_keys * PUBLIC_KEY_LENGTH
        if keys_end > buf_len:
            raise ValueError("Message buffer ended inside account keys")

        raw_bytes = bytes(buf) if type(buf) is not bytes else buf
        account_keys = [
            PublicKey._from_trusted_bytes(raw_bytes[pos : pos + PUBLIC_KEY_LENGTH])
            for pos in range(offset, keys_end, PUBLIC_KEY_LENGTH)
        ]
        offset = keys_end

        if offset + PUBLIC_KEY_LENGTH > buf_len:
            raise ValueError("Message buffer ended inside recent blockhash")
        recent_blockhash = b58encode_str(raw_bytes[offset : offset + PUBLIC_KEY_LENGTH])
        offset += PUBLIC_KEY_LENGTH

        num_instructions, offset = decode_length_at(buf, offset)
        instructions: list[CompiledInstruction] = []
        for _ in range(num_instructions):
            if offset >= buf_len:
                raise ValueError("Message buffer ended inside instruction")
            program_id_index = raw_bytes[offset]
            offset += 1

            num_accounts, offset = decode_length_at(buf, offset)
            accounts_end = offset + num_accounts
            if accounts_end > buf_len:
                raise ValueError("Message buffer ended inside instruction accounts")
            accounts = raw_bytes[offset:accounts_end]
            offset = accounts_end

            data_len, offset = decode_length_at(buf, offset)
            data_end = offset + data_len
            if data_end > buf_len:
                raise ValueError("Message buffer ended inside instruction data")
            data = raw_bytes[offset:data_end]
            offset = data_end

            instructions.append(
                CompiledInstruction(
                    accounts=accounts,
                    program_id_index=program_id_index,
                    data=data,
                )
            )

        message = cls(header, account_keys, instructions, recent_blockhash)
        if sanitize:
            message.sanitize()
        return message, offset

    @classmethod
    def from_buffer(cls, buffer: bytes) -> Message:
        if not isinstance(buffer, bytes):
            raise TypeError("Message buffer must be bytes")
        if not buffer:
            raise ValueError("Message buffer is empty")
        if len(buffer) > _MAX_MESSAGE_SIZE:
            raise ValueError(f"Message exceeds the {_MAX_MESSAGE_SIZE}-byte limit")
        message, end_offset = cls._from_buffer_at(buffer, 0, sanitize=True)
        if end_offset != len(buffer):
            raise ValueError("Trailing bytes after legacy message")
        return message
