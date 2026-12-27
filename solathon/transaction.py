from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

from .core.base58 import b58decode
from .core.compile import ordered_account_metas
from .core.instructions import AccountMeta, Instruction
from .core.layouts import (
    SYSTEM_PROGRAM_ID,
    SYSVAR_RECENT_BLOCKHASHES_ID,
    InstructionType,
)
from .core.message import (
    CompiledInstruction,
    Message,
    MessageHeader,
    _append_shortvec,
    decode_length_at,
)
from .keypair import Keypair
from .publickey import PublicKey
from .signature import Signature, _signature_bytes

PACKET_DATA_SIZE = 1232
DEFAULT_SIGNATURE = bytes(64)
SIGNATURE_LENGTH = 64


@dataclass(slots=True)
class PKSigPair:
    public_key: PublicKey
    signature: bytes | None = None


@dataclass(frozen=True, slots=True)
class NonceInformation:
    """Durable-nonce blockhash and mandatory advance instruction."""

    nonce: str
    nonce_instruction: Instruction

    def __post_init__(self) -> None:
        if not isinstance(self.nonce, str):
            raise TypeError("nonce must be a base58 string")
        try:
            raw_nonce = b58decode(self.nonce)
        except ValueError as error:
            raise ValueError("nonce must be valid base58") from error
        if len(raw_nonce) != PublicKey.LENGTH:
            raise ValueError("nonce must decode to 32 bytes")
        if not isinstance(self.nonce_instruction, Instruction):
            raise TypeError("nonce_instruction must be an Instruction")
        instruction = self.nonce_instruction
        expected_data = int(InstructionType.ADVANCE_NONCE_ACCOUNT).to_bytes(4, "little")
        if (
            instruction.program_id != SYSTEM_PROGRAM_ID
            or instruction.data != expected_data
            or len(instruction.keys) != 3
        ):
            raise ValueError(
                "nonce_instruction must be a canonical System "
                "AdvanceNonceAccount instruction"
            )
        nonce_account, recent_blockhashes, authority = instruction.keys
        if (
            nonce_account.is_signer
            or not nonce_account.is_writable
            or recent_blockhashes.public_key != SYSVAR_RECENT_BLOCKHASHES_ID
            or recent_blockhashes.is_signer
            or recent_blockhashes.is_writable
            or not authority.is_signer
            or authority.is_writable
        ):
            raise ValueError(
                "nonce_instruction must use canonical AdvanceNonceAccount accounts"
            )


def _nonce_information(value: object | None) -> NonceInformation | None:
    if value is None or isinstance(value, NonceInformation):
        return value
    try:
        if isinstance(value, Mapping):
            nonce = value["nonce"]
            instruction = value["nonce_instruction"]
        else:
            legacy_value: Any = value
            nonce = legacy_value.nonce
            instruction = legacy_value.nonce_instruction
    except (AttributeError, KeyError, TypeError) as error:
        raise TypeError(
            "nonce_info must be NonceInformation or expose nonce and nonce_instruction"
        ) from error
    return NonceInformation(nonce, instruction)


def _public_key(signer: PublicKey | Keypair) -> PublicKey:
    if isinstance(signer, Keypair):
        return signer.public_key
    if isinstance(signer, PublicKey):
        return signer
    raise TypeError("Signers must be PublicKey or Keypair objects")


def _meta_public_key(meta: AccountMeta) -> PublicKey:
    value = meta.public_key
    return value if isinstance(value, PublicKey) else PublicKey(value)


class Transaction:
    """A high-performance pure-Python legacy Solana transaction.

    Use :class:`MessageV0` and :class:`VersionedTransaction` for address
    lookup tables and other versioned-transaction workflows.
    """

    __slots__ = (
        "fee_payer",
        "nonce_info",
        "recent_blockhash",
        "signers",
        "instructions",
        "signatures",
        "_message",
        "_message_bytes",
        "_message_cache_state",
        "_trusted_sigs",
        "_derived_signers",
    )

    def __init__(
        self,
        *,
        fee_payer: PublicKey | str | None = None,
        nonce_info: NonceInformation | None = None,
        recent_blockhash: str | None = None,
        signers: Iterable[PublicKey | Keypair] | None = None,
        instructions: Iterable[Instruction] | None = None,
        signatures: Iterable[PKSigPair] | None = None,
    ) -> None:
        self.fee_payer = (
            PublicKey(fee_payer) if isinstance(fee_payer, str) else fee_payer
        )
        self.nonce_info = _nonce_information(nonce_info)
        self.recent_blockhash = recent_blockhash
        self.signers: list[PublicKey | Keypair] = list(signers or [])
        self.instructions: list[Instruction] = []

        instruction_values = list(instructions or [])
        if not all(
            isinstance(instruction, Instruction) for instruction in instruction_values
        ):
            raise TypeError("instructions must contain only Instruction objects")
        self.instructions.extend(instruction_values)

        signature_values = list(signatures or [])
        if not all(isinstance(signature, PKSigPair) for signature in signature_values):
            raise TypeError("signatures must contain only PKSigPair objects")
        self.signatures: list[PKSigPair] = signature_values
        if not self.signatures:
            self.signatures = [
                PKSigPair(public_key=_public_key(signer)) for signer in self.signers
            ]
        self._message: Message | None = None
        self._message_bytes: bytes | None = None
        self._message_cache_state: tuple[Any, ...] | None = None
        # Maps (sign_data, tuple_of_sigs) when signatures were generated/verified locally.
        self._trusted_sigs: tuple[bytes, tuple[bytes | None, ...]] | None = None
        # Signers added by the last compile only because the fee payer or an
        # instruction required them; they must not outlive that requirement.
        self._derived_signers: frozenset[PublicKey] = frozenset()

    def _effective_instructions(self) -> list[Instruction]:
        if self.nonce_info is None:
            return self.instructions
        nonce_instruction = self.nonce_info.nonce_instruction
        if self.instructions and self.instructions[0] == nonce_instruction:
            return self.instructions
        return [nonce_instruction, *self.instructions]

    def _current_message_state(self) -> tuple[Any, ...]:
        instructions = self._effective_instructions()
        instruction_state = tuple(
            (
                instruction.program_id._bytes
                if isinstance(instruction.program_id, PublicKey)
                else bytes(instruction.program_id),
                bytes(instruction.data),
                tuple(
                    (
                        _meta_public_key(meta)._bytes,
                        meta.is_signer,
                        meta.is_writable,
                    )
                    for meta in instruction.keys
                ),
            )
            for instruction in instructions
        )
        return (
            self.fee_payer._bytes if self.fee_payer is not None else None,
            self.recent_blockhash,
            instruction_state,
            tuple(pair.public_key._bytes for pair in self.signatures),
        )

    def _message_and_signatures(self) -> Message:
        if self.nonce_info is not None:
            self.recent_blockhash = self.nonce_info.nonce

        current_state = self._current_message_state()
        if self._message is not None and current_state == self._message_cache_state:
            return self._message

        instructions = self._effective_instructions()
        if not instructions:
            raise ValueError("Transaction has no instructions")
        if not self.recent_blockhash:
            raise ValueError("Transaction has no recent blockhash")

        if self.fee_payer is None:
            if not self.signatures:
                raise ValueError("Transaction has no fee payer or signer")
            self.fee_payer = self.signatures[0].public_key

        derived = self._derived_signers
        if derived:
            derived = derived.difference(_public_key(key) for key in self.signers)
        signer_public_keys = [
            pair.public_key
            for pair in self.signatures
            if pair.public_key not in derived
        ]
        metas = ordered_account_metas(
            self.fee_payer,
            instructions,
            signer_public_keys,
        )

        num_signed = 0
        num_readonly_signed = 0
        num_readonly_unsigned = 0
        for meta in metas:
            if meta.is_signer:
                num_signed += 1
                if not meta.is_writable:
                    num_readonly_signed += 1
            elif not meta.is_writable:
                num_readonly_unsigned += 1

        signature_by_key = {pair.public_key: pair.signature for pair in self.signatures}
        self.signatures = [
            PKSigPair(
                public_key=metas[i].public_key,  # type: ignore[arg-type]
                signature=signature_by_key.get(metas[i].public_key),  # type: ignore[arg-type]
            )
            for i in range(num_signed)
        ]
        self._derived_signers = frozenset(
            pair.public_key for pair in self.signatures
        ).difference(signer_public_keys)

        account_keys: list[PublicKey] = [meta.public_key for meta in metas]  # type: ignore[misc]
        account_indices = {pk: idx for idx, pk in enumerate(account_keys)}
        compiled_instructions = [
            CompiledInstruction(
                accounts=bytes(
                    account_indices[_meta_public_key(meta)] for meta in instruction.keys
                ),
                program_id_index=account_indices[instruction.program_id],
                data=instruction.data
                if type(instruction.data) is bytes
                else bytes(instruction.data),
            )
            for instruction in instructions
        ]
        message = Message(
            header=MessageHeader(
                num_required_signatures=num_signed,
                num_readonly_signed_accounts=num_readonly_signed,
                num_readonly_unsigned_accounts=num_readonly_unsigned,
            ),
            account_keys=account_keys,
            instructions=compiled_instructions,
            recent_blockhash=self.recent_blockhash,
        )
        self._message = message
        self._message_bytes = None
        self._trusted_sigs = None
        self._message_cache_state = self._current_message_state()
        return message

    def _serialized_message(self) -> tuple[Message, bytes]:
        message = self._message_and_signatures()
        if self._message_bytes is None:
            self._message_bytes = message.serialize()
        return message, self._message_bytes

    def compile_transaction(self) -> bytes:
        _, msg_bytes = self._serialized_message()
        return msg_bytes

    def serialize_message(self) -> bytes:
        return self.compile_transaction()

    def _freeze_signatures(self) -> None:
        """Replace mutable buffers so the trust cache compares real snapshots.

        The all-zero wire placeholder means "missing" and becomes ``None``.
        """
        for pair in self.signatures:
            signature = pair.signature
            if signature is None:
                continue
            if type(signature) is not bytes:
                signature = _signature_bytes(signature)
                pair.signature = signature
            if signature == DEFAULT_SIGNATURE:
                pair.signature = None

    def sign(self, signatures: list[bytes] | None = None) -> None:
        _, sign_data = self._serialized_message()

        if signatures is not None:
            if len(signatures) != len(self.signers):
                raise ValueError(
                    "Number of signatures does not match number of signers"
                )
            for signer, signature in zip(self.signers, signatures, strict=True):
                self.add_signature(_public_key(signer), signature, sign_data)
            return

        self._freeze_signatures()
        positions: dict[PublicKey, list[int]] = {}
        for index, pair in enumerate(self.signatures):
            positions.setdefault(pair.public_key, []).append(index)
        fresh: set[int] = set()
        for signer in self.signers:
            if isinstance(signer, Keypair):
                indexes = positions.get(signer.public_key)
                if indexes is None:
                    raise ValueError("Public key is not a required transaction signer")
                signature = signer.sign(sign_data).signature
                for index in indexes:
                    self.signatures[index].signature = signature
                if type(signer) is Keypair:  # a subclass may sign differently
                    fresh.update(indexes)

        # Signatures that were already present have not been verified here.
        if all(
            pair.signature is None or index in fresh
            for index, pair in enumerate(self.signatures)
        ):
            self._trusted_sigs = (
                sign_data,
                tuple(pair.signature for pair in self.signatures),
            )
        else:
            self._trusted_sigs = None

    def add_signature(
        self,
        public_key: PublicKey,
        signature: bytes | Signature,
        signed_data: bytes | None = None,
    ) -> None:
        signature = _signature_bytes(signature)
        if len(signature) != SIGNATURE_LENGTH:
            raise ValueError("Signature must contain 64 bytes")
        if signed_data is None:
            signed_data = self.compile_transaction()
        try:
            VerifyKey(public_key._bytes).verify(signed_data, signature)
        except BadSignatureError as error:
            raise ValueError(
                "Signature does not match the transaction message"
            ) from error

        for pair in self.signatures:
            if pair.public_key == public_key:
                pair.signature = signature
                self._trusted_sigs = None
                return
        raise ValueError("Public key is not a required transaction signer")

    def verify_signatures(self, signed_data: bytes | None = None) -> bool:
        if signed_data is None:
            signed_data = self.compile_transaction()
        elif not isinstance(signed_data, (bytes, bytearray, memoryview)):
            raise TypeError("signed_data must be bytes-like")
        signed_data = bytes(signed_data)
        try:
            self._freeze_signatures()
        except TypeError:
            return False
        for pair in self.signatures:
            sig = pair.signature
            if sig is None or len(sig) != SIGNATURE_LENGTH:
                return False
            try:
                VerifyKey(pair.public_key._bytes).verify(signed_data, sig)
            except (BadSignatureError, TypeError, ValueError):
                return False
        return True

    def verify_present_signatures(self, signed_data: bytes | None = None) -> bool:
        if signed_data is None:
            signed_data = self.compile_transaction()
        elif not isinstance(signed_data, (bytes, bytearray, memoryview)):
            raise TypeError("signed_data must be bytes-like")
        signed_data = bytes(signed_data)
        try:
            self._freeze_signatures()
        except TypeError:
            return False
        for pair in self.signatures:
            sig = pair.signature
            if sig is None:
                continue
            if len(sig) != SIGNATURE_LENGTH:
                return False
            try:
                VerifyKey(pair.public_key._bytes).verify(signed_data, sig)
            except (BadSignatureError, TypeError, ValueError):
                return False
        return True

    def serialize(
        self,
        require_all_signatures: bool = True,
        verify_signatures: bool = True,
    ) -> bytes:
        message, sign_data = self._serialized_message()
        message.sanitize()
        self._freeze_signatures()

        sigs = self.signatures
        if len(sigs) != message.header.num_required_signatures:
            raise ValueError("Signature count does not match message header")

        if require_all_signatures and any(pair.signature is None for pair in sigs):
            raise ValueError("Transaction is missing one or more signatures")

        if verify_signatures:
            current_sig_tuple = tuple(pair.signature for pair in sigs)
            trusted = self._trusted_sigs
            if trusted is None or trusted != (sign_data, current_sig_tuple):
                signatures_are_valid = (
                    self.verify_signatures(sign_data)
                    if require_all_signatures
                    else self.verify_present_signatures(sign_data)
                )
                if not signatures_are_valid:
                    raise ValueError("Transaction signatures are invalid or incomplete")
                self._trusted_sigs = (sign_data, current_sig_tuple)

        out = bytearray()
        _append_shortvec(out, len(sigs))
        for pair in sigs:
            sig = pair.signature
            if sig is None:
                out.extend(DEFAULT_SIGNATURE)
            else:
                if len(sig) != SIGNATURE_LENGTH:
                    raise ValueError("Each transaction signature must contain 64 bytes")
                out.extend(sig)
        out.extend(sign_data)

        if len(out) > PACKET_DATA_SIZE:
            raise ValueError(
                f"Transaction exceeds the {PACKET_DATA_SIZE}-byte packet limit"
            )
        return bytes(out)

    def add_instructions(self, *instructions: Instruction) -> Transaction:
        if not all(
            isinstance(instruction, Instruction) for instruction in instructions
        ):
            raise TypeError("Arguments must be Instruction objects")
        self.instructions.extend(instructions)
        return self

    @classmethod
    def populate(
        cls,
        message: Message,
        signatures: Iterable[bytes | str],
        signers: list[Keypair] | None = None,
    ) -> Transaction:
        if type(message) is not Message:
            raise TypeError("message must be a legacy Message")
        signature_values = list(signatures)
        required = message.header.num_required_signatures
        if len(signature_values) != required:
            raise ValueError(
                f"Expected {required} transaction signatures, "
                f"received {len(signature_values)}"
            )
        account_count = len(message.account_keys)
        if required > account_count:
            raise ValueError("Message signer count is out of bounds")
        for compiled in message.instructions:
            if not 0 <= compiled.program_id_index < account_count or any(
                not 0 <= index < account_count for index in compiled.accounts
            ):
                raise ValueError("Message instruction index is out of bounds")

        # Own every mutable part: the caller may keep editing its message.
        message = Message(
            header=MessageHeader(*message.header),
            account_keys=message.account_keys,
            instructions=[
                CompiledInstruction(
                    accounts=bytes(compiled.accounts),
                    program_id_index=compiled.program_id_index,
                    data=bytes(compiled.data),
                )
                for compiled in message.instructions
            ],
            recent_blockhash=message.recent_blockhash,
        )

        decoded_signatures: list[PKSigPair] = []
        for index in range(required):
            value = signature_values[index]
            signature = (
                b58decode(value) if isinstance(value, str) else _signature_bytes(value)
            )
            if len(signature) != SIGNATURE_LENGTH:
                raise ValueError("Each transaction signature must contain 64 bytes")
            decoded_signatures.append(
                PKSigPair(
                    public_key=message.account_keys[index],
                    signature=None if signature == DEFAULT_SIGNATURE else signature,
                )
            )

        instructions: list[Instruction] = []
        for compiled in message.instructions:
            keys = [
                AccountMeta(
                    public_key=message.account_keys[index],
                    is_signer=message.is_account_signer(index),
                    is_writable=message.is_account_writable(index),
                )
                for index in compiled.accounts
            ]
            instructions.append(
                Instruction(
                    keys=keys,
                    program_id=message.account_keys[compiled.program_id_index],
                    data=compiled.data
                    if type(compiled.data) is bytes
                    else bytes(compiled.data),
                )
            )

        transaction = cls(
            fee_payer=(
                message.account_keys[0]
                if message.header.num_required_signatures
                else None
            ),
            recent_blockhash=message.recent_blockhash,
            signatures=decoded_signatures,
            instructions=instructions,
            signers=signers or [],
        )
        # Preserve the exact compiled message while reconstructed public state
        # remains unchanged (handles unused static accounts and empty messages).
        transaction._message = message
        transaction._message_cache_state = transaction._current_message_state()
        return transaction

    @classmethod
    def _from_buffer(
        cls,
        buffer: bytes,
        signers: list[Keypair] | None = None,
        *,
        sanitize: bool = True,
    ) -> Transaction:
        if not isinstance(buffer, bytes):
            raise TypeError("Buffer must be a bytes object")
        if not buffer:
            raise ValueError("Transaction buffer is empty")
        if len(buffer) > PACKET_DATA_SIZE:
            raise ValueError(
                f"Transaction exceeds the {PACKET_DATA_SIZE}-byte packet limit"
            )

        sig_count, offset = decode_length_at(buffer, 0)
        sigs_end = offset + sig_count * SIGNATURE_LENGTH
        if sigs_end > len(buffer):
            raise ValueError("Transaction buffer ended inside signatures")

        signatures = [
            buffer[pos : pos + SIGNATURE_LENGTH]
            for pos in range(offset, sigs_end, SIGNATURE_LENGTH)
        ]

        message, end_offset = Message._from_buffer_at(
            buffer, sigs_end, sanitize=sanitize
        )
        if end_offset != len(buffer):
            raise ValueError("Trailing bytes after legacy transaction")
        if sig_count != message.header.num_required_signatures:
            raise ValueError(
                f"Signature count ({sig_count}) does not match "
                f"header.num_required_signatures ({message.header.num_required_signatures})"
            )
        tx = cls.populate(message, signatures, signers)
        tx._message_bytes = buffer[sigs_end:end_offset]
        return tx

    @classmethod
    def from_buffer(
        cls,
        buffer: bytes,
        signers: list[Keypair] | None = None,
    ) -> Transaction:
        return cls._from_buffer(buffer, signers=signers, sanitize=True)
