"""Reproducible performance benchmarks for Solathon 3's pure-Python engine."""

from __future__ import annotations

import os
import timeit

from solathon import (
    AddressLookupTableAccount,
    BorshReader,
    BorshWriter,
    Keypair,
    MessageV0,
    MessageV1,
    PublicKey,
    Transaction,
    TransactionConfig,
    VersionedTransaction,
)
from solathon.core.base58 import b58decode, b58encode_str
from solathon.core.instructions import transfer
from solathon.token import TOKEN_2022_PROGRAM_ID, get_associated_token_address


def bench(label: str, fn, number: int = 5000) -> None:
    elapsed = timeit.timeit(fn, number=number)
    us = (elapsed / number) * 1_000_000
    ops = number / elapsed
    print(f"{label:<42} {us:8.2f} us/op   ({ops:10,.0f} ops/sec)")


def main() -> None:
    raw32 = os.urandom(32)
    b58_32 = b58encode_str(raw32)
    pk = PublicKey(raw32)
    _ = str(pk)

    payer = Keypair(bytes(range(32)))
    recipient = PublicKey(bytes(range(32, 64)))
    bh = b58encode_str(bytes([7]) * 32)
    ix = transfer(payer.public_key, recipient, 123_456_789)
    alt = AddressLookupTableAccount(PublicKey(bytes([8]) * 32), [recipient])

    legacy_tx = Transaction(
        fee_payer=payer.public_key,
        signers=[payer],
        recent_blockhash=bh,
        instructions=[ix],
    )
    legacy_tx.sign()
    legacy_wire = legacy_tx.serialize()

    v0_msg = MessageV0.compile(payer.public_key, [ix], bh, [alt])
    v0_tx = VersionedTransaction(v0_msg, [payer])
    v0_tx.sign()
    v0_wire = v0_tx.serialize()

    v1_cfg = TransactionConfig(
        priority_fee=5_000,
        compute_unit_limit=200_000,
        loaded_accounts_data_size_limit=65_536,
    )

    def build_legacy() -> bytes:
        tx = Transaction(
            fee_payer=payer.public_key,
            signers=[payer],
            recent_blockhash=bh,
            instructions=[ix],
        )
        tx.sign()
        return tx.serialize()

    def build_v0() -> bytes:
        msg = MessageV0.compile(payer.public_key, [ix], bh, [alt])
        tx = VersionedTransaction(msg, [payer])
        tx.sign()
        return tx.serialize()

    def build_v1() -> bytes:
        msg = MessageV1.compile(payer.public_key, [ix], bh, v1_cfg)
        tx = VersionedTransaction(msg, [payer])
        tx.sign()
        return tx.serialize()

    def borsh_roundtrip() -> tuple[int, str, PublicKey]:
        w = BorshWriter().write_u64(1_000_000).write_string("solathon").write_pubkey(pk)
        r = BorshReader(w.to_bytes())
        return r.read_u64(), r.read_string(), r.read_pubkey()

    print("Solathon 3.0 Pure-Python Engine Benchmarks")
    print("=" * 74)
    bench("Base58 encode (32 bytes)", lambda: b58encode_str(raw32), 20_000)
    bench("Base58 decode (32 bytes)", lambda: b58decode(b58_32), 20_000)
    bench("PublicKey(bytes)", lambda: PublicKey(raw32), 50_000)
    bench("PublicKey(str)", lambda: PublicKey(b58_32), 20_000)
    bench("str(PublicKey) [cached]", lambda: str(pk), 100_000)
    bench("bytes(PublicKey)", lambda: bytes(pk), 100_000)
    bench(
        "PDA find_program_address (pure Python)",
        lambda: PublicKey.find_program_address([b"vault", bytes(recipient)], recipient),
        1_000,
    )
    bench(
        "ATA derivation (Token-2022)",
        lambda: get_associated_token_address(
            payer.public_key, recipient, TOKEN_2022_PROGRAM_ID
        ),
        1_000,
    )
    bench("Legacy TX build + sign + serialize", build_legacy, 2_000)
    bench(
        "Legacy TX from_buffer (deserialize)",
        lambda: Transaction.from_buffer(legacy_wire),
        10_000,
    )
    bench("v0 ALT TX compile + sign + serialize", build_v0, 2_000)
    bench(
        "v0 ALT TX from_buffer (deserialize)",
        lambda: VersionedTransaction.from_buffer(v0_wire),
        10_000,
    )
    bench("v1 SIMD-0385 compile + sign + serialize", build_v1, 2_000)
    bench("Borsh write + read roundtrip", borsh_roundtrip, 20_000)


if __name__ == "__main__":
    main()
